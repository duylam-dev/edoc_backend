from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings


class Base(DeclarativeBase):
    """Base SQLAlchemy declarative class."""


settings = get_settings()

connect_args: dict = {}
engine_kwargs: dict = {"future": True}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False
else:
    # Avoid a synchronous SELECT 1 WAN round-trip on every checkout (pool_pre_ping)
    # while still recycling idle connections cleanly before TiDB/MySQL timeouts.
    engine_kwargs.update(
        pool_pre_ping=False,
        pool_recycle=240,
        pool_size=10,
        max_overflow=20,
    )

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    **engine_kwargs,
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, future=True)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
