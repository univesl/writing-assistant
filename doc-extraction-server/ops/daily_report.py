#!/usr/bin/env python3
"""doc-extraction 每日巡检（只读）：从服务日志统计某一天的运行情况，写入报告文件并打印。

用法: daily_report.py [--date YYYY-MM-DD(默认昨天)] [--log 日志路径] [--out 报告目录]
crontab 每天早上执行一次；报告在 ~/logs/doc-extract-reports/YYYY-MM-DD.txt。
关注点：错误数、熔断次数、reasoning_tok 是否又变大（>500 说明关思考参数可能失效）、磁盘余量。
"""

import argparse
import re
import shutil
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ACCESS_RE = re.compile(r"^\[访问\] (\S+) (\S+) (\S+) (\S+) -> (\d+) (\d+)ms")
KV_RE = re.compile(r"(\w+)=(\S+)")


def pct(values, p):
    if not values:
        return "-"
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def fmt_ms(v):
    return "-" if v == "-" else f"{v / 1000:.1f}s"


def num(text):
    try:
        return float(text.rstrip("s"))
    except (TypeError, ValueError):
        return None


def build_report(day: str, log_path: Path) -> str:
    access = defaultdict(list)            # path -> [ms]
    access_status = defaultdict(Counter)  # path -> status counts
    field_calls, field_http, field_finish = 0, Counter(), Counter()
    field_reason, field_total, field_over = [], [], 0
    field_events = Counter()
    ocr_ok, ocr_fail = 0, Counter()
    results, result_err, ocr_state, filled = 0, Counter(), Counter(), []
    check_outcome = Counter()
    breaker = 0

    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if day not in line[:40]:
                continue
            m = ACCESS_RE.match(line)
            if m and m.group(1) == day:
                path, status, ms = m.group(4), m.group(5), int(m.group(6))
                access[path].append(ms)
                access_status[path][status] += 1
                continue
            if not line.startswith("[") or f"] {day} " not in line[:40]:
                continue
            tag = line[1:line.index("]")]
            kv = dict(KV_RE.findall(line))
            if tag == "字段提取":
                if "attempt=" in line and "http=" in line:
                    field_calls += 1
                    field_http[kv.get("http", "-")] += 1
                    field_finish[kv.get("finish", "-")] += 1
                    if (r := num(kv.get("reasoning_tok"))) is not None:
                        field_reason.append(r)
                    if (t := num(kv.get("total"))) is not None:
                        field_total.append(t * 1000)
                    field_over += "over_budget=1" in line
                else:
                    msg = re.sub(r"^.*?rid=\S+\s*", "", line.strip())
                    field_events[re.split(r"[:：（(0-9]", msg, 1)[0].strip() or msg[:20]] += 1
            elif tag == "收文章":
                if "http=200" in line:
                    ocr_ok += 1
                elif "失败" in line or "异常" in line or "跳过" in line:
                    reason = line.split("失败:", 1)[-1].split("total=")[0].strip() if "失败:" in line else line.split(f"rid=", 1)[-1].split(" ", 1)[-1].strip()
                    ocr_fail[reason[:40]] += 1
            elif tag == "提取结果":
                results += 1
                err = line.split("error=", 1)[-1].strip()
                result_err["成功" if err == "None" else err.split(":")[0].split("：")[0][:30]] += 1
                ocr_state[kv.get("ocr", "-")] += 1
                if "/" in kv.get("filled", ""):
                    filled.append(int(kv["filled"].split("/")[0]))
            elif tag == "内容检查":
                outcome = next((p for p in line.split() if p.startswith("http=") or p in ("Timeout",) or p.endswith("Error")), "-")
                check_outcome[outcome] += 1
            elif tag == "GLM熔断":
                breaker += 1

    out = [f"doc-extraction 每日巡检 {day}", "=" * 40, "", "## 接口访问"]
    if not access:
        out.append("  (无访问)")
    for path in sorted(access):
        ms = access[path]
        st = " ".join(f"{k}:{v}" for k, v in sorted(access_status[path].items()))
        out.append(f"  {path:32s} n={len(ms):4d} p50={fmt_ms(pct(ms, 50))} p95={fmt_ms(pct(ms, 95))} max={fmt_ms(max(ms))}  状态[{st}]")

    out += ["", "## 字段提取（公文提取请求）"]
    if results:
        ok = result_err.get("成功", 0)
        out.append(f"  请求 {results} 个，成功 {ok} ({ok / results:.0%})，平均填充字段 {sum(filled) / max(len(filled), 1):.1f}")
        for k, v in result_err.most_common():
            if k != "成功":
                out.append(f"    失败: {k} × {v}")
        out.append(f"  收文章识别: {dict(ocr_state)}")
    else:
        out.append("  (无)")

    out += ["", "## GLM 上游调用"]
    out.append(f"  字段提取调用 {field_calls} 次  http{dict(field_http)}  finish{dict(field_finish)}  超预算 {field_over}")
    out.append(f"  耗时 p50={fmt_ms(pct(field_total, 50))} p95={fmt_ms(pct(field_total, 95))}；"
               f"reasoning_tok p50={pct(field_reason, 50)} p95={pct(field_reason, 95)} max={max(field_reason) if field_reason else '-'}")
    if field_reason and max(field_reason) > 500:
        out.append("  ⚠ reasoning_tok 出现 >500，关思考参数(reasoning_effort)可能已失效，需复测")
    out.append(f"  收文章视觉调用 成功 {ocr_ok} 次，失败 {sum(ocr_fail.values())} 次 {dict(ocr_fail) if ocr_fail else ''}")
    out.append(f"  熔断触发 {breaker} 次")
    for k, v in field_events.most_common():
        out.append(f"  事件: {k} × {v}")

    out += ["", "## 内容检查上游", f"  {dict(check_outcome) if check_outcome else '(无)'}"]

    out += ["", "## 主机"]
    for mount in ("/data", "/"):
        try:
            du = shutil.disk_usage(mount)
            warn = "  ⚠ 超过 90%" if du.used / du.total > 0.9 else ""
            out.append(f"  磁盘 {mount}: 已用 {du.used / du.total:.0%}，剩余 {du.free / 1024 ** 3:.0f}G{warn}")
        except OSError:
            pass
    try:
        with urllib.request.urlopen("http://127.0.0.1:8050/api/health", timeout=5) as r:
            out.append(f"  当前健康检查: HTTP {r.status}")
    except Exception as exc:  # noqa: BLE001
        out.append(f"  当前健康检查: 失败 {type(exc).__name__}")
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(date.today() - timedelta(days=1)).isoformat())
    ap.add_argument("--log", default=str(Path.home() / "logs/wa-doc-extract.log"))
    ap.add_argument("--out", default=str(Path.home() / "logs/doc-extract-reports"))
    args = ap.parse_args()
    report = build_report(args.date, Path(args.log))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.date}.txt").write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    main()
