import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request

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
    print("=== Live SSE Tracking & ETA Test ===")

    # 1. Seed actors & place/pay/ready order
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

    st, order = req(
        "POST", "/api/orders",
        {
            "restaurant_id": rest["id"],
            "items": [{"name": "SSE Masala Dosa", "quantity": 1, "price": 180.0}],
            "dropoff_lat": 16.5200,
            "dropoff_lng": 80.6600,
        },
        {**cust_hdr, "Idempotency-Key": f"sse-{int(time.time() * 1000)}"},
    )
    assert st == 201
    order_id = order["id"]

    wh_payload = json.dumps({
        "id": f"evt_sse_{int(time.time() * 1000)}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 180.0},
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

    # 2. Rider pings near restaurant, gets offer, accepts it
    assert req("POST", f"/api/riders/{rider['id']}/location", {"lat": 16.5062, "lng": 80.6480}, rider_hdr)[0] == 200

    offer_id = None
    for _ in range(10):
        st, offers_resp = req("GET", f"/api/riders/{rider['id']}/offers", headers=rider_hdr)
        if st == 200 and offers_resp.get("offers"):
            offer_id = offers_resp["offers"][0]["offer_id"]
            break
        time.sleep(1.0)
    assert offer_id, "No offer dispatched within 10s"

    assert req("POST", f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=rider_hdr)[0] == 200

    # 3. Connect to SSE tracking stream & read initial snapshot
    sse_req = urllib.request.Request(
        f"{BASE}/api/orders/{order_id}/track",
        headers={**cust_hdr, "Accept": "text/event-stream"},
        method="GET",
    )
    events = []

    def read_stream():
        try:
            with urllib.request.urlopen(sse_req, timeout=8) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        events.append(payload)
                        print("SSE event:", payload)
                        if len(events) >= 2:
                            break
        except Exception as exc:
            print("Stream closed:", exc)

    t = threading.Thread(target=read_stream, daemon=True)
    t.start()
    time.sleep(1.5)

    # 4. Rider sends a live GPS update moving closer to dropoff
    assert req("POST", f"/api/riders/{rider['id']}/location", {"lat": 16.5150, "lng": 80.6550}, rider_hdr)[0] == 200
    t.join(timeout=4.0)

    assert len(events) >= 1, "No SSE events received!"
    assert events[0]["event"] == "snapshot"
    assert events[0]["order_id"] == order_id
    assert events[0]["eta_minutes"] is not None, "Initial ETA missing!"
    print(f"\nSSE SNAPSHOT OK | Initial ETA: {events[0]['eta_minutes']} mins")
    if len(events) >= 2:
        print(f"LIVE UPDATE OK  | Events received: {len(events)}")


if __name__ == "__main__":
    run()