"""第一页左上角收文章识别（VLM 视觉识别）。

2026-11-22: 由本地 RapidOCR 切换为 VLM 视觉识别（收文登记章的红章小字
（收文编号/日期）RapidOCR 识别残缺）；2026-11-23: VLM 由 qwen 切换为
GLM5.3-Flash（与字段提取同平台）；彩色截图直传。
2026-11-29: 实测 MinerU 正文完全不含收文章区域，收文编号/收文日期只能来自这里。
按要求收文编号只认视觉识别结果、原样返回（不做校正）：让 VLM 额外按固定格式输出
"收文编号：/收文日期："两行，由上层直接采用，避免文本模型二次改写。
另加 reasoning_effort（关思考）、并发闸门、熔断与日志（此前失败完全静默）。
"""

import base64
import os
import re
import threading
import time
from pathlib import Path

import requests

from .glm_upstream import (
    UPSTREAM_FAILURE_STATUS,
    now_str,
    reasoning_extras,
    upstream_breaker,
)


# 2026-11-26: 区域由 0~42% 扩到 0~85%——收文章的 "Date:YYYY-MM-DD" 打印在页面约 70% 处，
# 旧区域把它截在外面，导致收文日期从未进入识别（实测市教委公文）。高度略增以覆盖顶部日期行。
OCR_REGION = tuple(float(x) for x in os.getenv("OCR_TOP_LEFT_REGION", "0,0,0.85,0.20").split(","))
OCR_RENDER_SCALE = float(os.getenv("OCR_RENDER_SCALE", "3"))

# 2026-11-23: 视觉识别由 qwen 切换为 GLM5.3-Flash（与字段提取同平台的 VLM 能力）
VLM_API_URL = os.getenv("VLM_API_URL", "").rstrip("/")
VLM_API_KEY = os.getenv("VLM_API_KEY", "")
VLM_MODEL = os.getenv("VLM_MODEL", "")
VLM_TIMEOUT = float(os.getenv("VLM_TIMEOUT", "60"))

# 2026-11-29: 视觉调用此前不限流，并发上传时会同时打满上游；拿不到名额按"识别失败"处理（不影响主流程）
_VLM_SEMAPHORE = threading.BoundedSemaphore(int(os.getenv("VLM_MAX_CONCURRENCY", "4")))
_VLM_QUEUE_WAIT_S = float(os.getenv("VLM_QUEUE_WAIT_S", "30"))

# 首页顶部截图的深色像素占比低于此值视为空白（实测：空白页为 0，有文字的在 1.7% 以上）
OCR_MIN_INK_RATIO = float(os.getenv("OCR_MIN_INK_RATIO", "0.001"))
_DARK_BYTES = bytes(range(160))
# 视觉识别的采样温度：首次 0（结果稳定可复现），失败重试时用 VLM_RETRY_TEMPERATURE
VLM_TEMPERATURE = float(os.getenv("VLM_TEMPERATURE", "0"))
VLM_RETRY_TEMPERATURE = float(os.getenv("VLM_RETRY_TEMPERATURE", "0.3"))

_PROMPT = (
    "这是公文首页顶部的收文登记章区域截图。请识别图中所有文字"
    "（如收文机关From、收文单位To、收文日期 Date 及时间 Time、条码号、收文编号/字号等），"
    "特别注意右上角的 Date 日期字段必须识别出来，"
    "每行一条纯文本输出，不要markdown格式、不要加说明或注释，"
    "不确定的按最可能的字形输出，不要推测不存在的内容。\n"
    "全部文字输出完后，最后再另起两行，严格按下面格式输出（图中没有就在冒号后留空）：\n"
    # 2026-11-30: 这里不能写真实样例——无收文章的文件上，模型（Qwen 实测）会把样例原样抄成收文编号
    "收文编号：图中手写或盖印的本校收文编号，按看到的字形原样抄写，只抄编号所在的那一行。"
    "它的样式固定是「类别文字＋[四位年份]＋序号＋号」：年份是四位数字，前后各有一个方括号，只会是方括号[ ]，"
    "不会是圆括号或其他括号。手写的方括号很容易被看成数字1、竖线、圆括号或花括号——"
    "类别文字后面紧跟的、以及四位年份后面紧跟的这类笔画，都按方括号[ 和 ]输出。它不是版头下方的发文字号。"
    "图中没有这样的手写或盖印编号时，冒号后必须留空，不得编造，也不得填写发文字号\n"
    "收文日期：Date 后面的日期，原样抄写；图中没有 Date 就留空"
)

