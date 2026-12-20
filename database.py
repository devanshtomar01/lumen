import os
from typing import Iterator

from dotenv import load_dotenv
from sqlmodel import Session, SQLModel, create_engine

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if not DATABASE_URL:
    # Local-testing fallback ONLY when DATABASE_URL is unset.
    DATABASE_URL = "sqlite:///./lumen.db"

# Always use the psycopg2 driver we install. Newer SQLAlchemy defaults a bare
# "postgresql://" URL to psycopg (v3), which is not installed here. This also
# upgrades the legacy "postgres://" scheme some hosts still hand out.
for _prefix in ("postgres://", "postgresql://"):
    if DATABASE_URL.startswith(_prefix):
        DATABASE_URL = "postgresql+psycopg2://" + DATABASE_URL[len(_prefix):]
        break

_engine_kwargs = {"echo": False, "pool_pre_ping": True}

if DATABASE_URL.startswith("sqlite"):
    _engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    # Serverless-friendly pool for hosted Postgres (Neon, Supabase, ...):
    # keep few connections, and recycle them before the server drops idle ones.
    _engine_kwargs.update(pool_size=3, max_overflow=2, pool_recycle=300)

engine = create_engine(DATABASE_URL, **_engine_kwargs)


def describe_database() -> str:
    """Human-readable description of the active database (never includes the password)."""
    url = engine.url
    if url.get_backend_name() == "sqlite":
        return f"SQLite file ({url.database}) - local testing only"
    return f"PostgreSQL at {url.host}"


def create_db_and_tables() -> None:
    # Import here so the models register themselves on SQLModel.metadata.
    import models  # noqa: F401

    SQLModel.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session
