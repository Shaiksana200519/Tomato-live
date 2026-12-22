import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis import RIDER_GEO_KEY, redis_client, rider_alive_key
from app.models.entities import DispatchOffer, Order, OrderEvent, RiderProfile


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lng / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(a))


def estimate_eta_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    distance_km = haversine_km(lat1, lng1, lat2, lng2)
    speed = max(settings.AVG_SPEED_KMH, 5.0)
    return round((distance_km / speed) * 60.0, 1)


async def dispatch_order_once(db: AsyncSession, order_id: uuid.UUID) -> DispatchOffer | None:
    """Find the nearest eligible online rider and create a 30s offer with reserved capacity."""
    order_res = await db.execute(
        select(Order).where(Order.id == order_id).with_for_update()
    )
    order = order_res.scalar_one_or_none()
    if not order or order.status != "READY" or order.assigned_rider_id is not None:
        return None

    # Exclude riders already offered this order
    prev_res = await db.execute(
        select(DispatchOffer.rider_id).where(DispatchOffer.order_id == order_id)
    )
    already_offered = {row[0] for row in prev_res.all()}

    # Query nearest riders from Redis GEO (sorted ASC by distance)
    candidates: list[tuple[uuid.UUID, float]] = []
    try:
        geo_results = await redis_client.geosearch(
            RIDER_GEO_KEY,
            longitude=order.pickup_lng,
            latitude=order.pickup_lat,
            radius=settings.DISPATCH_RADIUS_KM,
            unit="km",
            withdist=True,
            sort="ASC",
            count=25,
        )
        for member, dist_km in geo_results:
            is_alive = await redis_client.exists(rider_alive_key(member))
            if is_alive:
                rid = uuid.UUID(member)
                if rid not in already_offered:
                    candidates.append((rid, float(dist_km)))
    except Exception:
        pass

    # Fallback: query Postgres if Redis isn't connected yet
    if not candidates:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.RIDER_OFFLINE_SECONDS)
        r_res = await db.execute(
            select(RiderProfile).where(
                RiderProfile.last_seen_at.is_not(None),
                RiderProfile.last_seen_at >= cutoff,
            )
        )
        for r in r_res.scalars().all():
            if r.id not in already_offered and r.last_lat is not None and r.last_lng is not None:
                dist = haversine_km(order.pickup_lat, order.pickup_lng, r.last_lat, r.last_lng)
                if dist <= settings.DISPATCH_RADIUS_KM:
                    candidates.append((r.id, dist))
        candidates.sort(key=lambda x: x[1])

    attempt_number = len(already_offered) + 1
    now = datetime.now(timezone.utc)

    for rider_id, dist_km in candidates:
        rider_res = await db.execute(
            select(RiderProfile).where(RiderProfile.id == rider_id).with_for_update()
        )
        rider = rider_res.scalar_one_or_none()
        if not rider:
            continue
        if rider.active_orders + rider.reserved_orders >= rider.capacity:
            continue

        rider.reserved_orders += 1
        offer = DispatchOffer(
            id=uuid.uuid4(),
            order_id=order.id,
            rider_id=rider.id,
            attempt_number=attempt_number,
            distance_km=round(dist_km, 2),
            status="PENDING",
            expires_at=now + timedelta(seconds=settings.OFFER_TTL_SECONDS),
        )
        db.add(offer)
        db.add(OrderEvent(
            order_id=order.id,
            event_type="OFFER_CREATED",
            actor_id="dispatch-worker",
            payload={
                "offer_id": str(offer.id),
                "rider_id": str(rider.id),
                "distance_km": round(dist_km, 2),
                "attempt_number": attempt_number,
            },
        ))
        await db.commit()
        await db.refresh(offer)
        return offer

    return None