import random
import uuid
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.models.entities import RestaurantProfile, RiderProfile, User

router = APIRouter(prefix="/api/eval", tags=["evaluation"])


class NearLocation(BaseModel):
    lat: float
    lng: float


class EvalActorsRequest(BaseModel):
    customers: int = Field(default=1, ge=0, le=100)
    restaurants: int = Field(default=1, ge=0, le=50)
    riders: int = Field(default=1, ge=0, le=100)
    near: NearLocation


def _jitter(coord: float, delta: float = 0.015) -> float:
    return coord + random.uniform(-delta, delta)


@router.post("/actors", status_code=201)
async def seed_eval_actors(
    body: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
):
    password_hash = hash_password("eval-password-123")
    customers_out = []
    restaurants_out = []
    riders_out = []

    for _ in range(body.customers):
        uid = uuid.uuid4()
        email = f"cust-{uid.hex[:8]}@eval.local"
        name = f"Customer {uid.hex[:4]}"
        user = User(id=uid, email=email, name=name, password_hash=password_hash, role="customer")
        db.add(user)
        customers_out.append({
            "id": str(uid),
            "email": email,
            "name": name,
            "token": create_access_token(str(uid), "customer"),
        })

    # Flush users first so foreign keys for restaurants and riders exist
    await db.flush()

    for _ in range(body.restaurants):
        uid = uuid.uuid4()
        email = f"rest-{uid.hex[:8]}@eval.local"
        name = f"Restaurant {uid.hex[:4]}"
        lat = _jitter(body.near.lat)
        lng = _jitter(body.near.lng)
        user = User(id=uid, email=email, name=name, password_hash=password_hash, role="restaurant")
        db.add(user)
        await db.flush()
        db.add(RestaurantProfile(id=uid, lat=lat, lng=lng))
        restaurants_out.append({
            "id": str(uid),
            "email": email,
            "name": name,
            "lat": lat,
            "lng": lng,
            "token": create_access_token(str(uid), "restaurant"),
        })

    for _ in range(body.riders):
        uid = uuid.uuid4()
        email = f"rider-{uid.hex[:8]}@eval.local"
        name = f"Rider {uid.hex[:4]}"
        user = User(id=uid, email=email, name=name, password_hash=password_hash, role="rider")
        db.add(user)
        await db.flush()
        db.add(RiderProfile(id=uid))
        riders_out.append({
            "id": str(uid),
            "email": email,
            "name": name,
            "token": create_access_token(str(uid), "rider"),
        })

    await db.commit()

    return {
        "customers": customers_out,
        "restaurants": restaurants_out,
        "riders": riders_out,
    }