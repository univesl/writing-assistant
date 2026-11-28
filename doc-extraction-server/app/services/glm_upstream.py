"""GLM 上游（字段提取文本调用 + 收文章视觉调用共用同一平台）的公共设施。

2026-11-29:
- 思考控制：该网关忽略 chat_template_kwargs.enable_thinking / thinking.type / reasoning_effort=none，
  实测只有 reasoning_effort="low" 生效（思考 600+ → ~14 token，耗时降为 1/4，提取结果一致）。
- 熔断：上游连续失败时短暂停止调用，避免故障期间每个请求都等满预算、并持续向上游堆积重试。
"""

import os
import threading
import time
from datetime import datetime


def reasoning_extras(env_name: str) -> dict:
    """返回要合并进请求体的思考控制参数；环境变量设为空串可关闭（回到不传该参数）。"""
    effort = os.getenv(env_name, "low").strip()
    return {"reasoning_effort": effort} if effort else {}


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class CircuitBreaker:
    """连续失败 threshold 次后熔断 cooldown 秒；熔断期满后放行，再失败一次立即重新熔断，成功一次复位。"""

    def __init__(self, threshold: int, cooldown_s: float):
        self.threshold = max(1, threshold)
        self.cooldown_s = cooldown_s
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._open_until

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._open_until = time.monotonic() + self.cooldown_s
                # 保持在阈值-1：冷却结束后的首个请求若仍失败，立即再次熔断
                self._failures = self.threshold - 1
                print(f"[GLM熔断] {now_str()} 上游连续失败 {self.threshold} 次，暂停调用 {self.cooldown_s:.0f}s", flush=True)

    def reset(self) -> None:
        self.record_success()


upstream_breaker = CircuitBreaker(
    int(os.getenv("GLM_BREAKER_THRESHOLD", "3")),
    float(os.getenv("GLM_BREAKER_COOLDOWN_S", "30")),
)

# 与 retryable_status 一致：这些状态码视为上游故障，计入熔断
UPSTREAM_FAILURE_STATUS = {429, 500, 502, 503, 504}
