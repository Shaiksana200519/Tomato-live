from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.entities import DispatchOffer, Order, RiderProfile

router = APIRouter(tags=["analytics"])


def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    if not start or not end:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    diff = (end - start).total_seconds()
    return diff if diff >= 0 else None


@router.get("/api/analytics/metrics")
async def get_analytics_metrics(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Compute live operational metrics directly from PostgreSQL and in-memory request timings."""
    orders = (await db.execute(select(Order))).scalars().all()
    offers = (await db.execute(select(DispatchOffer))).scalars().all()
    riders = (await db.execute(select(RiderProfile))).scalars().all()

    dispatch_latencies = [
        s for o in orders if (s := _seconds_between(o.ready_at, o.assigned_at)) is not None
    ]
    delivery_durations = [
        s for o in orders if (s := _seconds_between(o.assigned_at, o.delivered_at)) is not None
    ]

    total_offers = len(offers)
    failed_offers = sum(1 for f in offers if f.status in ("EXPIRED", "REJECTED"))
    accepted_offers = sum(1 for f in offers if f.status == "ACCEPTED")

    total_capacity = sum(r.capacity for r in riders)
    used_capacity = sum(r.active_orders + r.reserved_orders for r in riders)
    utilization_pct = round((used_capacity / total_capacity) * 100.0, 2) if total_capacity > 0 else 0.0

    # Real API response times collected by middleware in main.py
    samples: list[float] = list(getattr(request.app.state, "latency_samples_ms", []))
    avg_api_ms = round(sum(samples) / len(samples), 2) if samples else None
    p95_api_ms = None
    if samples:
        s_sorted = sorted(samples)
        idx = min(len(s_sorted) - 1, int(0.95 * len(s_sorted)))
        p95_api_ms = round(s_sorted[idx], 2)

    return {
        "source": "postgresql_live",
        "orders": {
            "total": len(orders),
            "delivered": sum(1 for o in orders if o.status == "DELIVERED"),
            "ready_unassigned": sum(1 for o in orders if o.status == "READY" and o.assigned_rider_id is None),
        },
        "dispatch_latency_seconds": {
            "samples": len(dispatch_latencies),
            "avg": round(sum(dispatch_latencies) / len(dispatch_latencies), 2) if dispatch_latencies else None,
        },
        "delivery_duration_seconds": {
            "samples": len(delivery_durations),
            "avg": round(sum(delivery_durations) / len(delivery_durations), 2) if delivery_durations else None,
        },
        "offers": {
            "total": total_offers,
            "accepted": accepted_offers,
            "failed_or_expired": failed_offers,
            "failed_offer_rate_pct": round((failed_offers / total_offers) * 100.0, 2) if total_offers > 0 else 0.0,
        },
        "riders": {
            "total": len(riders),
            "total_capacity": total_capacity,
            "used_capacity": used_capacity,
            "utilization_pct": utilization_pct,
        },
        "api_response_time_ms": {
            "samples": len(samples),
            "avg": avg_api_ms,
            "p95": p95_api_ms,
        },
    }