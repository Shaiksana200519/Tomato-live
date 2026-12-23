import uuid
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import get_current_user
from app.models.entities import Order

router = APIRouter(tags=["support"])


class OrderSupportPayload(BaseModel):
    question: str


class SupportAskPayload(BaseModel):
    order_id: str
    question: str


async def _grounded_answer(order_id: uuid.UUID, question: str, db: AsyncSession) -> dict[str, Any]:
    res = await db.execute(select(Order).where(Order.id == order_id))
    order = res.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    rider_info = f"Assigned rider: {order.assigned_rider_id}." if order.assigned_rider_id else "No rider assigned yet."
    answer = f"Order {order.id} is currently {order.status}. Payment status: {order.payment_status}. {rider_info}"

    return {
        "order_id": str(order.id),
        "question": question,
        "status": order.status,
        "payment_status": order.payment_status,
        "assigned_rider_id": str(order.assigned_rider_id) if order.assigned_rider_id else None,
        "answer": answer,
    }


@router.post("/api/orders/{order_id}/support")
async def order_support(
    order_id: uuid.UUID,
    payload: OrderSupportPayload,
    db: AsyncSession = Depends(get_db),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    return await _grounded_answer(order_id, payload.question, db)


@router.post("/api/support/ask")
async def support_ask(
    payload: SupportAskPayload,
    db: AsyncSession = Depends(get_db),
    current_user: dict[str, Any] = Depends(get_current_user),
):
    try:
        oid = uuid.UUID(payload.order_id)
    except ValueError:
        raise AppError("INVALID_ORDER_ID", "order_id must be a valid UUID", 400)
    return await _grounded_answer(oid, payload.question, db)