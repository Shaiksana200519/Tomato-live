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
    return 2 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def estimate_eta_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    distance_km = haversine_km(lat1, lng1, lat2, lng2)
    speed = max(settings.AVG_SPEED_KMH, 5.0)
    return round((distance_km / speed) * 60.0, 1)


def compute_rider_score(
    dist_km: float,
    active_orders: int,
    reserved_orders: int,
    capacity: int,
    last_seen_at: datetime | None,
    now: datetime,
) -> tuple[float, dict]:
    """
    Higher score = better candidate (0.0 to 100.0).
    Weights:
      - Distance: 55% (closer is better)
      - Capacity headroom / availability: 25% (more free slots is better)
      - GPS freshness: 20% (more recent ping is better)
    """
    radius = max(float(settings.DISPATCH_RADIUS_KM), 1.0)
    distance_score = max(0.0, 1.0 - (dist_km / radius))

    used = active_orders + reserved_orders
    free_slots = max(0, capacity - used)
    capacity_score = (free_slots / max(capacity, 1)) if free_slots > 0 else 0.0

    offline_limit = max(float(settings.RIDER_OFFLINE_SECONDS), 1.0)
    if last_seen_at is not None:
        if last_seen_at.tzinfo is None:
            last_seen_at = last_seen_at.replace(tzinfo=timezone.utc)
        age_sec = max(0.0, (now - last_seen_at).total_seconds())
        freshness_score = max(0.0, 1.0 - (age_sec / offline_limit))
    else:
        age_sec = offline_limit
        freshness_score = 0.0

    total = round((0.55 * distance_score + 0.25 * capacity_score + 0.20 * freshness_score) * 100.0, 2)
    breakdown = {
        "total_score": total,
        "distance_km": round(dist_km, 2),
        "distance_score": round(distance_score * 100.0, 1),
        "free_slots": free_slots,
        "capacity": capacity,
        "capacity_score": round(capacity_score * 100.0, 1),
        "gps_age_seconds": round(age_sec, 1),
        "freshness_score": round(freshness_score * 100.0, 1),
    }
    return total, breakdown


async def dispatch_order_once(db: AsyncSession, order_id: uuid.UUID) -> DispatchOffer | None:
    """Rank eligible online riders by distance, capacity, and GPS freshness; create a 30s offer."""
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

    # Query nearest riders from Redis GEO
    candidate_distances: dict[uuid.UUID, float] = {}
    used_source = "redis_geo"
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
                    candidate_distances[rid] = float(dist_km)
    except Exception:
        pass

    # Fallback: query Postgres if Redis is unavailable or empty
    now = datetime.now(timezone.utc)
    if not candidate_distances:
        used_source = "postgres_fallback"
        cutoff = now - timedelta(seconds=settings.RIDER_OFFLINE_SECONDS)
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
                    candidate_distances[r.id] = dist

    if not candidate_distances:
        return None

    # Fetch profiles for scoring
    profiles_res = await db.execute(
        select(RiderProfile).where(RiderProfile.id.in_(list(candidate_distances.keys())))
    )
    scored: list[tuple[float, uuid.UUID, float, dict]] = []
    for r in profiles_res.scalars().all():
        if r.active_orders + r.reserved_orders >= r.capacity:
            continue
        dist_km = candidate_distances[r.id]
        score, breakdown = compute_rider_score(
            dist_km=dist_km,
            active_orders=r.active_orders,
            reserved_orders=r.reserved_orders,
            capacity=r.capacity,
            last_seen_at=r.last_seen_at,
            now=now,
        )
        scored.append((score, r.id, dist_km, breakdown))

    if not scored:
        return None

    scored.sort(key=lambda x: x[0], reverse=True)
    attempt_number = len(already_offered) + 1

    # Attempt to lock and reserve the highest-ranked eligible rider
    for score, rider_id, dist_km, breakdown in scored:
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
        reason = (
            f"Ranked #1 among {len(scored)} eligible rider(s) via {used_source}: "
            f"score={score}/100 (dist={breakdown['distance_km']}km, "
            f"free={breakdown['free_slots']}/{breakdown['capacity']}, "
            f"gps_age={breakdown['gps_age_seconds']}s)."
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
                "source": used_source,
                "score": score,
                "score_breakdown": breakdown,
                "selection_reason": reason,
            },
        ))
        await db.commit()
        await db.refresh(offer)
        return offer

    return None