_RECEIPT_NO_RE = re.compile(r"^\s*收文编号\s*[:：]\s*(.*?)\s*$")
_RECEIPT_DATE_RE = re.compile(r"^\s*收文日期\s*[:：]\s*(.*?)\s*$")
_EMPTY_MARKERS = {"", "无", "空", "（空）", "(空)", "留空", "无收文编号", "未识别", "-", "—"}


def _render_top_left_png(pdf_path: Path) -> bytes:
    """渲染首页顶部区域为彩色 PNG。"""
    return _render_top_left(pdf_path)[0]


def _render_top_left(pdf_path: Path) -> tuple[bytes, float]:
    """渲染首页顶部区域，返回 (PNG, 墨迹占比)。墨迹占比 = 深色像素比例，用于识别空白截图。"""
    import fitz

    document = fitz.open(str(pdf_path))
    if not document.page_count:
        raise ValueError("PDF没有页面")
    page = document.load_page(0)
    left, top, right, bottom = OCR_REGION
    # clip 直接用页面坐标系（归一化区域 × 页面尺寸），一次渲染出目标区域
    rect = page.rect
    clip = fitz.Rect(rect.width * left, rect.height * top, rect.width * right, rect.height * bottom)
    scale = OCR_RENDER_SCALE
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, clip=clip)
    # 取绿色通道：黑字和红章在绿色通道里都是深色；在 C 层计数，不逐像素循环
    green = pixmap.samples[1::pixmap.n]
    ink_ratio = (len(green) - len(green.translate(None, _DARK_BYTES))) / max(len(green), 1)
    return pixmap.tobytes("png"), ink_ratio


def parse_receipt_lines(text: str) -> dict:
    """从 VLM 输出中取固定格式的"收文编号：/收文日期："行（取最后一次出现）。

    返回 {"receipt_no": str|None, "receipt_date": str|None}；None 表示模型没按格式输出该行
    （上层据此退回由文本模型填写），空串表示模型明确表示图中没有。
    """
    receipt_no = None
    receipt_date = None
    for line in (text or "").splitlines():
        m = _RECEIPT_NO_RE.match(line)
        if m:
            receipt_no = m.group(1)
            continue
        m = _RECEIPT_DATE_RE.match(line)
        if m:
            receipt_date = m.group(1)

    def _clean(value):
        if value is None:
            return None
        value = value.strip().strip("<>").strip()
        return "" if value in _EMPTY_MARKERS else value

    return {"receipt_no": _clean(receipt_no), "receipt_date": _clean(receipt_date)}


def _failed(error: str) -> dict:
    return {"text": "", "confidence": 0.0, "error": error, "receipt_no": None, "receipt_date": None}


def extract_first_page_top_left(pdf_path: Path, request_id: str = "-") -> dict:
    """用 VLM 识别首页左上角收文章；失败时返回空结果（不影响主流程）。"""
    if not (VLM_API_URL and VLM_API_KEY and VLM_MODEL):
        return _failed("VLM 未配置(VLM_API_URL/KEY/MODEL)")

    t_wait = time.monotonic()
    if not _VLM_SEMAPHORE.acquire(timeout=_VLM_QUEUE_WAIT_S):
        print(f"[收文章] {now_str()} rid={request_id} 排队 {time.monotonic() - t_wait:.0f}s 未获得名额，跳过视觉识别", flush=True)
        return _failed("VLM识别失败: 排队超时")
    try:
        return _recognize(pdf_path, request_id)
    except Exception as exc:
        print(f"[收文章] {now_str()} rid={request_id} 区域识别异常: {type(exc).__name__}: {exc}", flush=True)
        return _failed(f"区域识别异常: {type(exc).__name__}: {exc}")
    finally:
        _VLM_SEMAPHORE.release()


