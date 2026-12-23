import asyncio
import hashlib
import hmac
import json
import os
import time
from collections import Counter

import httpx
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

load_dotenv(".env")

BASE_URL = "http://127.0.0.1:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


async def run_race(n: int) -> tuple[str, str]:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=90.0) as client:
        # 1. Seed 1 customer, 1 restaurant, 1 rider
        seed = await client.post(
            "/api/eval/actors",
            json={
                "customers": 1,
                "restaurants": 1,
                "riders": 1,
                "near": {"lat": 16.5062, "lng": 80.6480},
            },
        )
        seed.raise_for_status()
        actors = seed.json()
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        rider = actors["riders"][0]

        cust_hdr = {"Authorization": f"Bearer {cust['token']}"}
        rest_hdr = {"Authorization": f"Bearer {rest['token']}"}
        rider_hdr = {"Authorization": f"Bearer {rider['token']}"}

        # 2. Place order + signed payment webhook + mark READY
        order_resp = await client.post(
            "/api/orders",
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": f"Scale Test ({n})", "quantity": 1, "price": 300.0}],
                "dropoff_lat": 16.5120,
                "dropoff_lng": 80.6520,
            },
            headers={**cust_hdr, "Idempotency-Key": f"scale-{n}-{int(time.time() * 1000)}"},
        )
        assert order_resp.status_code == 201, f"Order failed: {order_resp.status_code} {order_resp.text}"
        order_id = order_resp.json()["id"]

        wh_payload = json.dumps({
            "id": f"evt_scale_{n}_{int(time.time() * 1000)}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 300.0},
        }).encode("utf-8")
        ts = str(int(time.time()))
        sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + wh_payload, hashlib.sha256).hexdigest()
        wh_resp = await client.post(
            "/api/payments/webhook",
            content=wh_payload,
            headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"},
        )
        assert wh_resp.status_code == 200, f"Webhook failed: {wh_resp.status_code} {wh_resp.text}"

        assert (await client.post(f"/api/orders/{order_id}/status", json={"status": "ACCEPTED"}, headers=rest_hdr)).status_code == 200
        assert (await client.post(f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=rest_hdr)).status_code == 200

        # 3. Rider pings near restaurant and waits for dispatch offer
        assert (await client.post(
            f"/api/riders/{rider['id']}/location",
            json={"lat": 16.5062, "lng": 80.6480},
            headers=rider_hdr,
        )).status_code == 200

        offer_id = None
        for _ in range(15):
            offers_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=rider_hdr)
            if offers_resp.status_code == 200 and offers_resp.json().get("offers"):
                offer_id = offers_resp.json()["offers"][0]["offer_id"]
                break
            await asyncio.sleep(1.0)
        assert offer_id, f"No offer dispatched within 15s for {n}-request test"

        # 4. Fire n simultaneous accept requests for the exact same offer
        async def accept_once():
            r = await client.post(
                f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                headers=rider_hdr,
            )
            return r.status_code

        start = time.perf_counter()
        codes = await asyncio.gather(*(accept_once() for _ in range(n)))
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        counts = Counter(codes)

        print(f"=== {n} Concurrent Accept Attempts ===")
        print(f"Elapsed: {elapsed_ms:.1f} ms | Status codes: {dict(counts)}")
        assert counts.get(200, 0) == 1, f"Expected exactly 1 winner, got {counts}"
        assert counts.get(500, 0) == 0, f"Unexpected 500 errors: {counts}"
        print(f"PASSED ({n}): 1 winner, {counts.get(409, 0)} clean 409s, 0 HTTP 500s.\n")
        return order_id, rider["id"]


async def verify_all(records: list[tuple[int, str, str]]) -> None:
    url = os.getenv("DATABASE_URL", "").replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        print("=== Final PostgreSQL Verification ===")
        async with engine.connect() as conn:
            for n, order_id, expected_rider_id in records:
                res = await conn.execute(
                    text("SELECT status, assigned_rider_id FROM orders WHERE id = :oid"),
                    {"oid": order_id},
                )
                row = res.mappings().first()
                actual = str(row["assigned_rider_id"]) if (row and row["assigned_rider_id"]) else None
                print(f"  n={n}: order={order_id} expected={expected_rider_id} actual={actual}")
    finally:
        await engine.dispose()


async def main() -> None:
    records = []
    for level in (20, 50, 100):
        oid, rid = await run_race(level)
        records.append((level, oid, rid))
    await asyncio.sleep(1.0)
    await verify_all(records)


if __name__ == "__main__":
    asyncio.run(main())