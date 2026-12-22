import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = "http://127.0.0.1:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def req(method: str, path: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def run():
    print("=== Concurrency Stress Test (20 parallel accept attempts) ===")

    # 1. Seed 1 customer, 1 restaurant, 1 rider
    st, actors = req("POST", "/api/eval/actors", {
        "customers": 1,
        "restaurants": 1,
        "riders": 1,
        "near": {"lat": 16.5062, "lng": 80.6480},
    })
    assert st in (200, 201), f"Seed failed: {st} {actors}"
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    rider = actors["riders"][0]

    cust_hdr = {"Authorization": f"Bearer {cust['token']}"}
    rest_hdr = {"Authorization": f"Bearer {rest['token']}"}
    rider_hdr = {"Authorization": f"Bearer {rider['token']}"}

    # 2. Place order + pay via signed webhook + mark READY
    order_body = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Stress Biryani", "quantity": 1, "price": 300.0}],
        "dropoff_lat": 16.5120,
        "dropoff_lng": 80.6520,
    }
    st, order = req(
        "POST", "/api/orders", order_body,
        {**cust_hdr, "Idempotency-Key": f"stress-{int(time.time() * 1000)}"},
    )
    assert st == 201, f"Order failed: {st} {order}"
    order_id = order["id"]

    wh_payload = json.dumps({
        "id": f"evt_stress_{int(time.time() * 1000)}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 300.0},
    }).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + wh_payload, hashlib.sha256).hexdigest()
    r = urllib.request.Request(
        f"{BASE}/api/payments/webhook",
        data=wh_payload,
        headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"},
        method="POST",
    )
    with urllib.request.urlopen(r) as resp:
        assert resp.status == 200

    assert req("POST", f"/api/orders/{order_id}/status", {"status": "ACCEPTED"}, rest_hdr)[0] == 200
    assert req("POST", f"/api/orders/{order_id}/status", {"status": "READY"}, rest_hdr)[0] == 200

    # 3. Rider pings near restaurant and gets an offer
    assert req("POST", f"/api/riders/{rider['id']}/location", {"lat": 16.5062, "lng": 80.6480}, rider_hdr)[0] == 200

    offer_id = None
    for _ in range(10):
        st, offers_resp = req("GET", f"/api/riders/{rider['id']}/offers", headers=rider_hdr)
        if st == 200 and offers_resp.get("offers"):
            offer_id = offers_resp["offers"][0]["offer_id"]
            break
        time.sleep(1.0)
    assert offer_id, "No offer dispatched within 10s"

    # 4. Fire 20 simultaneous ACCEPT requests for the exact same offer
    def accept_once(_):
        return req("POST", f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=rider_hdr)

    start = time.perf_counter()
    statuses = []
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(accept_once, i) for i in range(20)]
        for f in as_completed(futures):
            code, _ = f.result()
            statuses.append(code)
    elapsed_ms = (time.perf_counter() - start) * 1000

    wins = statuses.count(200)
    conflicts = statuses.count(409)
    other = [s for s in statuses if s not in (200, 409)]

    print(f"Elapsed: {elapsed_ms:.1f} ms")
    print(f"200 OK (winners): {wins}")
    print(f"409 Conflict (rejected): {conflicts}")
    if other:
        print(f"Other statuses: {other}")

    assert wins == 1, f"Expected EXACTLY 1 winner, got {wins}!"
    assert conflicts == 19, f"Expected 19 conflicts, got {conflicts}!"
    print("\nCONCURRENCY PROOF PASSED: 1 winner, 19 clean 409 rejections, 0 double-assignments.")


if __name__ == "__main__":
    run()