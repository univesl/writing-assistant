import base64
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from .document_processor import (
    extract_fields_from_content,
    get_file_type,
    is_supported_file,
    parse_document,
)
from .field_extractor import RECEIPT_DATE_ENABLED
from .glm_upstream import now_str
from .region_ocr import extract_first_page_top_left
from .request_context import current_request_id


# 内容检查上游（敏感+不规范+错别字）：2026-11-24 起按指定使用 /quality-check（以 .env 的 ALL_CHECK_URL 为准），
# 其响应原样透传给调用方，不做字段拼装
ALL_CHECK_URL = os.getenv("ALL_CHECK_URL", "https://07b503.xhang.buaa.edu.cn:52811/quality-check")
ALL_CHECK_TIMEOUT = float(os.getenv("ALL_CHECK_TIMEOUT", "180"))


class UnsupportedFileTypeError(Exception):
    """不支持的文件类型"""


class DocumentParseError(Exception):
    """文档解析失败"""


class DocumentGuardError(Exception):
    """内容审查服务调用失败"""


def extract_from_base64(
    filename: str,
    content_base64: str,
    model_name: str = "qwen2.5-72b",
    include_parsed_content: bool = False,
) -> dict:
    """从 Base64 编码的文件内容提取公文字段；文件仅存临时目录，用后即删（2026-09-18 起不再持久化到 upload/）"""
    if not is_supported_file(filename):
        raise UnsupportedFileTypeError("不支持的文件类型，请上传 PDF、DOCX、MD 或 TXT 文件")

    # 2026-11-26: 与 file-guard 对齐——校验 Base64，坏数据返回 422 而非 500
    try:
        file_bytes = base64.b64decode(content_base64, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise DocumentParseError("文件内容不是有效的 Base64 编码") from exc
    if not file_bytes:
        raise DocumentParseError("文件内容为空")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="doc-extract-", suffix=Path(filename).suffix.lower(), delete=False
        ) as temp_file:
            temp_file.write(file_bytes)
            temp_path = Path(temp_file.name)

        request_id = current_request_id()  # 与访问日志同一个 rid，仅用于串联日志
        ocr_result = {"text": "", "confidence": 0.0, "error": "仅对 PDF 启用"}
        if Path(filename).suffix.lower() == ".pdf":
            with ThreadPoolExecutor(max_workers=2) as executor:
                parsed_future = executor.submit(parse_document, temp_path)
                ocr_future = executor.submit(extract_first_page_top_left, temp_path, request_id)
                parsed_content = parsed_future.result()
                ocr_result = ocr_future.result()
        else:
            parsed_content = parse_document(temp_path)
        if not parsed_content:
            raise DocumentParseError("文档解析失败")

        extracted_fields, extraction_error = extract_fields_from_content(
            parsed_content, model_name, ocr_result.get("text", ""), request_id=request_id
        )
        _apply_receipt_from_vision(extracted_fields, ocr_result)
        _fill_receipt_parts(extracted_fields)
        # 每次提取一行结果摘要（不含文件名与字段内容），供每日巡检统计成功率
        filled = sum(1 for v in (extracted_fields or {}).values() if v)
        print(
            f"[提取结果] {now_str()} rid={request_id} type={get_file_type(filename)} "
            f"content_len={len(parsed_content)} filled={filled}/{len(extracted_fields or {})} "
            f"ocr={'ok' if not ocr_result.get('error') else ('skip' if ocr_result.get('error') == '仅对 PDF 启用' else 'fail')} "
            f"error={extraction_error}",
            flush=True,
        )

        result = {
            "filename": filename,
            "file_type": get_file_type(filename),
            "content_length": len(parsed_content),
            "fields": extracted_fields,
            # 提取失败原因（成功为 None）：区分上游未响应/上游拒绝/模型未返回内容
            "extraction_error": extraction_error,
        }

        if include_parsed_content:
            result["parsed_content"] = parsed_content

        return result
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


_DATE_RE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")


def _apply_receipt_from_vision(fields: dict, ocr_result: dict) -> None:
    """收文编号/收文日期只认视觉识别：VLM 按固定格式给出时直接采用，避免文本模型二次改写。

    - 收文编号：原样采用（识别不准也原样返回，不做任何校正）；
    - 收文日期：默认不识别，固定为空（RECEIPT_DATE_ENABLED=false，需求样例中无此字段）；
      开启时仅做格式统一（2026-09-17 → 2026年9月17日），解析不了则保留文本模型结果；
    - 收文编号防编造（2026-11-30，实测模型会照抄提示词样例）：VLM 明确给出空行 → 置空；
      完全没有视觉识别文本（非 PDF，或视觉识别失败）→ 置空；
      只有 VLM 有识别文本但没按固定格式输出时，才保留文本模型基于该识别文本的填写。
    """
    if not fields:
        return
    receipt_no = ocr_result.get("receipt_no")
    if "收文编号" in fields:
        if receipt_no is not None:
            fields["收文编号"] = receipt_no
        elif not (ocr_result.get("text") or "").strip():
            fields["收文编号"] = ""
    if not RECEIPT_DATE_ENABLED:
        if "收文日期" in fields:
            fields["收文日期"] = ""  # 兜底：即使文本模型填了也清空
        return
    receipt_date = ocr_result.get("receipt_date")
    if receipt_date and "收文日期" in fields:
        m = _DATE_RE.search(receipt_date)
        if m:
            year, month, day = (int(x) for x in m.groups())
            fields["收文日期"] = f"{year}年{month}月{day}日"


