#!/usr/bin/env python3
"""
字段提取模块
职责：从文档内容提取标准字段（混合策略：规则+LLM）
"""

import json
import re
import os
import time
from typing import Dict, List
from dataclasses import dataclass, field
from pathlib import Path
import requests

from .glm_upstream import (
    UPSTREAM_FAILURE_STATUS,
    now_str,
    reasoning_extras,
    upstream_breaker,
)


# 预定义模型配置（2026-09-16 移除 h3i 平台默认值，部署环境必须显式配置 FIELD_EXTRACTION_API_URL）
def _field_base_url() -> str:
    # 2026-10-10: 只认 FIELD_EXTRACTION_* 配置（此前的 LLM_*/MODEL_* fallback 为 wa-backend 拷贝残留）
    api_url = os.getenv("FIELD_EXTRACTION_API_URL")
    if api_url:
        return api_url.rstrip("/")
    base = os.getenv("FIELD_EXTRACTION_API_BASE", "").rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


FIELD_EXTRACTION_MODEL_ID = os.getenv("FIELD_EXTRACTION_MODEL_ID", "qwen2.5-72b")
FIELD_EXTRACTION_MODEL_NAME = os.getenv("FIELD_EXTRACTION_MODEL_NAME", "")
FIELD_EXTRACTION_API_KEY = os.getenv("FIELD_EXTRACTION_API_KEY", "")
FIELD_EXTRACTION_TIMEOUT = float(os.getenv("FIELD_EXTRACTION_TIMEOUT", "150"))
# 整个提取过程（含所有重试）的总时长预算；到点即停止重试并带原因返回，
# 避免并发时单个请求无限期占住线程（此前最坏 180s×3+退避 ≈ 550s，实测出现 743s）
FIELD_EXTRACTION_TOTAL_BUDGET = float(os.getenv("FIELD_EXTRACTION_TOTAL_BUDGET", "150"))
# 送入模型的正文长度上限：超长时保留头部 + 尾部（文末落款/成文日期在尾部），中间省略。
# 25 页公文样本约 1.2 万字，默认上限下不会被截断。
FIELD_EXTRACTION_MAX_CHARS = int(os.getenv("FIELD_EXTRACTION_MAX_CHARS", "20000"))
FIELD_EXTRACTION_TAIL_CHARS = int(os.getenv("FIELD_EXTRACTION_TAIL_CHARS", "4000"))
# 本单位名称：时间节点只取"与本单位相关"的那一个，需要告诉模型本单位是谁
OWN_UNIT_NAME = os.getenv("OWN_UNIT_NAME", "北京航空航天大学").strip() or "北京航空航天大学"
OWN_UNIT_ALIASES = os.getenv("OWN_UNIT_ALIASES", "北航、我校、本校").strip()
# 2026-11-29: 需求样例中没有"收文日期"，暂不识别——字段保留（兼容接口），固定返回空字符串。
# 原识别来源是首页顶部传真头的 "Date:" 行（传真/系统接收时间），无传真头时易把其他日期误当作收文日期。
# 需要恢复时设 RECEIPT_DATE_ENABLED=true 即可。
RECEIPT_DATE_ENABLED = os.getenv("RECEIPT_DATE_ENABLED", "false").strip().lower() in ("1", "true", "yes")


AVAILABLE_MODELS = {
    FIELD_EXTRACTION_MODEL_ID: {
        "model": FIELD_EXTRACTION_MODEL_NAME,
        "base_url": _field_base_url(),
        "api_key": FIELD_EXTRACTION_API_KEY
    },
}


@dataclass
class FieldDef:
    """字段定义"""
    name: str
    description: str
    field_type: str = "text"
    rule_extractable: bool = True
    patterns: List[str] = field(default_factory=list)
    # derived=True：不交给模型提取，由代码从其他字段推导（如收文编号拆分出的两段）
    derived: bool = False


