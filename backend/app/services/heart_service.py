"""Lazy heart regeneration and mocked practice refill."""

from datetime import UTC, datetime, timedelta

from app.core.constants import HEART_REGEN_MINUTES, HEART_REGEN_SECONDS
from app.models import UserStats


def _as_utc(timestamp: datetime) -> datetime:
    """Treat naive timestamps as UTC so SQLite rows stay comparable.

    Args:
        timestamp: Stored regeneration instant.

    Returns:
        A timezone-aware UTC datetime.
    """
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp.astimezone(UTC)


def apply_lazy_heart_regeneration(stats: UserStats, now_utc: datetime) -> bool:
    """Grant hearts for elapsed 30-minute intervals, preserving leftover time.

    Whenever stats are read or mutated, elapsed whole 30-minute intervals grant
    hearts up to `max_hearts`. Partial remainder stays in `last_heart_regeneration_at`.
    When hearts are full, the timestamp is cleared to `None`.

    Args:
        stats: Mutable learner stats row.
        now_utc: Injectable UTC clock value.

    Returns:
        `True` when hearts or the regeneration timestamp changed.
    """
    changed = False
    if stats.hearts >= stats.max_hearts:
        if stats.last_heart_regeneration_at is not None:
            stats.last_heart_regeneration_at = None
            changed = True
        return changed

    if stats.last_heart_regeneration_at is None:
        return False

    regen_started_at = _as_utc(stats.last_heart_regeneration_at)
    elapsed_seconds = (_as_utc(now_utc) - regen_started_at).total_seconds()
    gained = int(elapsed_seconds // HEART_REGEN_SECONDS)
    if gained <= 0:
        return False

    stats.hearts = min(stats.max_hearts, stats.hearts + gained)
    if stats.hearts >= stats.max_hearts:
        stats.last_heart_regeneration_at = None
    else:
        stats.last_heart_regeneration_at = regen_started_at + timedelta(
            minutes=HEART_REGEN_MINUTES * gained
        )
    return True


def next_heart_in_seconds(stats: UserStats, now_utc: datetime) -> int | None:
    """Return seconds until the next regenerated heart, or `None` when full.

    Args:
        stats: Learner stats after lazy regeneration.
        now_utc: Injectable UTC clock value.

    Returns:
        Remaining seconds, or `None` when hearts are already full.
    """
    if stats.hearts >= stats.max_hearts or stats.last_heart_regeneration_at is None:
        return None
    regen_started_at = _as_utc(stats.last_heart_regeneration_at)
    elapsed_seconds = max(0.0, (now_utc - regen_started_at).total_seconds())
    remaining = HEART_REGEN_SECONDS - int(elapsed_seconds % HEART_REGEN_SECONDS)
    if remaining == HEART_REGEN_SECONDS and elapsed_seconds > 0:
        return 0
    return remaining


def restore_practice_heart(stats: UserStats, now_utc: datetime) -> None:
    """Restore one practice heart after lazy regeneration has already been applied.

    Args:
        stats: Mutable learner stats row with hearts below `max_hearts`.
        now_utc: Injectable UTC clock value.

    Raises:
        ValueError: If hearts are already full.
    """
    if stats.hearts >= stats.max_hearts:
        raise ValueError("Hearts are already full.")
    stats.hearts += 1
    if stats.hearts >= stats.max_hearts:
        stats.last_heart_regeneration_at = None
        return
    if stats.last_heart_regeneration_at is None:
        stats.last_heart_regeneration_at = _as_utc(now_utc)
