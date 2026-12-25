# Tomato Live — Concurrency-Safe Order Dispatch & Live Tracking Backend

A production-grade food delivery dispatch and real-time tracking backend built with **FastAPI**, **PostgreSQL (Neon)**, and **Redis**, designed for strict concurrency safety, idempotent webhooks, and live Server-Sent Events (SSE) tracking.

## Key Features & Engineering Highlights

* **Atomic Dispatch & Zero Double-Assignments:** Uses PostgreSQL row-level locking (`SELECT ... FOR UPDATE`) inside transactions to convert rider capacity reservations into active assignments atomically. Proven under load: **1 winner, 19 clean `409 Conflict` rejections, 0 double-assignments** across 20 parallel accept attempts.
* **Strict Order State Machine:** Enforces legal transitions (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`), role-based permissions (`customer`, `restaurant`, `rider`, `admin`), and a payment gate blocking `ACCEPTED` until payment succeeds.
* **Idempotent Order Creation:** Requires an `Idempotency-Key` header on `POST /api/orders` so duplicate retries return the exact same order without creating duplicates.
* **Signed HMAC-SHA256 Payment Webhooks:** Verifies raw request bodies with constant-time comparison (`hmac.compare_digest`), enforces a 5-minute timestamp drift window to prevent replay attacks, and deduplicates `event.id` in `processed_webhooks`.
* **Live SSE Tracking & Haversine ETA:** Streams real-time order snapshots, status changes, and rider GPS updates over `GET /api/orders/{order_id}/track` using Redis Pub/Sub with automatic Haversine ETA recalculation.
* **Background Dispatch Worker:** Continuously expires timed-out 30-second offers (releasing reserved rider capacity) and dispatches unassigned `READY` orders to the nearest online rider.
* **Grounded AI Support:** `POST /api/orders/{order_id}/support` answers customer queries strictly from live PostgreSQL order state, events, and calculated ETA.

## Architecture

```text
Client / Evaluator
       │
       ▼
  FastAPI API (Async)
   ├── Auth & Eval Hook (/api/auth, /api/eval/actors)
   ├── Orders & State Machine (/api/orders)
   ├── HMAC Payment Webhook (/api/payments/webhook)
   ├── Riders & Atomic Accept (/api/riders)
   ├── SSE Live Tracking (/api/orders/{id}/track)
   └── Grounded Support (/api/orders/{id}/support)
       │
       ├──► PostgreSQL (Neon) — Source of truth, row locks, idempotency keys
       ├──► Redis — GEO rider locations, 60s online TTL, Pub/Sub for SSE
       └──► Background Dispatch Worker — Offer expiry & nearest-rider matching
## Screenshots
![Dashboard](screenshots/dashboard.png)
![Race Test](screenshots/race-test.png)
![Route Simulation](screenshots/route.png)
![API Docs](screenshots/api-docs.png)