# 标准字段配置（12 个模型提取字段 + 2 个由收文编号拆分出的派生字段）
DEFAULT_FIELDS = [
    FieldDef("文件标题", "文档的标题名称", "text", True, [
        r'#\s*([^\n]+)',
        r'关于印发[《《]([^》]+)[》》]',
    ]),
    FieldDef("来文单位", "发文单位/机构", "text", True, [
        r'([\u4e00-\u9fa5]{2,}(?:大学|学院|委员会|部|厅|局))',
    ]),
    FieldDef("来文字号", "发文机关的发文字号（位于标题下方或版头，如'京气发〔2026〕31号'）；注意不是收文登记章上的收文编号",
             "text", True, [
        r'([\u4e00-\u9fa5]+[字发][〔\[]\d{4}[〕\]]\s*\d+\s*号)',
    ]),
    FieldDef("收文编号", "本校收文登记章上的收文编号（首页左上角，如'行政上级〔2026〕1078号'），来自收文章识别结果", "text", False),
    # 2026-12-01: 收文编号拆成两段单独返回（前端分两个框展示）；由代码拆分，不经过模型
    FieldDef("收文类别", "收文编号的类别部分（年份括号之前的文字，如'行政上级'、'信件'）", "text", False, derived=True),
    FieldDef("收文序号", "收文编号去掉类别后的剩余部分（如'[2026]1078号'）", "text", False, derived=True),
    FieldDef("原文日期", "文档原始日期", "date", True, [
        r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日',
        r'(\d{4}-\d{2}-\d{2})',
    ]),
    FieldDef("紧急程度", "文档紧急程度", "select", True, [
        r'紧急程度[：:]\s*(急件|特急|加急|平件)',
    ]),
    FieldDef("阅文/办文", "文档处理类型", "select", False),
    FieldDef("时间节点", "正文中对本单位提出时间要求的节点，只取一个：与本单位最相关、且最先到来的日期（只输出日期本身）", "text", False),
    FieldDef("收文日期", "收到文档的日期", "date", False),
    FieldDef("关联文件", "相关关联文件", "text", False),
    FieldDef("备注", "备注说明", "text", False),
    FieldDef("是否需明确建议牵头单位", "是否需要明确牵头单位", "checkbox", False),
]


