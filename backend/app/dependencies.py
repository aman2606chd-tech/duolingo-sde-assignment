"""FastAPI dependencies for the database session, UTC clock, and default learner."""

from datetime import datetime
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Annotated

from fastapi import Depends, Header, status
from sqlalchemy.orm import Session

from app.core.clock import get_utc_now
from app.core.errors import raise_api_error
from app.db.session import get_db
from app.models import User, UserStats
from app.repositories.user_repository import get_default_user

DbSession = Annotated[Session, Depends(get_db)]


def get_current_user(session: DbSession, guest: Annotated[str | None, Header(alias="X-Learner-ID")] = None) -> User:
    """Resolve the demo learner via `User.is_default == True`.

    Args:
        session: Request-scoped SQLAlchemy session.

    Returns:
        The active default learner.

    Raises:
        HTTPException: 503 when seed data has not created a default learner.
    """
    if guest:
        try:
            token = UUID(guest).hex
        except ValueError:
            raise_api_error(400, "Invalid learner ID.", "INVALID_LEARNER_ID")
        username = "guest_" + token
        user = session.scalar(select(User).where(User.username == username))
        if user is None:
            user = User(username=username, display_name="Learner " + token[:6], avatar_color="#58cc02", is_default=False, created_at=get_utc_now(), is_active=True, stats=UserStats())
            session.add(user)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                user = session.scalar(select(User).where(User.username == username))
        if user is not None:
            return user
        raise_api_error(503, "Learner unavailable.", "LEARNER_UNAVAILABLE")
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
