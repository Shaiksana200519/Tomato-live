import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.models.entities import (
    DispatchOffer,
    Order,
    RestaurantProfile,
    RiderProfile,
    User,
)

router = APIRouter(tags=["evaluation"])


class SeedActorsRequest(BaseModel):
    customers: int = 1
    restaurants: int = 1
    riders: int = 20
    near: dict | None = None


class RaceTestRequest(BaseModel):
    order_id: str | None = None
    offer_id: str | None = None
    offer_ids: list[str] | None = None
    rider_ids: list[str] | None = None
    rider_tokens: list[str]
    base_url: str | None = None


@router.post("/api/eval/actors")
async def seed_actors(
    payload: SeedActorsRequest,
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    tag = uuid.uuid4().hex[:8]
    pw_hash = hash_password("eval-pass-123")

    lat = (payload.near or {}).get("lat", 16.5062)
    lng = (payload.near or {}).get("lng", 80.6480)

    # 1. Seed Customer
    customer = User(
        id=uuid.uuid4(),
        email=f"eval_cust_{tag}@tomato.local",
        password_hash=pw_hash,
        role="customer",
        name=f"Eval Customer {tag}",
    )
    db.add(customer)

    # 2. Seed Restaurant User + Profile
    rest_user = User(
        id=uuid.uuid4(),
        email=f"eval_rest_{tag}@tomato.local",
        password_hash=pw_hash,
        role="restaurant",
        name=f"Eval Restaurant {tag}",
    )
    db.add(rest_user)
    await db.flush()

    restaurant = RestaurantProfile(id=rest_user.id, lat=lat, lng=lng)
    db.add(restaurant)
    await db.flush()

    customer_token = create_access_token(sub=str(customer.id), role="customer")
    rest_token = create_access_token(sub=str(rest_user.id), role="restaurant")

    # 3. Only seed a shared READY order + pending offers when riders > 1 (dashboard race test)
    order = None
    if payload.riders > 1:
        order = Order(
            id=uuid.uuid4(),
            customer_id=customer.id,
            restaurant_id=restaurant.id,
            assigned_rider_id=None,
            status="READY",
            payment_status="PAID",
            total=499.00,
            pickup_lat=lat,
            pickup_lng=lng,
            dropoff_lat=lat + 0.01,
            dropoff_lng=lng + 0.01,
            items=[{"name": "Margherita Pizza", "qty": 1, "price": 499.0}],
            ready_at=now,
        )
        db.add(order)
        await db.flush()

    # 4. Seed N Riders
    rider_ids: list[str] = []
    offer_ids: list[str] = []
    rider_tokens: list[str] = []
    riders_list: list[dict] = []
    expires_at = now + timedelta(minutes=10)

    for i in range(payload.riders):
        rider_user = User(
            id=uuid.uuid4(),
            email=f"eval_rider_{tag}_{i+1}@tomato.local",
            password_hash=pw_hash,
            role="rider",
            name=f"Eval Rider {i+1}",
        )
        db.add(rider_user)
        await db.flush()

        rider_profile = RiderProfile(
            id=rider_user.id,
            capacity=2,
            active_orders=0,
            reserved_orders=1 if order is not None else 0,
            completed_deliveries=0,
            last_lat=lat + (i * 0.0005),
            last_lng=lng + (i * 0.0005),
            last_seen_at=now,
        )
        db.add(rider_profile)
        await db.flush()

        if order is not None:
            offer = DispatchOffer(
                id=uuid.uuid4(),
                order_id=order.id,
                rider_id=rider_user.id,
                attempt_number=1,
                distance_km=round(0.2 + i * 0.05, 2),
                status="PENDING",
                expires_at=expires_at,
            )
            db.add(offer)
            await db.flush()
            offer_ids.append(str(offer.id))

        token = create_access_token(sub=str(rider_user.id), role="rider")
        rider_ids.append(str(rider_user.id))
        rider_tokens.append(token)
        riders_list.append({
            "id": str(rider_user.id),
            "email": rider_user.email,
            "name": rider_user.name,
            "token": token,
        })

    await db.commit()

    return {
        "status": "seeded",
        "customers": [
            {
                "id": str(customer.id),
                "email": customer.email,
                "name": customer.name,
                "token": customer_token,
            }
        ],
        "restaurants": [
            {
                "id": str(rest_user.id),
                "email": rest_user.email,
                "name": rest_user.name,
                "token": rest_token,
            }
        ],
        "riders": riders_list,
        "near": {"lat": lat, "lng": lng},
        "order_id": str(order.id) if order else None,
        "offer_id": offer_ids[0] if offer_ids else None,
        "offer_ids": offer_ids,
        "rider_ids": rider_ids,
        "rider_tokens": rider_tokens,
    }


@router.post("/api/eval/race-test")
async def run_race_test(payload: RaceTestRequest, request: Request):
    if not payload.rider_tokens:
        return {"error": "Provide at least 2 rider_tokens"}

    offer_ids = payload.offer_ids or [payload.offer_id] * len(payload.rider_tokens)
    rider_ids = payload.rider_ids or []

    if len(rider_ids) != len(payload.rider_tokens):
        return {"error": "Provide matching rider_ids and rider_tokens from /api/eval/actors"}

    target_base = (payload.base_url or str(request.base_url)).rstrip("/")

    async def attempt(client: httpx.AsyncClient, rider_id: str, offer_id: str, token: str):
        try:
            r = await client.post(
                f"{target_base}/api/riders/{rider_id}/offers/{offer_id}/accept",
                headers={"Authorization": f"Bearer {token}"},
                timeout=45.0,
            )
            return r.status_code
        except Exception as e:
            return f"{type(e).__name__}: {e}"

    limits = httpx.Limits(max_connections=30, max_keepalive_connections=30)
    async with httpx.AsyncClient(limits=limits) as client:
        statuses = await asyncio.gather(
            *(
                attempt(client, rid, oid, tok)
                for rid, oid, tok in zip(rider_ids, offer_ids, payload.rider_tokens)
            ),
            return_exceptions=True,
        )

    ok = sum(1 for s in statuses if s == 200)
    conflict = sum(1 for s in statuses if s == 409)
    other = len(statuses) - ok - conflict

    return {
        "order_id": payload.order_id,
        "offer_id": offer_ids[0] if offer_ids else None,
        "concurrent_attempts": len(statuses),
        "winning_rider_200": ok,
        "rejected_conflicts_409": conflict,
        "other_responses": other,
        "double_assignments": max(0, ok - 1),
        "raw_statuses": [s if isinstance(s, int) else str(s) for s in statuses],
    }