class FieldExtractor:
    """字段提取器"""

    def __init__(self, llm_config: Dict = None, fields: List[FieldDef] = None, model_name: str = None):
        """
        初始化
        
        Args:
            llm_config: {"model": "", "base_url": "", "api_key": ""}
                     如果为None，可以使用 model_name 选择预定义模型
            fields: 字段定义列表，默认使用 DEFAULT_FIELDS
            model_name: 预定义模型名称，如 "qwen3-235b", "deepseek-r1-70b" 等
        """
        if llm_config:
            self.llm_config = llm_config
        elif model_name and model_name in AVAILABLE_MODELS:
            self.llm_config = AVAILABLE_MODELS[model_name]
        else:
            # 默认使用第一个模型
            self.llm_config = list(AVAILABLE_MODELS.values())[0]
        
        self.fields = fields or DEFAULT_FIELDS
    
    @classmethod
    def list_available_models(cls) -> List[str]:
        """列出所有可用的预定义模型"""
        return list(AVAILABLE_MODELS.keys())
    
    @classmethod
    def from_model(cls, model_name: str = None):
        """通过模型名称快速创建提取器
        
        Args:
            model_name: 模型名称，默认使用 qwen2.5-72b (Qwen2.5-72B-Instruct)
        """
        # 默认使用 Qwen2.5-72B 模型（与文档生成保持一致）
        if model_name is None:
            model_name = FIELD_EXTRACTION_MODEL_ID
        
        if model_name not in AVAILABLE_MODELS:
            raise ValueError(f"未知模型: {model_name}. 可用模型: {list(AVAILABLE_MODELS.keys())}")
        return cls(model_name=model_name)

    def extract(self, content: str, supplemental_content: str = "", request_id: str = "-") -> Dict[str, str]:
        """
        从文档内容提取字段（全部使用大模型）

        Args:
            content: 文档文本内容
            request_id: 仅用于日志串联

        Returns:
            {字段名: 提取值}
        """
        self.last_error = None  # 最近一次失败原因（成功为 None），供上层区分故障类型
        self.request_id = request_id
        self.heading_unit = _duplicated_heading_unit(content)
        # 模型只提取非派生字段；派生字段（收文类别/收文序号）先占位为空，由上层从收文编号拆分填入
        llm_fields = [f for f in self.fields if not f.derived]
        llm_results = self._extract_by_llm(content, llm_fields, supplemental_content)

        # 按字段定义的顺序输出，确保所有字段都有值（找不到的填空字符串）
        results = {f.name: llm_results.get(f.name, "") for f in self.fields}
        self._verify_deadline(results, content)
        self._fix_title_with_heading_unit(results)
        return results

    def _fix_title_with_heading_unit(self, results: Dict[str, str]) -> None:
        """版头与标题首行重复的文件：标题缺了开头的单位名时由代码补上（不依赖模型是否照做）。"""
        unit, title = getattr(self, "heading_unit", ""), results.get("文件标题", "")
        if unit and title and not title.startswith(unit):
            results["文件标题"] = unit + title

    def _verify_deadline(self, results: Dict[str, str], content: str) -> None:
        """时间节点防编造：模型给的日期必须能在原文里找到对应的"几月几日"，否则退到落款的成文日期。

        实测模型会把"11月份开始""2006—2007年"补成"11月1日""1月1日"，提示词约束不住，所以用代码核对。
        """
        deadline = results.get("时间节点", "")
        if not deadline or _date_in_text(deadline, content):
            return
        fallback = results.get("原文日期", "")
        if not _date_in_text(fallback, content):
            fallback = ""
        print(f"[字段提取] {now_str()} rid={getattr(self, 'request_id', '-')} 时间节点 {deadline!r} 原文中找不到对应日期，"
              f"改用成文日期 {fallback!r}", flush=True)
        results["时间节点"] = fallback

    def extract_from_file(self, file_path: Path) -> Dict[str, str]:
        """从 Markdown 文件提取字段"""
        if not file_path.exists():
            return {f.name: "" for f in self.fields}

        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # 截断避免过长
        max_len = 8000
        if len(content) > max_len:
            content = content[:max_len] + "\n..."

        return self.extract(content)

    def batch_extract(self, doc_paths: List[Path]) -> Dict[str, Dict[str, str]]:
        """批量提取多个文档"""
        results = {}
        for path in doc_paths:
            print(f"处理: {path.name}")
            results[path.name] = self.extract_from_file(path)
        return results

    def _extract_by_rules(self, content: str) -> Dict[str, str]:
        """规则提取"""
        results = {}

        for field in self.fields:
            if not field.rule_extractable:
                continue

            for pattern in field.patterns:
                matches = re.findall(pattern, content)
                if matches:
                    match = matches[0]
                    if isinstance(match, tuple):
                        value = ''.join(match).strip()
                    else:
                        value = match.strip()

                    value = self._clean_value(value, field.name)

                    if value:
                        results[field.name] = value
                        break

        return results

    def _extract_by_llm(self, content: str, fields: List[FieldDef], supplemental_content: str = "") -> Dict[str, str]:
        """LLM 提取（使用大模型从文档中提取所有字段）"""
        if not fields:
            return {}
        rid = getattr(self, "request_id", "-")
        empty = {f.name: "" for f in fields}

        # 2026-11-26 移除了旧的 8000 字硬截断（会丢文末落款日期）；2026-11-29 改为宽松上限，
        # 超长时保留头部 + 尾部，防极端长文拖慢上游
        content = _cap_content(content)

        # 2026-09-21: 精简 prompt——冗长规则措辞会触发 GLM 超长思考（1.5万+字），
        # 耗尽 max_tokens 导致正文为空；紧凑版实测可正常输出全部字段
        field_names = "、".join(f.name for f in fields)
        # 2026-12-01: 版头与标题首行是同一单位名（开头连续两行相同）时由代码判定，只对这类文件要求标题带单位名。
        # 此前对所有文件都这样提示，模型会把普通红头文件的版头也拼进标题。
        heading_unit = getattr(self, "heading_unit", "")
        title_rule = (f'本文开头"{heading_unit}"连续出现两次：第一处是版头，第二处是标题首行，'
                      f'文件标题必须以"{heading_unit}"开头并接上后面的事由；') if heading_unit else ""
        if RECEIPT_DATE_ENABLED:
            receipt_date_rule = "- 收文日期=【收文登记章识别结果】里的日期（Date 行），有就填，没有则为空；\n"
        else:
            receipt_date_rule = "- 收文日期一律为空字符串（暂不识别）；\n"
        system_prompt = f"""从公文中提取字段，输出JSON对象（键为字段名，未提及的字段值为""），只输出JSON不输出其他内容。
字段：{field_names}
规则：文件标题取具体事由标题（如"关于XX的通知"），标题跨多行时合并为一行，不取"XX大学文件"类版头；{title_rule}编号按原文样式保留标点（〔〕[]【】）；
- 来文字号=发文机关的文号（标题下方或版头处，如"京气发〔2026〕31号"），正文没有则为空；
- 收文编号=【收文登记章识别结果】里本校的收文编号那一行（样式是"类别文字+[四位年份]+序号+号"，年份外只会是方括号[]），与来文字号是两回事，不要混填；识别结果里有该行就原样填入（哪怕数字可能有误）；没有【收文登记章识别结果】或其中没有该行时必须为空，不得编造；
{receipt_date_rule}- 原文日期=正文落款处的成文日期；【收文登记章识别结果】里的日期（收文/传真时间）不是原文日期，不要拿它填原文日期；
- 日期输出"2024年3月15日"格式；紧急程度取关键词（特急/急件/加急/平件），无明文则为空；
- 时间节点=**只输出一个日期**：正文中要求本单位在某个时间前（或某个时间）做某事的节点，如报送/报名/反馈/提交的截止日期、会议或培训的举办日期、报到日期、办理时限。本单位指{OWN_UNIT_NAME}（{OWN_UNIT_ALIASES}），正文中"各高校""各高等学校""各有关高校""各单位""各有关单位""各学院""各部门"等包含本单位的称呼也算本单位；只针对其他特定单位或其他地区的日期不算。符合条件的日期有多个时，取其中时间最早（最先到来）的那一个；日期是一个区间时取起始日；原文省略年份的按成文日期所在年份补全。只采用原文明确写到具体哪一日的日期：只写到年或月的（如"11月份""2006—2007年"）以及"月初""春节前""年底前"这类模糊说法一律不算，更不得自行补上月份或日子。落款的成文日期、引用其他文件的日期、背景叙述中的日期都不算这类节点。如果正文里没有针对本单位的节点，不要留空，按顺序退而求其次：①取正文中针对其他单位或泛指的时间要求里最早到来的那个；②仍没有，就取正文中出现的最晚的一个日期（通常是落款的成文日期）。【收文登记章识别结果】里的日期任何情况下都不用。只有正文完全没有日期时才为空。只输出日期本身，不带任何事项或说明文字。"""

        if supplemental_content:
            supplemental_prompt = f"\n\n【收文登记章识别结果】（首页左上角，含本校收文编号、收文日期等）\n{supplemental_content[:3000]}\n"
        else:
            supplemental_prompt = ""
        user_content = content + supplemental_prompt

        # 2026-09-16: 对上游瞬时故障(限流/网关超时/网络抖动)自动重试，避免静默返回空字段
        retryable_status = UPSTREAM_FAILURE_STATUS
        max_attempts = 2  # 上游故障时第 3 次同样失败，只会让调用方多等一轮
        deadline = time.monotonic() + FIELD_EXTRACTION_TOTAL_BUDGET
        budget_error = f"上游响应过慢，已用尽 {FIELD_EXTRACTION_TOTAL_BUDGET:.0f}s 总时长预算"
        for attempt in range(1, max_attempts + 1):
            # 剩余预算不足一次调用则不再重试，直接带原因返回（保证有结果）
            remaining = deadline - time.monotonic()
            if attempt > 1 and remaining < 20:
                self.last_error = budget_error
                return empty
            # 上游连续失败时熔断：直接返回，不再向故障中的上游堆积请求
            if not upstream_breaker.allow():
                print(f"[字段提取] {now_str()} rid={rid} 上游熔断中，跳过调用", flush=True)
                self.last_error = "上游未响应: 上游连续失败，暂停调用"
                return empty
            per_call_timeout = min(FIELD_EXTRACTION_TIMEOUT, max(remaining, 10))
            stats = {"t0": time.monotonic(), "ttfb": None, "finish": None, "usage": {}}
            try:
                # 2026-09-21: 上游网关对非流式请求有 60s 硬超时，GLM 长思考会被 504 掐断，
                # 改用流式调用并聚合 content（流式下网关只限制读间隔，token 持续流出即可）
                with requests.post(
                    f"{self.llm_config['base_url']}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.llm_config.get('api_key', '')}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": self.llm_config.get("model", "GLM5.3-Flash_03KeFFoc1lLZc4s8"),
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_content}
                        ],
                        "temperature": 0.1,
                        # GLM5.3-Flash 的思考计入 max_tokens。2026-11-29 实测：该网关忽略 enable_thinking，
                        # 只有 reasoning_effort=low 能把思考压到几十 token（见 glm_upstream.py）。
                        # enable_thinking 保留无害；16000 预算作为兜底，正文不会被思考挤空。
                        "chat_template_kwargs": {"enable_thinking": False},
                        **reasoning_extras("FIELD_EXTRACTION_REASONING_EFFORT"),
                        "max_tokens": 16000,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    },
                    timeout=per_call_timeout,
                    stream=True
                ) as response:
                    # SSE 流未带 charset 时 requests 会用 latin-1 解码，中文全部变乱码导致字段匹配失败
                    response.encoding = "utf-8"
                    status = response.status_code
                    if status != 200:
                        self._log_call(rid, attempt, status, stats, 0)
                        if status in retryable_status:
                            upstream_breaker.record_failure()
                        if status in retryable_status and attempt < max_attempts:
                            print(f"[字段提取] {now_str()} rid={rid} API 返回错误: {status}（第 {attempt}/{max_attempts} 次，稍后重试）", flush=True)
                            time.sleep(5 * attempt)
                            continue
                        print(f"[字段提取] {now_str()} rid={rid} API 返回错误: {status}", flush=True)
                        self.last_error = f"上游拒绝: HTTP {status}"
                        return empty

                    text, over_budget = self._read_stream(response, deadline, stats)

                self._log_call(rid, attempt, 200, stats, len(text), over_budget=over_budget)
                parsed = self._parse_llm_response(text, fields)
                if over_budget:
                    # 流式输出持续不断但总耗时超预算：中断并带原因返回（此前流内不检查预算，可无限拖长）
                    upstream_breaker.record_failure()
                    if any(parsed.values()):
                        return parsed
                    self.last_error = budget_error
                    return empty
                upstream_breaker.record_success()
                if any(parsed.values()):
                    return parsed
                # finish=length 说明输出被 max_tokens 截断，原样重试大概率仍然为空，不再浪费预算
                if stats["finish"] == "length" or attempt >= max_attempts:
                    self.last_error = "模型未返回内容（重试耗尽）"
                    return parsed
                print(f"[字段提取] {now_str()} rid={rid} 模型返回空结果（第 {attempt}/{max_attempts} 次，重试）", flush=True)
                time.sleep(3)
                continue

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                    requests.exceptions.ChunkedEncodingError) as e:
                upstream_breaker.record_failure()
                self._log_call(rid, attempt, type(e).__name__, stats, 0)
                if attempt < max_attempts:
                    print(f"[字段提取] {now_str()} rid={rid} 网络异常: {e}（第 {attempt}/{max_attempts} 次，稍后重试）", flush=True)
                    time.sleep(5 * attempt)
                    continue
                print(f"[字段提取] {now_str()} rid={rid} LLM提取失败: {e}", flush=True)
                self.last_error = f"上游未响应: {type(e).__name__}"
                return empty
            except Exception as e:
                print(f"[字段提取] {now_str()} rid={rid} LLM提取失败: {e}", flush=True)
                self.last_error = f"提取异常: {type(e).__name__}: {str(e)[:120]}"
                return empty
        self.last_error = self.last_error or "模型未返回内容（重试耗尽）"
        return empty

    @staticmethod
    def _read_stream(response, deadline: float, stats: dict):
        """聚合 SSE 流的正文；记录首包时间、finish_reason、usage。返回 (正文, 是否超出总预算)。"""
        chunks = []
        for line in response.iter_lines(decode_unicode=True):
            if stats["ttfb"] is None:
                stats["ttfb"] = time.monotonic() - stats["t0"]
            if time.monotonic() > deadline:
                return "".join(chunks), True
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("usage"):
                stats["usage"] = obj["usage"]
            choice = (obj.get("choices") or [{}])[0] or {}
            delta = choice.get("delta") or {}
            if delta.get("content"):
                chunks.append(delta["content"])
            if choice.get("finish_reason"):
                stats["finish"] = choice["finish_reason"]
        return "".join(chunks), False

    @staticmethod
    def _log_call(rid, attempt, status, stats, out_len, over_budget=False):
        """每次上游调用一行日志（不含正文与密钥），用于排查慢/空/截断。"""
        usage = stats.get("usage") or {}
        reasoning = usage.get("reasoning_tokens")
        if reasoning is None:
            reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        ttfb = stats.get("ttfb")
        ttfb_text = "-" if ttfb is None else f"{ttfb:.1f}s"
        print(
            f"[字段提取] {now_str()} rid={rid} attempt={attempt} http={status} "
            f"ttfb={ttfb_text} total={time.monotonic() - stats['t0']:.1f}s "
            f"finish={stats.get('finish') or '-'} reasoning_tok={'-' if reasoning is None else reasoning} "
            f"completion_tok={usage.get('completion_tokens', '-')} out_len={out_len}"
            + (" over_budget=1" if over_budget else ""),
            flush=True,
        )

    def _parse_llm_response(self, text: str, fields: List[FieldDef]) -> Dict[str, str]:
        """解析 LLM 返回（兼容 ```json 围栏、前后多余文字；列表值用"；"拼接）"""
        results = {f.name: "" for f in fields}
        invalid = {"未提及", "无", "null", "None", "不详", ""}
        data = _load_json_object(text)
        if not data:
            return results
        for key in results:
            if key in data:
                value = _to_text(data[key])
                if value and value not in invalid:
                    results[key] = value
        return results

    def _clean_value(self, value: str, field_name: str) -> str:
        """清理值"""
        if not value:
            return ""
        value = value.strip()
        if field_name == "文件标题":
            value = value.lstrip('#').strip()
        return value

    def get_stats(self, results: Dict[str, str]) -> Dict:
        """获取统计信息"""
        filled = sum(1 for v in results.values() if v)
        return {
            "total": len(self.fields),
            "filled": filled,
            "fill_rate": f"{filled/len(self.fields)*100:.1f}%"
        }


