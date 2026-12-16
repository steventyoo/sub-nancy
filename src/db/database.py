import os

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

from src.config import settings

IS_VERCEL = os.environ.get("VERCEL", "") == "1"

# Use NullPool on Vercel (serverless) to avoid stale connections
engine_kwargs = {}
if "sqlite" in settings.database_url:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
elif IS_VERCEL:
    engine_kwargs["poolclass"] = NullPool
else:
    engine_kwargs["pool_pre_ping"] = True

# Name the driver explicitly. A bare postgresql:// URL lets SQLAlchemy pick
# its default driver, and SQLAlchemy 2.1 switched that default from psycopg2
# (which we install) to psycopg 3 (which we don't) — an unpinned rebuild on
# 2026-12-15 crashed every deploy with "No module named 'psycopg'".
db_url = settings.database_url
for prefix in ("postgres://", "postgresql://"):
    if db_url.startswith(prefix):
        db_url = "postgresql+psycopg2://" + db_url[len(prefix):]
        break

engine = create_engine(db_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    from src.db import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
