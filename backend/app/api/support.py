import uuid
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import get_current_user
from app.models.entities import Order, OrderEvent, RiderProfile
from app.services.dispatch import estimate_eta_minutes

router = APIRouter(prefix="/api/orders", tags=["support"])


class SupportQueryRequest(BaseModel):
    question: str


@router.post("/{order_id}/support")
async def ask_order_support(
    order_id: uuid.UUID,
    body: SupportQueryRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(Order).where(Order.id == order_id))
    order = res.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    role = user.get("role")
    if role == "customer" and str(order.customer_id) != user.get("sub"):
        raise AppError("FORBIDDEN", "You can only ask about your own orders", 403)

    events_res = await db.execute(
        select(OrderEvent)
        .where(OrderEvent.order_id == order_id)
        .order_by(OrderEvent.created_at.desc())
        .limit(5)
    )
    recent_events = [e.event_type for e in events_res.scalars().all()]

    eta_minutes = None
    if order.assigned_rider_id:
        r_res = await db.execute(
            select(RiderProfile).where(RiderProfile.id == order.assigned_rider_id)
        )
        rider = r_res.scalar_one_or_none()
        if rider and rider.last_lat is not None and rider.last_lng is not None:
            eta_minutes = estimate_eta_minutes(
                rider.last_lat, rider.last_lng, order.dropoff_lat, order.dropoff_lng
            )

    facts = {
        "order_id": str(order.id),
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "rider_assigned": order.assigned_rider_id is not None,
        "eta_minutes": eta_minutes,
        "recent_events": recent_events,
    }

    q = body.question.lower()
    if "where" in q or "eta" in q or "long" in q or "late" in q:
        if order.status == "DELIVERED":
            answer = f"Order {order.id} has already been DELIVERED."
        elif eta_minutes is not None:
            answer = (
                f"Order {order.id} is currently {order.status} with an assigned rider. "
                f"Estimated arrival time is {eta_minutes} minutes."
            )
        else:
            answer = f"Order {order.id} is currently {order.status}. No rider ETA is available yet."
    elif "pay" in q or "refund" in q or "charge" in q:
        answer = (
            f"Order {order.id} has total ₹{float(order.total):.2f} "
            f"and payment status is {order.payment_status}."
        )
    elif "cancel" in q:
        if order.status in {"PLACED", "ACCEPTED", "READY"}:
            answer = f"Order {order.id} is {order.status} and can still be cancelled."
        else:
            answer = f"Order {order.id} is {order.status} and can no longer be cancelled."
    else:
        answer = (
            f"Order {order.id} is currently {order.status} (payment: {order.payment_status}). "
            f"Recent events: {', '.join(recent_events) or 'none'}."
        )

    return {"order_id": str(order.id), "answer": answer, "grounded_facts": facts}