def _recognize(pdf_path: Path, request_id: str) -> dict:
    png, ink_ratio = _render_top_left(pdf_path)
    if ink_ratio < OCR_MIN_INK_RATIO:
        # 空白截图不送模型：实测模型对着空白图会凭空编出收文编号甚至整段抬头
        print(f"[收文章] {now_str()} rid={request_id} 首页顶部为空白（墨迹占比 {ink_ratio:.4%}），不做视觉识别", flush=True)
        return {"text": "", "confidence": 1.0, "error": None, "receipt_no": "", "receipt_date": ""}
    b64 = base64.b64encode(png).decode()
    payload = {
        "model": VLM_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": _PROMPT},
            ],
        }],
        # GLM5.3-Flash 的 enable_thinking=false 压不住思考（实测 2.5k~14k 字）；2026-11-29 实测
        # reasoning_effort=low 有效（思考 ~1 token，0.8s 返回，识别质量不降）。16000 预算作兜底。
        "max_tokens": 16000,
        "chat_template_kwargs": {"enable_thinking": False},
        **reasoning_extras("VLM_REASONING_EFFORT"),
        # 2026-12-01: 此前没传温度，用的是平台默认值（带随机性）——同一张图的手写年份时对时错
        # （2026 被抽成 2025/2005/2056）。实测温度 0 下 4 种条件各 10 次全部一致且正确。
        "temperature": VLM_TEMPERATURE,
    }
    headers = {"Authorization": f"Bearer {VLM_API_KEY}"}

    last_err = None
    for attempt in range(1, 3):  # 网关偶发 400/超时/空结果，重试一次
        # 温度 0 下原样重试只会得到同样的结果，所以重试那次给一点随机性
        payload["temperature"] = VLM_TEMPERATURE if attempt == 1 else max(VLM_TEMPERATURE, VLM_RETRY_TEMPERATURE)
        if not upstream_breaker.allow():
            last_err = "上游熔断中"
            print(f"[收文章] {now_str()} rid={request_id} 上游熔断中，跳过视觉识别", flush=True)
            break
        t0 = time.monotonic()
        finish = reasoning = None
        try:
            resp = requests.post(
                f"{VLM_API_URL}/chat/completions",
                headers=headers, json=payload, timeout=VLM_TIMEOUT,
            )
            status = resp.status_code
            if status == 200:
                upstream_breaker.record_success()
                body = resp.json()
                choice = (body.get("choices") or [{}])[0] or {}
                finish = choice.get("finish_reason")
                reasoning = (body.get("usage") or {}).get("reasoning_tokens")
                text = ((choice.get("message") or {}).get("content") or "").strip()
                if text:
                    parsed = parse_receipt_lines(text)
                    print(
                        f"[收文章] {now_str()} rid={request_id} attempt={attempt} http=200 "
                        f"total={time.monotonic() - t0:.1f}s finish={finish} reasoning_tok={reasoning} "
                        f"out_len={len(text)} receipt_no_line={'有' if parsed['receipt_no'] is not None else '无'}",
                        flush=True,
                    )
                    return {"text": text, "confidence": 1.0, "error": None, **parsed}
                last_err = f"模型未返回内容(finish={finish})"
            else:
                if status in UPSTREAM_FAILURE_STATUS:
                    upstream_breaker.record_failure()
                last_err = f"HTTP {status}"
        except requests.exceptions.RequestException as exc:
            upstream_breaker.record_failure()
            last_err = f"{type(exc).__name__}: {exc}"
        print(
            f"[收文章] {now_str()} rid={request_id} attempt={attempt} 失败: {last_err} "
            f"total={time.monotonic() - t0:.1f}s",
            flush=True,
        )
        if attempt == 1:
            time.sleep(2)
    return _failed(f"VLM识别失败: {last_err}")
