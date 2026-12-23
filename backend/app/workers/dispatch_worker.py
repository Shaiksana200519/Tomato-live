import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core.database import AsyncSessionLocal
from app.models.entities import DispatchOffer, Order, OrderEvent, RiderProfile
from app.services.dispatch import dispatch_order_once

logger = logging.getLogger("dispatch_worker")


async def expire_stale_offers() -> int:
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(DispatchOffer).where(
                DispatchOffer.status == "PENDING",
                DispatchOffer.expires_at <= now,
            ).with_for_update()
        )
        expired = res.scalars().all()
        for offer in expired:
            offer.status = "EXPIRED"
            db.add(OrderEvent(
                order_id=offer.order_id,
                event_type="OFFER_EXPIRED",
                actor_id="dispatch-worker",
                payload={
                    "offer_id": str(offer.id),
                    "rider_id": str(offer.rider_id),
                    "attempt_number": offer.attempt_number,
                    "reason": "TTL expired without acceptance; eligible for reassignment",
                },
            ))
            await db.execute(
                update(RiderProfile)
                .where(
                    RiderProfile.id == offer.rider_id,
                    RiderProfile.reserved_orders > 0,
                )
                .values(reserved_orders=RiderProfile.reserved_orders - 1)
            )
        if expired:
            await db.commit()
        return len(expired)


async def dispatch_unassigned_orders() -> int:
    dispatched = 0
    async with AsyncSessionLocal() as db:
        # Find READY orders with no assigned rider
        orders_res = await db.execute(
            select(Order.id).where(
                Order.status == "READY",
                Order.assigned_rider_id.is_(None),
            )
        )
        order_ids = [row[0] for row in orders_res.all()]

    for oid in order_ids:
        async with AsyncSessionLocal() as db:
            # Skip if there's already at least one active PENDING offer
            pending_res = await db.execute(
                select(DispatchOffer.id).where(
                    DispatchOffer.order_id == oid,
                    DispatchOffer.status == "PENDING",
                )
            )
            if pending_res.scalars().first():
                continue

            offer = await dispatch_order_once(db, oid)
            if offer:
                dispatched += 1
                logger.info("Dispatched order %s to rider %s (offer %s)", oid, offer.rider_id, offer.id)

    return dispatched


async def run_dispatch_loop(poll_interval_seconds: float = 2.0) -> None:
    logger.info("Dispatch worker started (poll interval: %.1fs)", poll_interval_seconds)
    while True:
        try:
            await expire_stale_offers()
            await dispatch_unassigned_orders()
        except asyncio.CancelledError:
            logger.info("Dispatch worker stopped")
            break
        except Exception as exc:
            logger.warning("Dispatch worker tick error: %s", exc)
        await asyncio.sleep(poll_interval_seconds)