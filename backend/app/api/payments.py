import hashlib
import hmac
import json
import time
import uuid

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.models.entities import Order, OrderEvent, ProcessedWebhook

router = APIRouter(prefix="/api/payments", tags=["payments"])

MAX_TIMESTAMP_DRIFT_SECONDS = 300  # 5 minutes


def _parse_signature_header(sig_header: str) -> tuple[str, str]:
    parts: dict[str, str] = {}
    for item in sig_header.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k.strip()] = v.strip()
    t = parts.get("t")
    v1 = parts.get("v1")
    if not t or not v1:
        raise AppError("INVALID_SIGNATURE", "Malformed X-Signature header", 401)
    return t, v1


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
):
    if not x_signature:
        raise AppError("MISSING_SIGNATURE", "Missing X-Signature header", 401)

    raw_body = await request.body()
    t_str, provided_sig = _parse_signature_header(x_signature)

    try:
        ts = int(t_str)
    except ValueError:
        raise AppError("INVALID_SIGNATURE", "Invalid timestamp in X-Signature", 401)

    if abs(int(time.time()) - ts) > MAX_TIMESTAMP_DRIFT_SECONDS:
        raise AppError("EXPIRED_SIGNATURE", "Webhook timestamp is too old or in the future", 401)

    signed_payload = f"{t_str}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        settings.WEBHOOK_SECRET.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, provided_sig):
        raise AppError("INVALID_SIGNATURE", "Webhook signature verification failed", 401)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError:
        raise AppError("INVALID_JSON", "Invalid JSON body", 400)

    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data") or {}
    order_id_str = data.get("order_id")

    if not event_id or not event_type or not order_id_str:
        raise AppError("INVALID_PAYLOAD", "Missing id, type, or data.order_id", 400)

    # Idempotency check for duplicate webhook event IDs
    existing = await db.execute(
        select(ProcessedWebhook).where(ProcessedWebhook.event_id == event_id)
    )
    if existing.scalar_one_or_none():
        return {"received": True, "duplicate": True, "event_id": event_id}

    try:
        order_uuid = uuid.UUID(order_id_str)
    except ValueError:
        raise AppError("INVALID_ORDER_ID", "order_id is not a valid UUID", 400)

    order_res = await db.execute(
        select(Order).where(Order.id == order_uuid).with_for_update()
    )
    order = order_res.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    db.add(ProcessedWebhook(
        event_id=event_id,
        event_type=event_type,
        order_id=order_id_str,
    ))

    if event_type == "payment.succeeded":
        order.payment_status = "SUCCEEDED"
        db.add(OrderEvent(
            order_id=order.id,
            event_type="PAYMENT_SUCCEEDED",
            actor_id="payment-webhook",
            payload={"event_id": event_id, "amount": data.get("amount")},
        ))
    elif event_type == "payment.failed":
        order.payment_status = "FAILED"
        db.add(OrderEvent(
            order_id=order.id,
            event_type="PAYMENT_FAILED",
            actor_id="payment-webhook",
            payload={"event_id": event_id},
        ))

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"received": True, "duplicate": True, "event_id": event_id}

    return {
        "received": True,
        "duplicate": False,
        "event_id": event_id,
        "order_id": order_id_str,
        "payment_status": order.payment_status,
    }