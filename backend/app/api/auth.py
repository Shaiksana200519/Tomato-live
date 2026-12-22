from fastapi import APIRouter, Depends
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import create_access_token, hash_password, verify_password
from app.models.entities import RestaurantProfile, RiderProfile, User

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: str = "customer"  # customer, restaurant, rider, admin
    lat: float = 16.5062
    lng: float = 80.6480
    capacity: int = 2


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


@router.post("/register")
async def register(body: RegisterRequest, db: AsyncSession = Depends(get_db)):
    if body.role not in {"customer", "restaurant", "rider", "admin"}:
        raise AppError("INVALID_ROLE", "Role must be customer, restaurant, rider, or admin", 400)

    existing = await db.execute(select(User).where(User.email == body.email))
    if existing.scalar_one_or_none():
        raise AppError("EMAIL_EXISTS", "Email is already registered", 409)

    user = User(
        email=body.email,
        password_hash=hash_password(body.password),
        role=body.role,
        name=body.name,
    )
    db.add(user)
    await db.flush()

    if body.role == "rider":
        db.add(RiderProfile(id=user.id, capacity=body.capacity))
    elif body.role == "restaurant":
        db.add(RestaurantProfile(id=user.id, lat=body.lat, lng=body.lng))

    await db.commit()
    token = create_access_token(str(user.id), user.role)
    return {"id": str(user.id), "role": user.role, "name": user.name, "token": token}


@router.post("/login")
async def login(body: LoginRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.email == body.email))
    user = result.scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        raise AppError("INVALID_CREDENTIALS", "Incorrect email or password", 401)

    token = create_access_token(str(user.id), user.role)
    return {"id": str(user.id), "role": user.role, "name": user.name, "token": token}