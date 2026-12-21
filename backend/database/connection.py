
import os
from pathlib import Path
from collections.abc import AsyncGenerator

from dotenv import load_dotenv
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


# --------------------------------------------------
# ENVIRONMENT CONFIGURATION
# --------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]

ENV_FILE = PROJECT_ROOT / ".env"

load_dotenv(ENV_FILE)


def get_required_env(name: str) -> str:
    """Read a required environment variable."""
    value = os.getenv(name)

    if not value:
        raise RuntimeError(
            f"Missing required environment variable: {name}"
        )

    return value


DB_HOST = get_required_env("DB_HOST")
DB_PORT = int(get_required_env("DB_PORT"))
DB_NAME = get_required_env("DB_NAME")
DB_USER = get_required_env("DB_USER")
DB_PASSWORD = get_required_env("DB_PASSWORD")


# --------------------------------------------------
# DATABASE URL
# --------------------------------------------------

DATABASE_URL = URL.create(
    drivername="postgresql+psycopg",
    username=DB_USER,
    password=DB_PASSWORD,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)


# --------------------------------------------------
# ASYNCHRONOUS DATABASE ENGINE
# --------------------------------------------------

engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
)


# --------------------------------------------------
# DATABASE SESSION FACTORY
# --------------------------------------------------

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# --------------------------------------------------
# FASTAPI DATABASE DEPENDENCY
# --------------------------------------------------

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Provide one database session per request."""

    async with AsyncSessionLocal() as session:
        yield session


# --------------------------------------------------
# DATABASE SHUTDOWN
# --------------------------------------------------

async def close_database() -> None:
    """Close the database connection pool."""

    await engine.dispose()