_CN_DIGITS = "〇一二三四五六七八九"
_OUT_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _cn_number(n: int) -> str:
    """1~31 的中文数字写法（十、十一、二十、二十一、三十一）。"""
    if n < 10:
        return _CN_DIGITS[n]
    tens, ones = divmod(n, 10)
    return ("" if tens == 1 else _CN_DIGITS[tens]) + "十" + (_CN_DIGITS[ones] if ones else "")


def _date_in_text(date_text: str, content: str) -> bool:
    """模型给出的"X年M月D日"是否真的出现在原文中（原文须明确写到月和日）。

    兼容：阿拉伯数字（可带空格、前导 0）、"9月28—30日"这类区间起始日、2026-03-10 / 2026.3.10、中文数字（十月五日）。
    只核对"月+日"（原文常省略年份），目的是拦住把"11月份""2006—2007年"补全成具体日期的编造。
    """
    m = _OUT_DATE_RE.search(date_text or "")
    if not m:
        return False
    year, month, day = (int(x) for x in m.groups())
    patterns = [
        rf"(?<!\d)0?{month}\s*月\s*0?{day}(?!\d)",
        rf"(?<!\d){year}\s*[-./]\s*0?{month}\s*[-./]\s*0?{day}(?!\d)",
        rf"(?<![一二三四五六七八九十]){_cn_number(month)}月{_cn_number(day)}[日号]",
    ]
    return any(re.search(p, content) for p in patterns)


