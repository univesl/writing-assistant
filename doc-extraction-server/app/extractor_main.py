from contextlib import asynccontextmanager
from datetime import datetime
import os
import traceback as _tb
from pathlib import Path
import time

from anyio import to_thread
from dotenv import load_dotenv

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse


# 字段提取服务独立部署时，配置文件位于项目根目录；必须在导入路由和服务模块前加载。
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

from .routers import official_document_extractions as official_document_extractions_router
from .services.request_context import new_request_id, request_id_var


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 2026-11-29: 同步路由（extractions/file-guard）与 text-guard 的批量审查共用 anyio 线程池（默认 40），
    # 单个字段提取可占用线程数分钟，扩容避免互相饿死。只扩容，不改任何路由行为。
    limiter = to_thread.current_default_thread_limiter()
    limiter.total_tokens = max(limiter.total_tokens, int(os.getenv("THREADPOOL_SIZE", "64")))
    print(f"[启动] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 线程池上限 {limiter.total_tokens}", flush=True)
    yield


app = FastAPI(
    title="Document Extraction Service",
    version="2.0.0",
    description="公文解析服务：文件/文本内容检查（透传上游二合一接口）+ 公文字段提取（LLM）。",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(official_document_extractions_router.router, prefix="/api")

# 2026-11-29: 改为 async——不占用线程池，业务线程全忙时健康检查仍能及时响应（看门狗依赖它判断存活）
@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "service": "official-document-extractor",
        "timestamp": datetime.now().isoformat(),
    }


@app.middleware("http")
async def log_request_timing(request: Request, call_next):
    """请求耗时日志：时间 方法 路径 -> 状态码 耗毫秒 rid 请求体大小。仅观测，不影响业务逻辑。

    rid 与同一请求的 [字段提取]/[收文章]/[内容检查]/[提取结果] 日志一致；
    健康检查成功不记录（看门狗每 5 分钟探测一次，避免刷屏）。
    """
    rid = new_request_id()
    request_id_var.set(rid)
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000
        if not (request.url.path == "/api/health" and status == 200):
            size = request.headers.get("content-length")
            size_text = f" size={int(size) / 1024:.0f}KB" if size and size.isdigit() else ""
            print(
                f"[访问] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} "
                f"{request.method} {request.url.path} -> {status} {elapsed_ms:.0f}ms rid={rid}{size_text}",
                flush=True,
            )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": "请求参数校验失败",
            "errors": exc.errors(),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # 记录未处理异常堆栈（此前 500 静默无日志，排障困难）
    print(
        f"[500] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} rid={request_id_var.get() or '-'} "
        f"{request.method} {request.url.path} -> {type(exc).__name__}: {exc}",
        flush=True,
    )
    _tb.print_exc()
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误"},
    )
