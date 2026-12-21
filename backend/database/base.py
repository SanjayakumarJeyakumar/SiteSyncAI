
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """
    Common declarative base for all SiteSyncAI database models.

    Every SQLAlchemy ORM model will inherit from this class.
    """

    pass
