import os
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base

DATABASE_URL = os.getenv("DATABASE_URL", "")
connect_args = {}

if not DATABASE_URL:
    # Default to lightweight local SQLite for zero-setup deployment (Colab, Cloud Run quick test)
    DATABASE_URL = "sqlite+aiosqlite:///./oralscan.db"
    connect_args = {"check_same_thread": False}
else:
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)
    elif DATABASE_URL.startswith("postgresql://") and not DATABASE_URL.startswith("postgresql+asyncpg://"):
        DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

    # asyncpg does not accept libpq query params like sslmode/channel_binding in the URL
    if DATABASE_URL.startswith("postgresql+asyncpg://"):
        parsed = urlparse(DATABASE_URL)
        query_params = parse_qs(parsed.query)
        ssl_mode = query_params.pop("sslmode", [None])[0]
        query_params.pop("channel_binding", None)
        if ssl_mode and ssl_mode != "disable":
            connect_args["ssl"] = "require"
        clean_query = urlencode({k: v[0] for k, v in query_params.items()})
        DATABASE_URL = urlunparse(parsed._replace(query=clean_query))

engine = create_async_engine(DATABASE_URL, echo=False, connect_args=connect_args, pool_pre_ping=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
Base = declarative_base()

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
