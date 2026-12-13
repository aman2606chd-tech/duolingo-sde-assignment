"""FastAPI dependencies for the database session, UTC clock, and default learner."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Annotated

from fastapi import Depends, Header, status
from sqlalchemy.orm import Session

from app.core.clock import get_utc_now
from app.core.errors import raise_api_error
from app.db.session import get_db
from app.models import User
from app.repositories.user_repository import get_default_user

DbSession = Annotated[Session, Depends(get_db)]


def get_current_user(session: DbSession) -> User:
    """Resolve the demo learner via `User.is_default == True`.

    Args:
        session: Request-scoped SQLAlchemy session.

    Returns:
        The active default learner.

    Raises:
        HTTPException: 503 when seed data has not created a default learner.
    """
    user = get_default_user(session)
    if user is None:
        raise_api_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Default learner is not available.",
            "DEFAULT_USER_MISSING",
        )
    return user


def get_request_utc_now(
    timezone: Annotated[str | None, Header(alias="X-Learner-Timezone")] = None,
) -> datetime:
    """Return the current instant in the learner's calendar timezone."""
    now = get_utc_now()
    try:
        return now.astimezone(ZoneInfo(timezone or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return now