# 类别 = 开头连续的非数字、非括号文字；其余（年份括号+序号）归入序号
_RECEIPT_SPLIT_RE = re.compile(r"^([^\d\s\[\]〔〕【】［］（）(){}<>〈〉《》]+)\s*(.*)$")


def split_receipt_no(receipt_no: str) -> tuple[str, str]:
    """把收文编号拆成 (类别, 序号)：'信件[2026]100号' → ('信件', '[2026]100号')。

    纯按字形拆分，不做任何校正：识别有误时照样拆（'行政上级12036]1078号' → ('行政上级', '12036]1078号')）；
    开头没有类别文字时类别为空、整串归入序号。两段直接相连即可还原收文编号（空格除外）。
    """
    text = (receipt_no or "").strip()
    if not text:
        return "", ""
    m = _RECEIPT_SPLIT_RE.match(text)
    if not m:
        return "", text
    return m.group(1).strip(), m.group(2).strip()


_BRACKET_MAP = str.maketrans({
    **{c: "[" for c in "(（〔【［{｛〈<《「『"},
    **{c: "]" for c in ")）〕】］}｝〉>》」』"},
})


def normalize_receipt_no(receipt_no: str) -> str:
    """收文编号的括号统一为半角方括号、去掉空白（2026-11-30）。

    收文章上手写的年份括号只有方括号，模型抄写时形状不一（[2026] / (2026) / 〔2026〕）。
    只改括号形状和空白，不动任何文字与数字；括号被认丢或认成数字的情况不在这里修（不做推断）。
    """
    return re.sub(r"\s+", "", (receipt_no or "")).translate(_BRACKET_MAP)


def _fill_receipt_parts(fields: dict) -> None:
    """统一收文编号的括号形状，并由它填充派生字段 收文类别 / 收文序号。"""
    if not fields or "收文编号" not in fields:
        return
    fields["收文编号"] = normalize_receipt_no(fields.get("收文编号", ""))
    if "收文类别" not in fields or "收文序号" not in fields:
        return
    fields["收文类别"], fields["收文序号"] = split_receipt_no(fields["收文编号"])


def guard_file_from_base64(filename: str, content_base64: str) -> dict:
    """解析文件并审查正文；请求结束后清理临时文件，不持久化解析内容。"""
    if not is_supported_file(filename):
        raise UnsupportedFileTypeError("不支持的文件类型，请上传 PDF、DOCX、MD 或 TXT 文件")

    try:
        file_bytes = base64.b64decode(content_base64, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise DocumentParseError("文件内容不是有效的 Base64 编码") from exc
    if not file_bytes:
        raise DocumentParseError("文件内容为空")

    suffix = Path(filename).suffix.lower()
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="doc-guard-", suffix=suffix, delete=False) as temp_file:
            temp_file.write(file_bytes)
            temp_path = Path(temp_file.name)

        parsed_content = parse_document(temp_path)
        if not parsed_content:
            raise DocumentParseError("文档解析失败")

        return {
            "filename": filename,
            "file_type": get_file_type(filename),
            "content_length": len(parsed_content),
            "review": call_all_check(parsed_content),
            "parsed_content": parsed_content,
        }
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def call_all_check(text: str) -> dict:
    """调用二合一内容检查接口，响应 JSON 原样返回（纯透传）。

    上游偶发 503/超时（模型繁忙），带 3 次退避重试；仍失败抛 DocumentGuardError。
    """
    # 2026-11-29: 仅补日志（每次尝试一行），重试与返回逻辑保持不变
    rid = current_request_id()
    last_error: str | None = None
    for attempt in range(1, 4):
        t0 = time.monotonic()
        try:
            response = requests.post(ALL_CHECK_URL, json={"text": text}, timeout=ALL_CHECK_TIMEOUT)
            _log_check(rid, attempt, f"http={response.status_code}", t0, len(text))
            if response.status_code == 200:
                return response.json()
            last_error = f"内容检查服务返回 {response.status_code}"
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                time.sleep(3 * attempt)
                continue
            raise DocumentGuardError(last_error)
        except requests.exceptions.Timeout:
            _log_check(rid, attempt, "Timeout", t0, len(text))
            last_error = "内容检查服务超时"
            if attempt < 3:
                time.sleep(3 * attempt)
                continue
        except requests.exceptions.RequestException as exc:
            _log_check(rid, attempt, type(exc).__name__, t0, len(text))
            last_error = "内容检查服务暂时不可用"
            if attempt < 3:
                time.sleep(3 * attempt)
                continue
    raise DocumentGuardError(last_error or "内容检查服务暂时不可用")


def _log_check(rid: str, attempt: int, outcome: str, t0: float, text_len: int) -> None:
    print(
        f"[内容检查] {now_str()} rid={rid} attempt={attempt} {outcome} "
        f"total={time.monotonic() - t0:.1f}s text_len={text_len}",
        flush=True,
    )


def review_text(text: str) -> dict:
    """文本内容检查：解析后原文传给二合一接口，响应原样返回。"""
    if not text or not text.strip():
        raise DocumentParseError("审查内容不能为空")
    return call_all_check(text)
