from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: str = "development"
    DATABASE_URL: str = "postgresql+asyncpg://localhost:5432/tomato_live"
    SYNC_DATABASE_URL: str = "postgresql+psycopg2://localhost:5432/tomato_live"
    REDIS_URL: str = "redis://localhost:6379/0"

    JWT_SECRET: str = "dev-secret-change-me"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440

    WEBHOOK_SECRET: str = "whsec_aiopen_r2_test"
    ENABLE_EVAL_HOOKS: bool = False

    DISPATCH_RADIUS_KM: float = 5.0
    OFFER_TTL_SECONDS: int = 30
    RIDER_OFFLINE_SECONDS: int = 60
    AVG_SPEED_KMH: float = 25.0
    GROQ_API_KEY: str = ""


settings = Settings()