def _duplicated_heading_unit(content: str) -> str:
    """开头两行是同一个单位名、第三行以"关于"开头时，返回该单位名，否则返回空串。

    对应扫描公文"版头 = 标题首行"的排版（如：中国气象局办公室 / 中国气象局办公室 / 关于召开…的通知），
    这时第二处单位名属于标题。只认这种确定的形态；普通红头文件（版头只出现一次）不受影响。
    """
    lines = [re.sub(r"\s+", "", line) for line in (content or "").splitlines()]
    lines = [line for line in lines if line][:3]
    if len(lines) < 3:
        return ""
    first, second, third = lines
    if (first == second and 2 <= len(first) <= 30 and third.startswith("关于")
            and not first.endswith("文件") and not re.search(r"[\d〔〕\[\]（）()：:，,。]", first)):
        return first
    return ""


def _cap_content(content: str) -> str:
    """正文超过上限时保留头部 + 尾部（尾部含落款与成文日期），中间省略。"""
    limit = FIELD_EXTRACTION_MAX_CHARS
    if limit <= 0 or len(content) <= limit:
        return content
    tail = min(FIELD_EXTRACTION_TAIL_CHARS, limit // 2)
    head = limit - tail
    return content[:head] + "\n……（中间内容过长已省略）……\n" + content[-tail:]


def _load_json_object(text: str):
    """从模型输出中取出 JSON 对象；失败返回 None。"""
    if not text:
        return None
    s = text.strip()
    # reasoning_effort=low 下模型基本都会包一层 ```json ... ``` 围栏
    s = re.sub(r"^```[A-Za-z]*\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s)
    candidates = [s]
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        candidates.append(s[start:end + 1])  # 首个 { 到最后一个 }，值里含 } 也不会截断
    match = re.search(r"\{[\s\S]*?\}", s)
    if match:
        candidates.append(match.group())
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _to_text(value) -> str:
    """字段值统一为字符串：列表用全角分号拼接（避免输出 "['a', 'b']"）。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "；".join(t for t in (_to_text(v) for v in value) if t)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()
