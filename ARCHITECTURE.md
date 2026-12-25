# Tomato Live — System Architecture

## 1. High-Level Architecture

```text
  [ Client / Operations Dashboard / Evaluators ]
                    |
                    v  (HTTP / REST + SSE)
             +-------------+
             | FastAPI App |  (backend/app/main.py)
             +------+------+
                    |
       +------------+------------+
       |                         |
       v                         v
+--------------+         +---------------+
|  PostgreSQL  |         |     Redis     |
|    (Neon)    |         | GEO + Pub/Sub |
+--------------+         +-------+-------+
       ^                         ^
       |    (row locks / state)  |  (60s TTL / events)
       +------------+------------+
                    |
           +--------+--------+
           | Dispatch Worker |  (backend/app/workers/dispatch_worker.py)
           +-----------------+