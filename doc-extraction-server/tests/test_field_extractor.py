"""字段提取 / 收文章识别的单元测试（全部 mock 上游，不发真实请求）。"""

import json
import unittest
from unittest.mock import MagicMock, patch

import requests

from app.services import field_extractor as fe
from app.services import region_ocr
from app.services.glm_upstream import CircuitBreaker, upstream_breaker
from app.services.official_document_extractor import _apply_receipt_from_vision, _fill_receipt_parts, normalize_receipt_no, split_receipt_no


def _sse(*objs, done=True):
    lines = [f"data: {json.dumps(o, ensure_ascii=False)}" for o in objs]
    if done:
        lines.append("data: [DONE]")
    return lines


def _stream_response(lines, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.iter_lines.return_value = iter(lines)
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _content_chunks(text, finish="stop", usage=None):
    objs = [{"choices": [{"delta": {"content": text}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": finish}]}]
    if usage:
        objs.append({"choices": [], "usage": usage})
    return _sse(*objs)


FIELDS = [fe.FieldDef("文件标题", ""), fe.FieldDef("时间节点", ""), fe.FieldDef("收文编号", "")]


class FieldExtractorTests(unittest.TestCase):
    def setUp(self):
        upstream_breaker.reset()
        self.extractor = fe.FieldExtractor(
            llm_config={"model": "m", "base_url": "http://upstream.test/v1", "api_key": "k"},
            fields=FIELDS,
        )
        sleep_patch = patch("app.services.field_extractor.time.sleep")
        self.addCleanup(sleep_patch.stop)
        sleep_patch.start()

    def tearDown(self):
        upstream_breaker.reset()

    @patch("app.services.field_extractor.requests.post")
    def test_payload_sets_reasoning_effort_and_parses_fenced_json(self, mock_post):
        body = '```json\n{"文件标题": "关于{测试}的通知", "时间节点": ["2026年1月1日", "2026年2月1日"]}\n```'
        mock_post.return_value = _stream_response(
            _content_chunks(body, usage={"completion_tokens": 30, "reasoning_tokens": 2}))

        result = self.extractor.extract("正文：2026年1月1日开始，2月1日结束", request_id="t1")

        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(result["文件标题"], "关于{测试}的通知")
        self.assertEqual(result["时间节点"], "2026年1月1日；2026年2月1日")
        self.assertEqual(result["收文编号"], "")
        self.assertIsNone(self.extractor.last_error)

    @patch.dict("os.environ", {"FIELD_EXTRACTION_REASONING_EFFORT": ""})
    @patch("app.services.field_extractor.requests.post")
    def test_reasoning_effort_can_be_disabled_by_env(self, mock_post):
        mock_post.return_value = _stream_response(_content_chunks('{"文件标题": "A"}'))
        self.extractor.extract("正文")
        self.assertNotIn("reasoning_effort", mock_post.call_args.kwargs["json"])

    @patch("app.services.field_extractor.requests.post")
    def test_truncated_output_is_not_retried(self, mock_post):
        mock_post.return_value = _stream_response(_content_chunks("", finish="length"))

        result = self.extractor.extract("正文")

        self.assertEqual(mock_post.call_count, 1)
        self.assertFalse(any(result.values()))
        self.assertEqual(self.extractor.last_error, "模型未返回内容（重试耗尽）")

    @patch("app.services.field_extractor.requests.post")
    def test_empty_output_with_stop_is_retried_once(self, mock_post):
        mock_post.side_effect = [
            _stream_response(_content_chunks("", finish="stop")),
            _stream_response(_content_chunks('{"文件标题": "B"}')),
        ]
        result = self.extractor.extract("正文")
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(result["文件标题"], "B")
        self.assertIsNone(self.extractor.last_error)

    @patch("app.services.field_extractor.requests.post")
    def test_retryable_status_then_success(self, mock_post):
        mock_post.side_effect = [
            _stream_response([], status=503),
            _stream_response(_content_chunks('{"文件标题": "C"}')),
        ]
        result = self.extractor.extract("正文")
        self.assertEqual(result["文件标题"], "C")
        self.assertIsNone(self.extractor.last_error)

    @patch("app.services.field_extractor.requests.post")
    def test_non_retryable_status_keeps_error_contract(self, mock_post):
        mock_post.return_value = _stream_response([], status=404)
        self.extractor.extract("正文")
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(self.extractor.last_error, "上游拒绝: HTTP 404")

    @patch("app.services.field_extractor.FIELD_EXTRACTION_TOTAL_BUDGET", 0.0)
    @patch("app.services.field_extractor.requests.post")
    def test_stream_is_cut_when_total_budget_exceeded(self, mock_post):
        mock_post.return_value = _stream_response(_content_chunks('{"文件标题": "D"'))
        result = self.extractor.extract("正文")
        self.assertFalse(any(result.values()))
        self.assertTrue(self.extractor.last_error.startswith("上游响应过慢"))

    @patch("app.services.field_extractor.requests.post")
    def test_circuit_breaker_opens_after_consecutive_failures(self, mock_post):
        mock_post.side_effect = requests.exceptions.ReadTimeout("slow")

        self.extractor.extract("正文")  # 2 次失败
        self.assertEqual(self.extractor.last_error, "上游未响应: ReadTimeout")
        self.extractor.extract("正文")  # 第 3 次失败触发熔断，第 2 次尝试被拦截
        self.assertEqual(self.extractor.last_error, "上游未响应: 上游连续失败，暂停调用")
        calls = mock_post.call_count
        self.extractor.extract("正文")  # 熔断期内不再调用上游
        self.assertEqual(mock_post.call_count, calls)
        self.assertTrue(self.extractor.last_error.startswith("上游未响应:"))

    def test_breaker_resets_on_success_and_reopens_after_cooldown_failure(self):
        breaker = CircuitBreaker(threshold=2, cooldown_s=0)
        breaker.record_failure()
        breaker.record_success()
        breaker.record_failure()
        self.assertTrue(breaker.allow())
        breaker.record_failure()  # 达到阈值，cooldown=0 立即可放行
        self.assertTrue(breaker.allow())
        self.assertEqual(breaker._failures, 1)  # 冷却后再失败一次就会重新熔断

    def test_long_content_keeps_head_and_tail(self):
        with patch.object(fe, "FIELD_EXTRACTION_MAX_CHARS", 100), patch.object(fe, "FIELD_EXTRACTION_TAIL_CHARS", 20):
            text = "头" * 50 + "中" * 200 + "落款2026年1月1日" + "尾" * 5
            capped = fe._cap_content(text)
        self.assertTrue(capped.startswith("头" * 50))
        self.assertTrue(capped.endswith("落款2026年1月1日" + "尾" * 5))
        self.assertLess(len(capped), len(text))
        self.assertEqual(fe._cap_content("短文本"), "短文本")

    def test_parse_handles_plain_and_noisy_output(self):
        parse = self.extractor._parse_llm_response
        self.assertEqual(parse('{"文件标题": "E"}', FIELDS)["文件标题"], "E")
        self.assertEqual(parse('结果如下：{"文件标题": "F", "收文编号": "无"}谢谢', FIELDS),
                         {"文件标题": "F", "时间节点": "", "收文编号": ""})
        self.assertEqual(parse("not json", FIELDS), {"文件标题": "", "时间节点": "", "收文编号": ""})
        self.assertEqual(parse("", FIELDS)["文件标题"], "")


class ReceiptVisionTests(unittest.TestCase):
    def setUp(self):
        upstream_breaker.reset()
        for name, value in {"VLM_API_URL": "http://vlm.test/v1", "VLM_API_KEY": "k", "VLM_MODEL": "m"}.items():
            p = patch.object(region_ocr, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.render = patch("app.services.region_ocr._render_top_left", return_value=(b"png", 0.05))
        self.render.start()
        self.addCleanup(self.render.stop)
        p = patch("app.services.region_ocr.time.sleep")
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        upstream_breaker.reset()

    @patch("app.services.region_ocr.requests.post")
    def test_blank_crop_skips_model_and_returns_empty_receipt(self, mock_post):
        self.render.stop()
        with patch("app.services.region_ocr._render_top_left", return_value=(b"png", 0.0)):
            result = region_ocr.extract_first_page_top_left("x.pdf", request_id="t")
        self.render.start()
        mock_post.assert_not_called()
        self.assertIsNone(result["error"])
        self.assertEqual(result["receipt_no"], "")   # 明确为空 → 上层把收文编号置空

    def test_parse_receipt_lines(self):
        text = "From: To:北京航空航天大学办公室\nDate:2026-09-17 Time:15:18:43\n行政上级[2026]1078号\n收文编号：行政上级[2026]1078号\n收文日期: 2026-09-17"
        self.assertEqual(region_ocr.parse_receipt_lines(text),
                         {"receipt_no": "行政上级[2026]1078号", "receipt_date": "2026-09-17"})
        self.assertEqual(region_ocr.parse_receipt_lines("收文编号：\n收文日期：无"),
                         {"receipt_no": "", "receipt_date": ""})
        self.assertEqual(region_ocr.parse_receipt_lines("只有自由文本"),
                         {"receipt_no": None, "receipt_date": None})

    @staticmethod
    def _vlm_response(content, status=200, finish="stop"):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                                  "usage": {"reasoning_tokens": 1}}
        return resp

    @patch("app.services.region_ocr.requests.post")
    def test_vision_success_returns_receipt_fields(self, mock_post):
        mock_post.return_value = self._vlm_response("行政上级1078号\n收文编号：行政上级1078号\n收文日期：2026-09-17")
        result = region_ocr.extract_first_page_top_left("x.pdf", request_id="t")
        self.assertIsNone(result["error"])
        self.assertEqual(result["receipt_no"], "行政上级1078号")
        self.assertEqual(mock_post.call_args.kwargs["json"]["reasoning_effort"], "low")
        self.assertEqual(mock_post.call_args.kwargs["json"]["temperature"], 0)   # 首次调用温度 0，结果可复现

    @patch("app.services.region_ocr.requests.post")
    def test_vision_retry_uses_nonzero_temperature(self, mock_post):
        temps = []

        def fake_post(*args, **kwargs):
            temps.append(kwargs["json"]["temperature"])
            return self._vlm_response("" if len(temps) == 1 else "收文编号：信件[2026]100号")

        mock_post.side_effect = fake_post
        result = region_ocr.extract_first_page_top_left("x.pdf")
        self.assertEqual(temps, [0, 0.3])   # 温度 0 原样重试没有意义，重试给一点随机性
        self.assertEqual(result["receipt_no"], "信件[2026]100号")

    @patch("app.services.region_ocr.requests.post")
    def test_vision_empty_content_is_retried_then_fails(self, mock_post):
        mock_post.return_value = self._vlm_response("", finish="length")
        result = region_ocr.extract_first_page_top_left("x.pdf")
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(result["text"], "")
        self.assertIsNone(result["receipt_no"])
        self.assertTrue(result["error"].startswith("VLM识别失败"))

    def test_receipt_date_disabled_by_default(self):
        # 默认不识别收文日期：字段保留但固定为空，即使文本模型或视觉结果给了值
        fields = {"收文编号": "", "收文日期": "1996年10月6日", "文件标题": "T"}
        _apply_receipt_from_vision(fields, {"receipt_no": "行政上级[2026]1078号", "receipt_date": "2026-09-17"})
        self.assertEqual(fields, {"收文编号": "行政上级[2026]1078号", "收文日期": "", "文件标题": "T"})

    @patch("app.services.field_extractor.requests.post")
    def test_prompt_says_receipt_date_empty_when_disabled(self, mock_post):
        mock_post.return_value = _stream_response(_content_chunks('{"文件标题": "A"}'))
        upstream_breaker.reset()
        fe.FieldExtractor(llm_config={"model": "m", "base_url": "http://u/v1", "api_key": "k"},
                          fields=FIELDS).extract("正文")
        system_prompt = mock_post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("收文日期一律为空字符串", system_prompt)
        self.assertNotIn("Date 行", system_prompt)

    @patch("app.services.official_document_extractor.RECEIPT_DATE_ENABLED", True)
    def test_apply_receipt_from_vision(self):
        fields = {"收文编号": "文本模型改写的", "收文日期": "", "文件标题": "T"}
        _apply_receipt_from_vision(fields, {"receipt_no": "行政上级12036]1078号", "receipt_date": "2026-09-17"})
        self.assertEqual(fields, {"收文编号": "行政上级12036]1078号", "收文日期": "2026年9月17日", "文件标题": "T"})

        # VLM 有识别文本但没按固定格式输出：保留文本模型基于该文本的填写
        fields = {"收文编号": "保留", "收文日期": "保留"}
        _apply_receipt_from_vision(fields, {"text": "行政上级[2026]1078号", "receipt_no": None, "receipt_date": "看不清"})
        self.assertEqual(fields, {"收文编号": "保留", "收文日期": "保留"})

        # 防编造：VLM 明确表示没有收文编号 → 置空；完全没有视觉文本（非 PDF / 识别失败）→ 置空
        fields = {"收文编号": "模型照抄的样例", "收文日期": ""}
        _apply_receipt_from_vision(fields, {"text": "北京航空航天大学文件", "receipt_no": "", "receipt_date": ""})
        self.assertEqual(fields["收文编号"], "")
        fields = {"收文编号": "模型照抄的样例", "收文日期": ""}
        _apply_receipt_from_vision(fields, {"text": "", "receipt_no": None, "error": "仅对 PDF 启用"})
        self.assertEqual(fields["收文编号"], "")

        empty = {}
        _apply_receipt_from_vision(empty, {"receipt_no": "X"})
        self.assertEqual(empty, {})


class ReceiptSplitAndDeadlineTests(unittest.TestCase):
    def test_split_receipt_no(self):
        cases = {
            "信件[2026]100号": ("信件", "[2026]100号"),
            "行政上级〔2026〕1078号": ("行政上级", "〔2026〕1078号"),
            "行政上级（2026）1078号": ("行政上级", "（2026）1078号"),
            "行政上级12036]1078号": ("行政上级", "12036]1078号"),   # 识别有误也照样拆，不校正
            "行政上级 [2026] 1078号": ("行政上级", "[2026] 1078号"),
            "[2026]100号": ("", "[2026]100号"),
            "2026-100": ("", "2026-100"),
            "信件": ("信件", ""),
            "": ("", ""),
            None: ("", ""),
        }
        for raw, expected in cases.items():
            self.assertEqual(split_receipt_no(raw), expected, raw)

    def test_fill_receipt_parts(self):
        fields = {"收文编号": "信件[2026]100号", "收文类别": "", "收文序号": "", "文件标题": "T"}
        _fill_receipt_parts(fields)
        self.assertEqual(fields["收文编号"], "信件[2026]100号")
        self.assertEqual((fields["收文类别"], fields["收文序号"]), ("信件", "[2026]100号"))
        empty = {}
        _fill_receipt_parts(empty)
        self.assertEqual(empty, {})

    def test_brackets_normalized_to_square(self):
        for raw in ["行政上级(2026)1078号", "行政上级（2026）1078号", "行政上级〔2026〕1078号", "行政上级【2026】1078号",
                    "行政上级{2026}1078号", "行政上级［2026］1078号", "行政上级 [2026] 1078号", "行政上级[2026]1078号"]:
            self.assertEqual(normalize_receipt_no(raw), "行政上级[2026]1078号", raw)
        # 只改括号形状：认丢的括号、认错的数字不做推断
        self.assertEqual(normalize_receipt_no("行政上级12036]1078号"), "行政上级12036]1078号")
        self.assertEqual(normalize_receipt_no(""), "")
        self.assertEqual(normalize_receipt_no(None), "")
        fields = {"收文编号": "信件（2026）100号", "收文类别": "", "收文序号": ""}
        _fill_receipt_parts(fields)
        self.assertEqual(fields, {"收文编号": "信件[2026]100号", "收文类别": "信件", "收文序号": "[2026]100号"})
        self.assertEqual(fields["收文类别"] + fields["收文序号"], fields["收文编号"])

    @patch("app.services.field_extractor.requests.post")
    def test_derived_fields_not_sent_to_model_and_order_kept(self, mock_post):
        upstream_breaker.reset()
        # 模型即使自作主张返回了派生字段，也不采用
        mock_post.return_value = _stream_response(_content_chunks(
            '{"文件标题": "A", "时间节点": "2026年9月21日", "收文类别": "模型乱填"}'))
        result = fe.FieldExtractor(llm_config={"model": "m", "base_url": "http://u/v1", "api_key": "k"}).extract("请各高校于9月21日前报名")
        prompt = mock_post.call_args.kwargs["json"]["messages"][0]["content"]
        field_line = next(line for line in prompt.splitlines() if line.startswith("字段："))
        self.assertNotIn("收文类别", field_line)
        self.assertNotIn("收文序号", field_line)
        self.assertIn("只输出一个日期", prompt)
        self.assertIn("不要留空", prompt)
        self.assertIn("不得自行补上月份或日子", prompt)
        self.assertIn("北京航空航天大学", prompt)
        self.assertNotIn("全部日期", prompt)
        self.assertEqual(list(result), [f.name for f in fe.DEFAULT_FIELDS])
        self.assertEqual(len(result), 14)
        self.assertEqual(result["收文类别"], "")
        self.assertEqual(result["时间节点"], "2026年9月21日")
        keys = list(result)
        self.assertEqual(keys[keys.index("收文编号"):keys.index("收文编号") + 3], ["收文编号", "收文类别", "收文序号"])


class DeadlineGuardTests(unittest.TestCase):
    def test_date_in_text(self):
        ok = fe._date_in_text
        self.assertTrue(ok("2026年9月21日", "请于9月21日(周一)上午10时前报名"))
        self.assertTrue(ok("2026年9月28日", "定于2026 年 9 月 28 日至30日举办"))
        self.assertTrue(ok("2026年9月28日", "9月28—30日培训"))
        self.assertTrue(ok("2026年3月10日", "截止 2026-03-10"))
        self.assertTrue(ok("1996年10月5日", "国务院 一九九六年十月五日"))
        self.assertTrue(ok("2004年8月4日", "二○○四年八月四日"))
        self.assertTrue(ok("2025年12月21日", "十二月二十一日"))
        self.assertFalse(ok("1996年11月1日", "大检查从1996年11月份开始，于11月初进点"))
        self.assertFalse(ok("2006年1月1日", "同意于2006—2007年开展调查"))
        self.assertFalse(ok("2026年1月2日", "于11月21日前"))   # 不能把 11月21日 当成 1月2日
        self.assertFalse(ok("2026年2月1日", "十二月一日"))
        self.assertFalse(ok("", "9月21日"))

    @patch("app.services.field_extractor.requests.post")
    def test_fabricated_deadline_falls_back_to_signing_date(self, mock_post):
        upstream_breaker.reset()
        text = "大检查从1996年11月份开始。国务院 一九九六年十月五日"
        mock_post.return_value = _stream_response(_content_chunks('{"时间节点": "1996年11月1日", "原文日期": "1996年10月5日"}'))
        result = fe.FieldExtractor(llm_config={"model": "m", "base_url": "http://u/v1", "api_key": "k"}).extract(text)
        self.assertEqual(result["时间节点"], "1996年10月5日")

    @patch("app.services.field_extractor.requests.post")
    def test_real_deadline_is_kept(self, mock_post):
        upstream_breaker.reset()
        mock_post.return_value = _stream_response(_content_chunks('{"时间节点": "2026年9月21日", "原文日期": "2026年9月17日"}'))
        result = fe.FieldExtractor(llm_config={"model": "m", "base_url": "http://u/v1", "api_key": "k"}).extract("请各单位于9月21日前报名。2026年9月17日")
        self.assertEqual(result["时间节点"], "2026年9月21日")


class HeadingTitleTests(unittest.TestCase):
    def test_duplicated_heading_unit(self):
        dup = fe._duplicated_heading_unit
        self.assertEqual(dup("中国气象局办公室\n\n中国气象局办公室\n\n关于召开推进会的通知\n正文"), "中国气象局办公室")
        self.assertEqual(dup("中国气象局 办公室\n中国气象局办公室\n关于 召开会议的通知"), "中国气象局办公室")
        # 普通红头文件：版头只出现一次
        self.assertEqual(dup("北京市教育委员会\n\n关于举办培训班的通知\n各区教委："), "")
        self.assertEqual(dup("北京航空航天大学文件\n北京航空航天大学文件\n关于开展检查的通知"), "")
        self.assertEqual(dup("国务院\n国务院\n全国经济普查条例"), "")        # 第三行不是"关于"
        self.assertEqual(dup("京教发〔2026〕31号\n京教发〔2026〕31号\n关于召开会议的通知"), "")
        self.assertEqual(dup(""), "")

    def _run(self, content, model_title):
        upstream_breaker.reset()
        with patch("app.services.field_extractor.requests.post") as mock_post:
            mock_post.return_value = _stream_response(_content_chunks(json.dumps({"文件标题": model_title}, ensure_ascii=False)))
            result = fe.FieldExtractor(llm_config={"model": "m", "base_url": "http://u/v1", "api_key": "k"}).extract(content)
            messages = mock_post.call_args.kwargs["json"]["messages"]
        return result["文件标题"], messages[0]["content"], messages[1]["content"]

    def test_duplicate_heading_title_gets_unit(self):
        content = "中国气象局办公室\n\n中国气象局办公室\n\n关于召开推进会的通知\n正文"
        title, prompt, _ = self._run(content, "关于召开推进会的通知")
        self.assertEqual(title, "中国气象局办公室关于召开推进会的通知")      # 模型漏了，代码补上
        self.assertIn('文件标题必须以"中国气象局办公室"开头', prompt)
        title, _, _ = self._run(content, "中国气象局办公室关于召开推进会的通知")
        self.assertEqual(title, "中国气象局办公室关于召开推进会的通知")      # 模型照做了，不重复拼接

    def test_normal_letterhead_not_prepended(self):
        title, prompt, user = self._run("北京市教育委员会\n\n关于举办培训班的通知\n各区教委：", "关于举办培训班的通知")
        self.assertEqual(title, "关于举办培训班的通知")
        self.assertNotIn("连续出现两次", prompt)
        self.assertNotIn("请核对文件标题", user)
        self.assertIn('不取"XX大学文件"类版头', prompt)


class RequestContextTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from app.extractor_main import app
        self.client = TestClient(app)

    def test_health_still_ok(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    @patch("app.routers.official_document_extractions.extract_from_base64")
    def test_request_id_reaches_sync_route(self, mock_extract):
        from app.services.request_context import current_request_id

        mock_extract.side_effect = lambda **kw: {
            "filename": "a.txt", "file_type": "text", "content_length": 1,
            "fields": {"rid": current_request_id()},
        }
        import io
        import re
        from contextlib import redirect_stdout

        payload = {"filename": "a.txt", "content_base64": "YQ=="}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rid = self.client.post("/api/documents/extractions", json=payload).json()["fields"]["rid"]
        logged = re.search(r"\[访问\] .* rid=([0-9a-f]{8})", buf.getvalue())
        self.assertIsNotNone(logged, buf.getvalue())
        self.assertEqual(rid, logged.group(1))  # 业务代码拿到的 rid 与访问日志一致


if __name__ == "__main__":
    unittest.main()
