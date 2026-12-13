from collections.abc import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.core.config import get_settings

settings = get_settings()

# Engine manages the database connection pool.
engine = create_engine(settings.database_url)

# SessionLocal creates one database session per request.
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

_INSERT_ACTOR = "wasteops.added_by"
_SET_INSERT_ACTOR = text("SELECT pg_catalog.set_config('wasteops.added_by', :username, true)")


def _write_insert_actor(connection: Connection, username: str | None) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(_SET_INSERT_ACTOR, {"username": username or ""})


@event.listens_for(SessionLocal, "after_begin")
def _restore_insert_actor(session: Session, transaction, connection: Connection) -> None:
    if not transaction.nested and _INSERT_ACTOR in session.info:
        _write_insert_actor(connection, session.info[_INSERT_ACTOR])


def set_insert_actor(db: Session, username: str | None) -> None:
    """Attach a verified username to the current request's database transactions."""
    if _INSERT_ACTOR in db.info and db.info[_INSERT_ACTOR] == username:
        return
    if db.in_transaction():
        # Authentication usually already queried the session, so the transaction
        # is open before we know which username to attach.
        connection = db.connection()
        _write_insert_actor(connection, username)
    db.info[_INSERT_ACTOR] = username


# All SQLAlchemy models inherit from Base so their metadata can be discovered.
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    # FastAPI dependency that opens a session for the request and always closes it.
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
