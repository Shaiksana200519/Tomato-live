import asyncio
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import order_channel, redis_client
from app.core.security import decode_token
from app.models.entities import Order, RiderProfile
from app.services.dispatch import estimate_eta_minutes

router = APIRouter(prefix="/api/orders", tags=["tracking"])


async def get_sse_user(
    request: Request,
    token: str | None = Query(default=None),
) -> dict[str, Any]:
    raw_token = token
    if not raw_token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            raw_token = auth.split(" ", 1)[1].strip()
    if not raw_token:
        raise AppError("UNAUTHORIZED", "Missing authentication token", 401)
    try:
        return decode_token(raw_token)
    except Exception:
        raise AppError("UNAUTHORIZED", "Invalid or expired token", 401)


@router.get("/{order_id}/track")
async def track_order(
    order_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_sse_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(Order).where(Order.id == order_id))
    order = res.scalar_one_or_none()
    if not order:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    role = user.get("role")
    if role == "customer" and str(order.customer_id) != user.get("sub"):
        raise AppError("FORBIDDEN", "You can only track your own orders", 403)
    if role == "restaurant" and str(order.restaurant_id) != user.get("sub"):
        raise AppError("FORBIDDEN", "You can only track your restaurant's orders", 403)

    rider_lat, rider_lng, eta_minutes = None, None, None
    if order.assigned_rider_id:
        r_res = await db.execute(
            select(RiderProfile).where(RiderProfile.id == order.assigned_rider_id)
        )
        rider = r_res.scalar_one_or_none()
        if rider and rider.last_lat is not None and rider.last_lng is not None:
            rider_lat, rider_lng = rider.last_lat, rider.last_lng
            eta_minutes = estimate_eta_minutes(
                rider_lat, rider_lng, order.dropoff_lat, order.dropoff_lng
            )

    if eta_minutes is None:
        eta_minutes = estimate_eta_minutes(
            order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng
        )

    dropoff_lat, dropoff_lng = order.dropoff_lat, order.dropoff_lng
    initial_payload = {
        "event": "snapshot",
        "order_id": str(order.id),
        "status": order.status,
        "assigned_rider_id": str(order.assigned_rider_id) if order.assigned_rider_id else None,
        "rider_lat": rider_lat,
        "rider_lng": rider_lng,
        "eta_minutes": eta_minutes,
    }

    async def event_stream():
        yield f"data: {json.dumps(initial_payload)}\n\n"
        pubsub = redis_client.pubsub()
        try:
            await pubsub.subscribe(order_channel(str(order_id)))
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("data"):
                    data = json.loads(msg["data"])
                    if data.get("event") == "location" and data.get("lat") is not None:
                        data["eta_minutes"] = estimate_eta_minutes(
                            data["lat"], data["lng"], dropoff_lat, dropoff_lng
                        )
                    yield f"data: {json.dumps(data)}\n\n"
                await asyncio.sleep(0.5)
        except Exception:
            return
        finally:
            try:
                await pubsub.unsubscribe(order_channel(str(order_id)))
                await pubsub.close()
            except Exception:
                pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
