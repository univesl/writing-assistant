"""请求级上下文：在访问日志中间件里生成 rid，业务代码读取同一个 rid，便于把一次请求的多行日志串起来。

contextvars 会随 starlette 的 run_in_threadpool 复制到工作线程，同步路由里也能读到。
"""

import uuid
from contextvars import ContextVar

request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def new_request_id() -> str:
    return uuid.uuid4().hex[:8]


def current_request_id() -> str:
    """当前请求的 rid；不在请求上下文中（如单测、脚本）时现生成一个。"""
    return request_id_var.get() or new_request_id()
