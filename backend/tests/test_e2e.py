import hashlib
import hmac
import json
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
    # 1. Health
    st, data = req("GET", "/health")
    assert st == 200, f"Health failed: {st} {data}"
    print("1. Health OK:", data)

    # 2. Seed actors (with required "near" location)
    st, actors = req("POST", "/api/eval/actors", {
        "customers": 1,
        "restaurants": 1,
        "riders": 1,
        "near": {"lat": 16.5062, "lng": 80.6480},
    })
    assert st in (200, 201), f"Eval actors failed: {st} {actors}"
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    rider = actors["riders"][0]
    print("2. Actors created")

    cust_hdr = {"Authorization": f"Bearer {cust['token']}"}
    rest_hdr = {"Authorization": f"Bearer {rest['token']}"}
    rider_hdr = {"Authorization": f"Bearer {rider['token']}"}

    # 3. Idempotent order creation
    idem_key = f"e2e-{int(time.time())}"
    order_body = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Biryani", "quantity": 2, "price": 250.0}],
        "dropoff_lat": 16.5100,
        "dropoff_lng": 80.6500,
    }
    st1, o1 = req("POST", "/api/orders", order_body, {**cust_hdr, "Idempotency-Key": idem_key})
    st2, o2 = req("POST", "/api/orders", order_body, {**cust_hdr, "Idempotency-Key": idem_key})
    assert st1 == 201 and st2 == 201 and o1["id"] == o2["id"], f"Idempotency failed: {o1} vs {o2}"
    order_id = o1["id"]
    print("3. Idempotent order OK:", order_id)

    # 4. Cannot accept before payment
    st, err = req("POST", f"/api/orders/{order_id}/status", {"status": "ACCEPTED"}, rest_hdr)
    assert st == 409, f"Expected 409 before payment, got {st} {err}"
    print("4. Payment gate OK (409)")

    # 5. Signed payment webhook + replay protection
    wh_payload = json.dumps({
        "id": f"evt_{int(time.time())}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 500.0},
    }).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + wh_payload, hashlib.sha256).hexdigest()
    wh_hdr = {"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"}

    def send_wh():
        r = urllib.request.Request(f"{BASE}/api/payments/webhook", data=wh_payload, headers=wh_hdr, method="POST")
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    ws1, w1 = send_wh()
    ws2, w2 = send_wh()
    assert ws1 == 200 and w1["duplicate"] is False and w2["duplicate"] is True, f"Webhook failed: {w1} {w2}"
    print("5. Signed webhook + idempotency OK")

    # 6. Restaurant moves PLACED -> ACCEPTED -> READY
    st, body = req("POST", f"/api/orders/{order_id}/status", {"status": "ACCEPTED"}, rest_hdr)
    assert st == 200, f"ACCEPTED failed: {st} {body}"
    st, body = req("POST", f"/api/orders/{order_id}/status", {"status": "READY"}, rest_hdr)
    assert st == 200, f"READY failed: {st} {body}"
    print("6. Order READY")

    # 7. Rider sends GPS ping near restaurant
    st, body = req("POST", f"/api/riders/{rider['id']}/location", {"lat": 16.5062, "lng": 80.6480}, rider_hdr)
    assert st == 200, f"Location ping failed: {st} {body}"

    # 8. Wait for background dispatch worker to create offer for THIS order
    offer_id = None
    for _ in range(25):
        st, offers_resp = req("GET", f"/api/riders/{rider['id']}/offers", headers=rider_hdr)
        if st == 200 and offers_resp.get("offers"):
            match = next((o for o in offers_resp["offers"] if o.get("order_id") == order_id), None)
            if match:
                offer_id = match["offer_id"]
                break
        time.sleep(1.0)
    assert offer_id, "No offer dispatched within 25s"
    print("7. Offer dispatched OK:", offer_id)

    # 9. Atomic accept -> PICKED_UP -> DELIVERED
    st, acc = req("POST", f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=rider_hdr)
    assert st == 200 and acc["status"] == "ACCEPTED", f"Accept failed: {st} {acc}"
    st, body = req("POST", f"/api/orders/{order_id}/status", {"status": "PICKED_UP"}, rider_hdr)
    assert st == 200, f"PICKED_UP failed: {st} {body}"
    st, body = req("POST", f"/api/orders/{order_id}/status", {"status": "DELIVERED"}, rider_hdr)
    assert st == 200, f"DELIVERED failed: {st} {body}"
    print("8. Accept -> PICKED_UP -> DELIVERED OK")

    # 10. Grounded support check
    st, sup = req("POST", f"/api/orders/{order_id}/support", {"question": "Where is my order?"}, cust_hdr)
    assert st == 200 and "DELIVERED" in sup["answer"], f"Support failed: {st} {sup}"
    print("9. Grounded support OK:", sup["answer"])
    print("\nALL E2E CHECKS PASSED!")


if __name__ == "__main__":
    run()