from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session
from travel.core.settings import settings

engine = create_engine(str(settings.database_url), pool_pre_ping=True, pool_timeout=5,
                       connect_args={"connect_timeout": 4, "options": "-c statement_timeout=8000"})


class Base(DeclarativeBase):
    pass


def session():
    with Session(engine) as db:
        yield db
