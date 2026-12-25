import asyncio
import os
import time
from collections import deque
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()

import redis.asyncio as aioredis
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.api import analytics, auth, evaluation, orders, payments, riders, support, tracking
from app.core.errors import register_error_handlers
from app.workers.dispatch_worker import run_dispatch_loop

_worker_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker_task
    app.state.latency_samples_ms = deque(maxlen=500)
    _worker_task = asyncio.create_task(run_dispatch_loop(poll_interval_seconds=2.0))
    try:
        yield
    finally:
        if _worker_task:
            _worker_task.cancel()
            try:
                await _worker_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Tomato Live API", version="1.0.0", lifespan=lifespan)
register_error_handlers(app)


@app.middleware("http")
async def record_api_latency(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    if hasattr(app.state, "latency_samples_ms") and request.url.path != "/api/analytics/metrics":
        app.state.latency_samples_ms.append(elapsed_ms)
    response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.2f}"
    return response


allowed_origins = [
    "https://shaiksana200519.github.io",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "null",
]
deployed_origin = os.getenv("FRONTEND_ORIGIN", "").strip().rstrip("/")
if deployed_origin and deployed_origin not in allowed_origins:
    allowed_origins.append(deployed_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


@app.get("/health")
async def health_check(response: Response):
    db_status = "error"
    redis_status = "offline"
    worker_status = "running" if (_worker_task and not _worker_task.done()) else "stopped"

    try:
        db_url = os.getenv("DATABASE_URL", "")
        if db_url.startswith("postgresql://"):
            db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        engine = create_async_engine(db_url, pool_pre_ping=True)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await engine.dispose()
        db_status = "connected"
    except Exception as e:
        db_status = f"error: {type(e).__name__}"

    try:
        redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
        r = aioredis.from_url(redis_url, socket_connect_timeout=1)
        await r.ping()
        await r.aclose()
        redis_status = "connected"
    except Exception:
        redis_status = "offline"

    all_ok = db_status == "connected" and redis_status == "connected" and worker_status == "running"
    if not all_ok:
        response.status_code = 503

    return {
        "status": "ok" if all_ok else "degraded",
        "database": db_status,
        "redis": redis_status,
        "dispatch_worker": worker_status,
    }


app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(payments.router)
app.include_router(riders.router)
app.include_router(tracking.router)
app.include_router(support.router)
app.include_router(evaluation.router)
app.include_router(analytics.router)