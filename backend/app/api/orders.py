import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import order_channel, redis_client
from app.core.security import get_current_user
from app.models.entities import IdempotencyKey, Order, OrderEvent, RestaurantProfile, RiderProfile
from app.services.state_machine import validate_transition

router = APIRouter(prefix="/api/orders", tags=["orders"])


class OrderItem(BaseModel):
    name: str
    quantity: int = Field(default=1, ge=1)
    price: float = Field(ge=0)


class CreateOrderRequest(BaseModel):
    restaurant_id: uuid.UUID
    items: list[OrderItem] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0)
    dropoff_lat: float = 16.5100
    dropoff_lng: float = 80.6500


class StatusUpdateRequest(BaseModel):
    status: str


def _serialize_order(order: Order) -> dict[str, Any]:
    return {
        "id": str(order.id),
        "customer_id": str(order.customer_id),
        "restaurant_id": str(order.restaurant_id),
        "assigned_rider_id": str(order.assigned_rider_id) if order.assigned_rider_id else None,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
        "items": order.items,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "assigned_at": order.assigned_at.isoformat() if order.assigned_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
    }


@router.post("", status_code=201)
async def create_order(
    body: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.get("role") not in {"customer", "admin"}:
        raise AppError("FORBIDDEN", "Only customers can place orders", 403)
    if not idempotency_key:
        raise AppError("MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required", 400)

    # Check if this Idempotency-Key was already processed
    existing_key = await db.execute(
        select(IdempotencyKey).where(IdempotencyKey.key == idempotency_key)
    )
    cached = existing_key.scalar_one_or_none()
    if cached:
        return cached.response_body

    # Look up restaurant coordinates for pickup
    rest_result = await db.execute(
        select(RestaurantProfile).where(RestaurantProfile.id == body.restaurant_id)
    )
    restaurant = rest_result.scalar_one_or_none()
    if not restaurant:
        raise AppError("RESTAURANT_NOT_FOUND", "Restaurant not found", 404)

    computed_total = body.total
    if computed_total is None:
        computed_total = sum(item.price * item.quantity for item in body.items)
    if computed_total <= 0:
        raise AppError("INVALID_TOTAL", "Order total must be greater than 0", 400)

    order = Order(
        id=uuid.uuid4(),
        customer_id=uuid.UUID(user["sub"]),
        restaurant_id=body.restaurant_id,
        status="PLACED",
        payment_status="PENDING",
        total=round(computed_total, 2),
        pickup_lat=restaurant.lat,
        pickup_lng=restaurant.lng,
        dropoff_lat=body.dropoff_lat,
        dropoff_lng=body.dropoff_lng,
        items=[item.model_dump() for item in body.items],
    )
    db.add(order)
    await db.flush()

    db.add(OrderEvent(
        order_id=order.id,
        event_type="ORDER_PLACED",
        actor_id=user["sub"],
        payload={"total": float(order.total)},
    ))

    response_body = {
        "id": str(order.id),
        "status": order.status,
        "total": float(order.total),
        "payment_status": order.payment_status,
    }

    db.add(IdempotencyKey(key=idempotency_key, order_id=order.id, response_body=response_body))

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_key = await db.execute(
            select(IdempotencyKey).where(IdempotencyKey.key == idempotency_key)
        )
        cached = existing_key.scalar_one_or_none()
        if cached:
            return cached.response_body
        raise AppError("CONFLICT", "Concurrent duplicate order creation", 409)

    return response_body


@router.get("/{order_id}")
async def get_order(
    order_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    role = user.get("role")
    uid = user.get("sub")
    if role == "customer" and str(order.customer_id) != uid:
        raise AppError("FORBIDDEN", "You can only view your own orders", 403)
    if role == "restaurant" and str(order.restaurant_id) != uid:
        raise AppError("FORBIDDEN", "You can only view your restaurant's orders", 403)
    if role == "rider" and str(order.assigned_rider_id) != uid:
        raise AppError("FORBIDDEN", "You can only view orders assigned to you", 403)

    return _serialize_order(order)


@router.post("/{order_id}/status")
async def update_order_status(
    order_id: uuid.UUID,
    body: StatusUpdateRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Lock the order row so concurrent status updates can't race
    result = await db.execute(
        select(Order).where(Order.id == order_id).with_for_update()
    )
    order = result.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    role = user.get("role")
    uid = user.get("sub")
    if role == "customer" and str(order.customer_id) != uid:
        raise AppError("FORBIDDEN", "You can only update your own orders", 403)
    if role == "restaurant" and str(order.restaurant_id) != uid:
        raise AppError("FORBIDDEN", "You can only update your restaurant's orders", 403)
    if role == "rider" and str(order.assigned_rider_id) != uid:
        raise AppError("FORBIDDEN", "You can only update orders assigned to you", 403)

    target = body.status.upper()
    validate_transition(order.status, target, role, order.payment_status)

    now = datetime.now(timezone.utc)
    order.status = target

    if target == "READY":
        order.ready_at = now
    elif target == "DELIVERED":
        order.delivered_at = now
        if order.assigned_rider_id:
            rider_res = await db.execute(
                select(RiderProfile).where(RiderProfile.id == order.assigned_rider_id).with_for_update()
            )
            rider = rider_res.scalar_one_or_none()
            if rider and rider.active_orders > 0:
                rider.active_orders -= 1
                rider.completed_deliveries += 1

    db.add(OrderEvent(
        order_id=order.id,
        event_type=f"STATUS_{target}",
        actor_id=uid,
        payload={"status": target},
    ))

    await db.commit()
    await db.refresh(order)

    # Publish realtime event to Redis Pub/Sub (best-effort until Redis URL is configured)
    try:
        await redis_client.publish(
            order_channel(str(order.id)),
            json.dumps({"event": "status", "order_id": str(order.id), "status": target}),
        )
    except Exception:
        pass

    return _serialize_order(order)