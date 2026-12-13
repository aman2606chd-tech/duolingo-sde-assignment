"""Profile summary assembled from live stats and derived milestones."""

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import User
from app.repositories.course_repository import get_course_path_graph, list_courses
from app.repositories.progress_repository import list_completed_lesson_ids
from app.schemas.stats import MilestoneCard, ProfileResponse, UserPublicProfile
from app.services.progress_service import build_progress_summary
from app.services.stats_service import build_learner_stats

MILESTONE_FIRST_LESSON_XP = 10
MILESTONE_STREAK_DAYS = 1


def _derived_milestones(
    *,
    total_xp: int,
    current_streak: int,
    completed_skills_count: int,
    total_lessons_completed: int,
    today_xp: int,
    daily_xp_goal: int,
) -> list[MilestoneCard]:
    """Build the static/derived milestone cards shown on Profile.

    This is a summary of existing progress. It is not a badge-unlock engine.
    """
    return [
        MilestoneCard(
            id="first-lesson",
            title="First Lesson",
            description="Complete your first lesson.",
            achieved=total_lessons_completed >= 1,
        ),
        MilestoneCard(
            id="first-skill",
            title="Skill Complete",
            description="Finish every lesson in a skill.",
            achieved=completed_skills_count >= 1,
        ),
        MilestoneCard(
            id="streak-started",
            title="Streak Started",
            description="Practice on a local calendar day.",
            achieved=current_streak >= MILESTONE_STREAK_DAYS,
        ),
        MilestoneCard(
            id="xp-collector",
            title="XP Collector",
            description="Earn 30 XP.",
            achieved=total_xp >= MILESTONE_FIRST_LESSON_XP * 3,
        ),
        MilestoneCard(
            id="daily-goal",
            title="Daily Goal",
            description="Reach today's XP goal.",
            achieved=today_xp >= daily_xp_goal,
        ),
    ]


def get_profile(session: Session, user: User, now_utc: datetime) -> ProfileResponse:
    """Return profile identity, regenerated stats, and derived milestones.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        now_utc: Injectable UTC clock value.

    Returns:
        Profile payload for `GET /api/v1/profile`.
    """
    stats = build_learner_stats(session, user, now_utc)
    courses = list_courses(session)
    completed_skills_count = 0
    if courses:
        course = get_course_path_graph(session, courses[0].id)
        if course is not None:
            progress = build_progress_summary(session, course, user.id)
            completed_skills_count = sum(1 for skill in progress.skills if skill.is_completed)

    total_lessons_completed = len(list_completed_lesson_ids(session, user.id))
    return ProfileResponse(
        user=UserPublicProfile.model_validate(user),
        stats=stats,
        completed_skills_count=completed_skills_count,
        total_lessons_completed=total_lessons_completed,
        milestones=_derived_milestones(
            total_xp=stats.total_xp,
            current_streak=stats.current_streak,
            completed_skills_count=completed_skills_count,
            total_lessons_completed=total_lessons_completed,
            today_xp=stats.today_xp,
            daily_xp_goal=stats.daily_xp_goal,
        ),
    )
