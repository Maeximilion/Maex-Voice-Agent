"""Database access: one engine per process, one session per request."""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from api.config import settings

# pool_pre_ping: a connection cut by the server (DB restart, timeout) is
# detected and replaced instead of surfacing as an error all the way to the agent.
#
# isolation_level: READ COMMITTED is part of the locking protocol of the writing
# operations (domain/callbacks, domain/reservations). Whoever obtains an advisory
# lock must afterwards see what the predecessor committed. Under REPEATABLE READ
# the transaction keeps reading the state of its start, i.e. the state before
# the foreign commit, and creates the same record a second time. Postgres has
# this value as its default; it is stated explicitly here so that a different
# server setting does not silently undermine the domain logic.
engine = create_engine(
    settings.database_url, pool_pre_ping=True, isolation_level="READ COMMITTED"
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency. The domain logic decides on commit; rollback and close happen here."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
