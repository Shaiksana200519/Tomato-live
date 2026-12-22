import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import auth, evaluation, orders, payments, riders, support, tracking
from app.core.database import Base, engine
from app.core.errors import register_error_handlers
from app.workers.dispatch_worker import run_dispatch_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    worker_task = asyncio.create_task(run_dispatch_loop(poll_interval_seconds=2.0))
    yield
    worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass
    await engine.dispose()


app = FastAPI(title="Tomato Live", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

register_error_handlers(app)

app.include_router(auth.router)
app.include_router(evaluation.router)
app.include_router(orders.router)
app.include_router(payments.router)
app.include_router(riders.router)
app.include_router(tracking.router)
app.include_router(support.router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "tomato-live"}