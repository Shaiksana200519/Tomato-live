import redis.asyncio as aioredis
from app.core.config import settings

redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)

RIDER_GEO_KEY = "riders:geo"


def rider_alive_key(rider_id: str) -> str:
    return f"rider:alive:{rider_id}"


def order_channel(order_id: str) -> str:
    return f"order:events:{order_id}"