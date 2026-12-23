import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core.redis import RIDER_GEO_KEY, order_channel, redis_client, rider_alive_key
from app.core.security import get_current_user
from app.models.entities import DispatchOffer, Order, OrderEvent, RiderProfile

router = APIRouter(prefix="/api/riders", tags=["riders"])


class LocationPingRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


@router.post("/{rider_id}/location")
async def update_rider_location(
    rider_id: uuid.UUID,
    body: LocationPingRequest,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    role = user.get("role")
    if role not in {"rider", "admin"}:
        raise AppError("FORBIDDEN", "Only riders can update location", 403)
    if role == "rider" and user.get("sub") != str(rider_id):
        raise AppError("FORBIDDEN", "You can only update your own location", 403)

    now = datetime.now(timezone.utc)

    # 1. Update high-frequency Redis GEO + 60s TTL heartbeat
    try:
        await redis_client.geoadd(RIDER_GEO_KEY, (body.lng, body.lat, str(rider_id)))
        await redis_client.set(rider_alive_key(str(rider_id)), "1", ex=settings.RIDER_OFFLINE_SECONDS)
    except Exception:
        pass

    # 2. Update rider's latest snapshot in Postgres
    res = await db.execute(select(RiderProfile).where(RiderProfile.id == rider_id))
    rider = res.scalar_one_or_none()
    if not rider:
        raise AppError("RIDER_NOT_FOUND", "Rider not found", 404)

    rider.last_lat = body.lat
    rider.last_lng = body.lng
    rider.last_seen_at = now
    await db.commit()

    # 3. Publish live location to any active orders assigned to this rider
    active_orders_res = await db.execute(
        select(Order.id).where(
            Order.assigned_rider_id == rider_id,
            Order.status.in_(["READY", "PICKED_UP"]),
        )
    )
    active_order_ids = [str(row[0]) for row in active_orders_res.all()]
    payload = json.dumps({
        "event": "location",
        "rider_id": str(rider_id),
        "lat": body.lat,
        "lng": body.lng,
        "timestamp": now.isoformat(),
    })
    for oid in active_order_ids:
        try:
            await redis_client.publish(order_channel(oid), payload)
        except Exception:
            pass

    return {"rider_id": str(rider_id), "lat": body.lat, "lng": body.lng, "online": True}


@router.get("/{rider_id}/offers")
async def get_rider_offers(
    rider_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    role = user.get("role")
    if role not in {"rider", "admin"}:
        raise AppError("FORBIDDEN", "Only riders can view offers", 403)
    if role == "rider" and user.get("sub") != str(rider_id):
        raise AppError("FORBIDDEN", "You can only view your own offers", 403)

    now = datetime.now(timezone.utc)
    res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == "PENDING",
            DispatchOffer.expires_at > now,
        )
    )
    offers = res.scalars().all()
    return {
        "offers": [
            {"offer_id": str(o.id), "order_id": str(o.order_id)}
            for o in offers
        ]
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    role = user.get("role")
    if role not in {"rider", "admin"}:
        raise AppError("FORBIDDEN", "Only riders can accept offers", 403)
    if role == "rider" and user.get("sub") != str(rider_id):
        raise AppError("FORBIDDEN", "You can only accept your own offers", 403)

    now = datetime.now(timezone.utc)

    try:
        # 1. Read offer_id -> order_id WITHOUT a row lock first
        meta_res = await db.execute(
            select(DispatchOffer.id, DispatchOffer.order_id)
            .where(DispatchOffer.id == offer_id, DispatchOffer.rider_id == rider_id)
        )
        offer_meta = meta_res.first()
        if not offer_meta:
            raise AppError("OFFER_NOT_FOUND", "Offer not found", 404)

        # 2. ALWAYS lock the parent ORDER row FIRST to prevent deadlocks
        order_res = await db.execute(
            select(Order).where(Order.id == offer_meta.order_id).with_for_update()
        )
        order = order_res.scalar_one_or_none()
        if not order:
            raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

        if order.assigned_rider_id is not None:
            await db.execute(
                update(DispatchOffer)
                .where(DispatchOffer.id == offer_id, DispatchOffer.status == "PENDING")
                .values(status="EXPIRED")
            )
            await db.commit()
            raise AppError("ORDER_ALREADY_ASSIGNED", "Order is already assigned to another rider", 409)

        # 3. Now safely lock the offer row (order lock is exclusively ours)
        offer_res = await db.execute(
            select(DispatchOffer)
            .where(DispatchOffer.id == offer_id, DispatchOffer.rider_id == rider_id)
            .with_for_update()
        )
        offer = offer_res.scalar_one_or_none()
        if not offer:
            raise AppError("OFFER_NOT_FOUND", "Offer not found", 404)

        if offer.status != "PENDING":
            raise AppError("OFFER_NOT_PENDING", f"Offer is already '{offer.status}'", 409)

        if offer.expires_at <= now:
            offer.status = "EXPIRED"
            await db.execute(
                update(RiderProfile)
                .where(RiderProfile.id == rider_id, RiderProfile.reserved_orders > 0)
                .values(reserved_orders=RiderProfile.reserved_orders - 1)
            )
            await db.commit()
            raise AppError("OFFER_EXPIRED", "Offer has expired", 410)

        # 4. Lock rider row and atomically convert reservation -> active order
        rider_res = await db.execute(
            select(RiderProfile).where(RiderProfile.id == rider_id).with_for_update()
        )
        rider = rider_res.scalar_one_or_none()
        if not rider:
            raise AppError("RIDER_NOT_FOUND", "Rider not found", 404)

        if rider.reserved_orders > 0:
            rider.reserved_orders -= 1
        if rider.active_orders >= rider.capacity:
            raise AppError("CAPACITY_EXCEEDED", "Rider has reached maximum carrying capacity", 409)

        rider.active_orders += 1
        order.assigned_rider_id = rider_id
        order.assigned_at = now
        offer.status = "ACCEPTED"

        # 5. Expire any other pending offers for this order
        await db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.id != offer.id,
                DispatchOffer.status == "PENDING",
            )
            .values(status="EXPIRED")
        )

        db.add(OrderEvent(
            order_id=order.id,
            event_type="RIDER_ASSIGNED",
            actor_id=str(rider_id),
            payload={"offer_id": str(offer.id), "rider_id": str(rider_id)},
        ))

        await db.commit()

        return {
            "offer_id": str(offer.id),
            "order_id": str(order.id),
            "rider_id": str(rider_id),
            "status": "ACCEPTED",
        }
    except OperationalError:
        await db.rollback()
        raise AppError("ORDER_ALREADY_ASSIGNED", "Concurrent lock conflict on order", 409)