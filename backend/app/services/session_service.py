"""Lesson session lifecycle: start/resume, answers, completion, and abandon."""

from datetime import UTC, date, datetime, timedelta

from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.constants import REPLAY_XP_REWARD
from app.core.errors import raise_api_error
from app.models import (
    DailyActivity,
    Exercise,
    ExerciseAttempt,
    Lesson,
    LessonSession,
    Skill,
    User,
    UserLessonCompletion,
    UserSkillProgress,
)
from app.repositories.course_repository import (
    get_course_path_graph,
    get_lesson_with_exercises,
    list_active_lessons_for_skill,
)
from app.repositories.progress_repository import get_daily_activity, list_completed_lesson_ids
from app.repositories.session_repository import (
    get_attempt_by_exercise_id,
    get_attempt_by_request_id,
    get_session_for_user,
    list_in_progress_sessions,
)
from app.schemas.lesson import SanitizedExercise
from app.schemas.session import (
    AbandonSessionResponse,
    AnswerResponse,
    CompleteSessionResponse,
    SessionAttempt,
    SessionResponse,
    SessionState,
)
from app.schemas.stats import SkillProgressItem
from app.services.exercise_engine import (
    InvalidSubmittedAnswer,
    correct_answer_display,
    evaluate_submitted_answer,
)
from app.services.heart_service import apply_lazy_heart_regeneration
from app.services.progress_service import SKILL_STATUS_LOCKED, skill_status_for_learner
from app.services.stats_service import build_learner_stats

ACCURACY_PERCENT_SCALE = 100
CROWN_COMPLETED = 1


def _skills_by_id_for_lesson_skill(session: Session, skill: Skill) -> dict[int, Skill]:
    """Load sibling skills so unlock checks can inspect the predecessor.

    Args:
        session: Open SQLAlchemy session.
        skill: Skill that owns the lesson.

    Returns:
        Course skills keyed by id.
    """
    course = get_course_path_graph(session, skill.unit.course_id)
    if course is None:
        return {skill.id: skill}
    return {course_skill.id: course_skill for unit in course.units for course_skill in unit.skills}


def _require_stats(user: User) -> None:
    """Fail closed when the default learner has no stats row.

    Args:
        user: Current learner.

    Raises:
        RuntimeError: If stats are missing.
    """
    if user.stats is None:
        raise RuntimeError("Current learner is missing a stats row.")


def _sanitize_exercises(lesson: Lesson) -> list[SanitizedExercise]:
    """Strip answer keys and pre-submission explanations from session exercises.

    Args:
        lesson: Lesson with ordered exercises loaded.

    Returns:
        Public exercise payloads for the lesson player.
    """
    return [
        SanitizedExercise(
            id=exercise.id,
            code=exercise.code,
            exercise_type=exercise.exercise_type,
            prompt=exercise.prompt,
            instruction=exercise.instruction,
            explanation=None,
            options_json=exercise.options_json,
            content_json=exercise.content_json,
            order_index=exercise.order_index,
        )
        for exercise in lesson.exercises
    ]


def _session_state(lesson_session: LessonSession, user: User) -> SessionState:
    """Build the public session header from ORM state and current hearts.

    Args:
        lesson_session: Persisted session row.
        user: Current learner with stats.

    Returns:
        Session state for API responses.
    """
    _require_stats(user)
    assert user.stats is not None
    return SessionState(
        id=lesson_session.id,
        lesson_id=lesson_session.lesson_id,
        status=lesson_session.status,  # type: ignore[arg-type]
        current_exercise_index=lesson_session.current_exercise_index,
        correct_count=lesson_session.correct_count,
        mistakes_count=lesson_session.mistakes_count,
        xp_awarded=lesson_session.xp_awarded,
        hearts=user.stats.hearts,
        max_hearts=user.stats.max_hearts,
    )


def _session_response(
    session: Session,
    lesson_session: LessonSession,
    lesson: Lesson,
    user: User,
) -> SessionResponse:
    """Assemble the start/resume/get session payload.

    Args:
        session: Open SQLAlchemy session.
        lesson_session: Persisted session.
        lesson: Lesson with exercises.
        user: Current learner.

    Returns:
        Sanitized session response.
    """
    # Refresh scalars only so the selectinloaded attempts stay loaded.
    session.refresh(
        lesson_session,
        attribute_names=[
            "status",
            "current_exercise_index",
            "correct_count",
            "mistakes_count",
            "xp_awarded",
        ],
    )
    attempts = [
        SessionAttempt(
            exercise_id=attempt.exercise_id,
            request_id=attempt.request_id,
            submitted_answer_json=attempt.submitted_answer_json,
            is_correct=attempt.is_correct,
        )
        for attempt in sorted(lesson_session.attempts, key=lambda item: item.id)
    ]
    return SessionResponse(
        session=_session_state(lesson_session, user),
        lesson_title=lesson.title,
        skill_title=lesson.skill.title,
        exercises=_sanitize_exercises(lesson),
        attempts=attempts,
    )


def _assert_lesson_playable(session: Session, lesson: Lesson | None, user: User) -> Lesson:
    """Enforce existence, unlock, and non-empty exercise guards.

    Args:
        session: Open SQLAlchemy session.
        lesson: Loaded lesson or `None`.
        user: Current learner.

    Returns:
        The playable lesson.

    Raises:
        HTTPException: 404, 403, or 422 for the corresponding guards.
    """
    if lesson is None or not lesson.is_active:
        raise_api_error(status.HTTP_404_NOT_FOUND, "Lesson not found.", "LESSON_NOT_FOUND")
    completed_lesson_ids = list_completed_lesson_ids(session, user.id)
    skills_by_id = _skills_by_id_for_lesson_skill(session, lesson.skill)
    skill_status = skill_status_for_learner(lesson.skill, completed_lesson_ids, skills_by_id)
    if skill_status == SKILL_STATUS_LOCKED:
        raise_api_error(
            status.HTTP_403_FORBIDDEN,
            "Complete all lessons in the previous skill to unlock this lesson.",
            "SKILL_LOCKED",
        )
    if not lesson.exercises:
        raise_api_error(
            422,
            "This lesson has no exercises.",
            "LESSON_EMPTY",
        )
    return lesson


def _owned_session(session: Session, user: User, session_id: int) -> LessonSession:
    """Load a session that belongs to the current learner.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        session_id: Session primary key.

    Returns:
        The owned session.

    Raises:
        HTTPException: 404 when missing or not owned.
    """
    lesson_session = get_session_for_user(session, session_id, user.id)
    if lesson_session is None:
        raise_api_error(status.HTTP_404_NOT_FOUND, "Session not found.", "SESSION_NOT_FOUND")
    return lesson_session


def _answer_response(
    lesson_session: LessonSession,
    attempt: ExerciseAttempt,
    exercise: Exercise,
    user: User,
) -> AnswerResponse:
    """Build the answer result, including the correct solution after evaluation.

    Args:
        lesson_session: Session after the attempt was recorded.
        attempt: Stored attempt.
        exercise: Exercise that was answered.
        user: Current learner with updated hearts.

    Returns:
        Feedback payload for the lesson player.
    """
    _require_stats(user)
    assert user.stats is not None
    return AnswerResponse(
        is_correct=attempt.is_correct,
        correct_answer_display=correct_answer_display(exercise),
        explanation=exercise.explanation,
        hearts_remaining=user.stats.hearts,
        max_hearts=user.stats.max_hearts,
        session_status=lesson_session.status,  # type: ignore[arg-type]
        current_exercise_index=lesson_session.current_exercise_index,
        correct_count=lesson_session.correct_count,
        mistakes_count=lesson_session.mistakes_count,
    )


def _begin_immediate_session_lock(session: Session, user: User) -> None:
    """Serialize SQLite session starts so concurrent opens cannot both insert.

    Auth already opened a deferred transaction. Ending it lets `BEGIN IMMEDIATE`
    take the reserved lock before the resume lookup.

    Args:
        session: Request-scoped SQLAlchemy session.
        user: Default learner loaded by the auth dependency.
    """
    session.commit()
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    session.refresh(user)
    if user.stats is not None:
        session.refresh(user.stats)


def _resume_canonical_session(
    session: Session,
    user: User,
    lesson_id: int,
) -> LessonSession | None:
    """Keep the progressed in-progress session and abandon empty duplicates.

    A React Strict Mode remount can POST `/sessions` twice before either insert
    commits. Resume must return the session that already has answers.

    Args:
        session: Open SQLAlchemy session holding the immediate lock.
        user: Current learner.
        lesson_id: Lesson primary key.

    Returns:
        The session to resume, or `None` when the lesson has no open session.
    """
    open_sessions = list_in_progress_sessions(session, user.id, lesson_id)
    if not open_sessions:
        return None

    canonical = max(
        open_sessions,
        key=lambda item: (len(item.attempts), item.current_exercise_index, -item.id),
    )
    abandoned = False
    for open_session in open_sessions:
        if open_session.id == canonical.id:
            continue
        open_session.status = "abandoned"
        session.add(open_session)
        abandoned = True
    if abandoned:
        session.commit()
        session.refresh(canonical)
    return canonical


def create_or_resume_session(
    session: Session,
    user: User,
    lesson_id: int,
    now_utc: datetime,
) -> SessionResponse:
    """Resume an in-progress session or create a new one after playability checks.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        lesson_id: Lesson to start.
        now_utc: Injectable UTC clock.

    Returns:
        Session payload with sanitized exercises.

    Raises:
        HTTPException: 403 locked, 409 no hearts, 422 empty lesson, 404 missing.
    """
    _begin_immediate_session_lock(session, user)
    lesson = _assert_lesson_playable(session, get_lesson_with_exercises(session, lesson_id), user)
    _require_stats(user)
    assert user.stats is not None
    if apply_lazy_heart_regeneration(user.stats, now_utc):
        session.add(user.stats)
        session.commit()
        session.refresh(user.stats)
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    if user.stats.hearts <= 0:
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "You need at least one heart to start a lesson.",
            "NO_HEARTS",
        )

    existing = _resume_canonical_session(session, user, lesson.id)
    if existing is not None:
        return _session_response(session, existing, lesson, user)

    lesson_session = LessonSession(
        user_id=user.id,
        lesson_id=lesson.id,
        status="in_progress",
        current_exercise_index=0,
        correct_count=0,
        mistakes_count=0,
        xp_awarded=0,
        started_at=now_utc.astimezone(UTC),
    )
    session.add(lesson_session)
    session.commit()
    session.refresh(lesson_session)
    return _session_response(session, lesson_session, lesson, user)


def get_session(
    session: Session,
    user: User,
    session_id: int,
    now_utc: datetime,
) -> SessionResponse:
    """Return an owned session with sanitized exercises and prior attempts.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        session_id: Session primary key.
        now_utc: Injectable UTC clock.

    Returns:
        Session payload without answer keys.
    """
    lesson_session = _owned_session(session, user, session_id)
    lesson = get_lesson_with_exercises(session, lesson_session.lesson_id)
    if lesson is None:
        raise_api_error(status.HTTP_404_NOT_FOUND, "Lesson not found.", "LESSON_NOT_FOUND")
    _require_stats(user)
    assert user.stats is not None
    if apply_lazy_heart_regeneration(user.stats, now_utc):
        session.add(user.stats)
        session.commit()
        session.refresh(user.stats)
    return _session_response(session, lesson_session, lesson, user)


def submit_answer(
    session: Session,
    user: User,
    session_id: int,
    exercise_id: int,
    request_id: str,
    answer: dict[str, object],
    now_utc: datetime,
) -> AnswerResponse:
    """Evaluate one answer, deduct a heart on mistakes, and fail at zero hearts.

    Same `request_id` retries return the stored result. A different `request_id`
    for an already answered exercise returns 409.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        session_id: Session primary key.
        exercise_id: Exercise being answered.
        request_id: Client idempotency key.
        answer: Submitted answer payload.
        now_utc: Injectable UTC clock.

    Returns:
        Evaluation result and updated session counters.
    """
    lesson_session = _owned_session(session, user, session_id)
    _require_stats(user)
    assert user.stats is not None
    if apply_lazy_heart_regeneration(user.stats, now_utc):
        session.add(user.stats)
        session.flush()

    existing_request = get_attempt_by_request_id(session, lesson_session.id, request_id)
    lesson = get_lesson_with_exercises(session, lesson_session.lesson_id)
    if lesson is None:
        raise_api_error(status.HTTP_404_NOT_FOUND, "Lesson not found.", "LESSON_NOT_FOUND")
    exercises_by_id = {exercise.id: exercise for exercise in lesson.exercises}

    if existing_request is not None:
        exercise = exercises_by_id.get(existing_request.exercise_id)
        if exercise is None:
            raise_api_error(
                status.HTTP_400_BAD_REQUEST,
                "Exercise is not in this lesson.",
                "EXERCISE_NOT_IN_LESSON",
            )
        return _answer_response(lesson_session, existing_request, exercise, user)

    if lesson_session.status != "in_progress":
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "This session is no longer in progress.",
            "SESSION_NOT_IN_PROGRESS",
        )

    exercise = exercises_by_id.get(exercise_id)
    if exercise is None:
        raise_api_error(
            status.HTTP_400_BAD_REQUEST,
            "Exercise is not in this lesson.",
            "EXERCISE_NOT_IN_LESSON",
        )

    prior_exercise_attempt = get_attempt_by_exercise_id(session, lesson_session.id, exercise_id)
    if prior_exercise_attempt is not None:
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "This exercise was already answered in the session.",
            "EXERCISE_ALREADY_ANSWERED",
        )

    try:
        is_correct = evaluate_submitted_answer(exercise, answer)
    except InvalidSubmittedAnswer as exc:
        raise_api_error(status.HTTP_400_BAD_REQUEST, str(exc), "INVALID_ANSWER")

    attempt = ExerciseAttempt(
        session_id=lesson_session.id,
        exercise_id=exercise.id,
        request_id=request_id,
        submitted_answer_json=answer,
        is_correct=is_correct,
        answered_at=now_utc.astimezone(UTC),
    )
    session.add(attempt)

    if is_correct:
        lesson_session.correct_count += 1
    else:
        lesson_session.mistakes_count += 1
        previous_hearts = user.stats.hearts
        user.stats.hearts = max(0, user.stats.hearts - 1)
        if previous_hearts >= user.stats.max_hearts and user.stats.hearts < user.stats.max_hearts:
            user.stats.last_heart_regeneration_at = now_utc.astimezone(UTC)
        if user.stats.hearts == 0:
            lesson_session.status = "failed"

    lesson_session.current_exercise_index = min(
        len(lesson.exercises),
        lesson_session.current_exercise_index + 1,
    )

    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        replayed = get_attempt_by_request_id(session, session_id, request_id)
        lesson_session = _owned_session(session, user, session_id)
        if replayed is not None:
            replay_exercise = exercises_by_id.get(replayed.exercise_id, exercise)
            return _answer_response(lesson_session, replayed, replay_exercise, user)
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "This exercise was already answered in the session.",
            "EXERCISE_ALREADY_ANSWERED",
        )

    session.refresh(lesson_session)
    session.refresh(user.stats)
    session.refresh(attempt)
    return _answer_response(lesson_session, attempt, exercise, user)


def _apply_streak(user: User, today: date) -> None:
    """Update the UTC activity streak after a successful lesson completion.

    Args:
        user: Current learner with stats.
        today: UTC calendar date of this completion.
    """
    assert user.stats is not None
    last_activity = user.stats.last_activity_date
    if last_activity == today:
        pass
    elif last_activity == today - timedelta(days=1):
        user.stats.current_streak += 1
    else:
        user.stats.current_streak = 1
    user.stats.longest_streak = max(user.stats.longest_streak, user.stats.current_streak)
    user.stats.last_activity_date = today


def _upsert_skill_progress(
    session: Session,
    user: User,
    lesson: Lesson,
    now_utc: datetime,
    first_completion: bool,
) -> UserSkillProgress:
    """Update skill lesson counts after a completion without double-counting replays.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        lesson: Completed lesson.
        now_utc: Injectable UTC clock.
        first_completion: Whether this is the first clear of the lesson.

    Returns:
        The learner's skill progress row.
    """
    active_lessons = list_active_lessons_for_skill(session, lesson.skill_id)
    completed_ids = list_completed_lesson_ids(session, user.id)
    completed_count = sum(1 for item in active_lessons if item.id in completed_ids)
    is_completed = bool(active_lessons) and completed_count == len(active_lessons)

    progress = session.scalars(
        select(UserSkillProgress).where(
            UserSkillProgress.user_id == user.id,
            UserSkillProgress.skill_id == lesson.skill_id,
        )
    ).first()
    if progress is None:
        progress = UserSkillProgress(
            user_id=user.id,
            skill_id=lesson.skill_id,
            completed_lessons=completed_count,
            total_lessons=len(active_lessons),
            crowns=CROWN_COMPLETED if is_completed else 0,
            is_completed=is_completed,
            updated_at=now_utc.astimezone(UTC),
        )
        session.add(progress)
    else:
        if first_completion:
            progress.completed_lessons = completed_count
        progress.total_lessons = len(active_lessons)
        progress.is_completed = is_completed
        progress.crowns = CROWN_COMPLETED if is_completed else progress.crowns
        progress.updated_at = now_utc.astimezone(UTC)
        session.add(progress)
    return progress


def _completion_payload(
    session: Session,
    lesson_session: LessonSession,
    lesson: Lesson,
    user: User,
    now_utc: datetime,
    is_replay: bool,
) -> CompleteSessionResponse:
    """Build the completion summary from stored XP and current progress.

    Args:
        session: Open SQLAlchemy session.
        lesson_session: Completed session.
        lesson: Lesson that was completed.
        user: Current learner.
        now_utc: Injectable UTC clock.
        is_replay: Whether the lesson had already been completed before this session.

    Returns:
        Completion response for the frontend modal.
    """
    total = max(1, lesson_session.correct_count + lesson_session.mistakes_count)
    accuracy = int(round((lesson_session.correct_count / total) * ACCURACY_PERCENT_SCALE))
    stats = build_learner_stats(session, user, now_utc)
    progress_row = session.scalars(
        select(UserSkillProgress).where(
            UserSkillProgress.user_id == user.id,
            UserSkillProgress.skill_id == lesson.skill_id,
        )
    ).first()
    if progress_row is None:
        completed_ids = list_completed_lesson_ids(session, user.id)
        active_lessons = list_active_lessons_for_skill(session, lesson.skill_id)
        completed_count = sum(1 for item in active_lessons if item.id in completed_ids)
        skill_progress = SkillProgressItem(
            skill_id=lesson.skill_id,
            skill_code=lesson.skill.code,
            completed_lessons=completed_count,
            total_lessons=len(active_lessons),
            crowns=CROWN_COMPLETED if completed_count == len(active_lessons) else 0,
            is_completed=bool(active_lessons) and completed_count == len(active_lessons),
        )
    else:
        skill_progress = SkillProgressItem(
            skill_id=progress_row.skill_id,
            skill_code=lesson.skill.code,
            completed_lessons=progress_row.completed_lessons,
            total_lessons=progress_row.total_lessons,
            crowns=progress_row.crowns,
            is_completed=progress_row.is_completed,
        )
    return CompleteSessionResponse(
        session_status="completed",
        xp_awarded=lesson_session.xp_awarded,
        is_replay=is_replay,
        accuracy_percent=accuracy,
        stats=stats,
        skill_progress=skill_progress,
    )


def _is_replay_completion(session: Session, user: User, lesson_session: LessonSession) -> bool:
    """A replay is a completion whose lesson was first cleared before this session started.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        lesson_session: Session being summarized.

    Returns:
        Whether XP should be treated as a replay award.
    """
    completion = session.scalars(
        select(UserLessonCompletion).where(
            UserLessonCompletion.user_id == user.id,
            UserLessonCompletion.lesson_id == lesson_session.lesson_id,
        )
    ).first()
    if completion is None:
        return False
    first_completed_at = completion.first_completed_at
    started_at = lesson_session.started_at
    if first_completed_at.tzinfo is None and started_at.tzinfo is not None:
        first_completed_at = first_completed_at.replace(tzinfo=started_at.tzinfo)
    if started_at.tzinfo is None and first_completed_at.tzinfo is not None:
        started_at = started_at.replace(tzinfo=first_completed_at.tzinfo)
    return first_completed_at < started_at


def complete_session(
    session: Session,
    user: User,
    session_id: int,
    now_utc: datetime,
) -> CompleteSessionResponse:
    """Award XP once after verifying every lesson exercise has an attempt.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        session_id: Session primary key.
        now_utc: Injectable UTC clock.

    Returns:
        Completion summary. Repeat calls return the stored payload without extra XP.
    """
    lesson_session = _owned_session(session, user, session_id)
    lesson = get_lesson_with_exercises(session, lesson_session.lesson_id)
    if lesson is None:
        raise_api_error(status.HTTP_404_NOT_FOUND, "Lesson not found.", "LESSON_NOT_FOUND")
    _require_stats(user)
    assert user.stats is not None

    if lesson_session.status == "completed":
        return _completion_payload(
            session,
            lesson_session,
            lesson,
            user,
            now_utc,
            _is_replay_completion(session, user, lesson_session),
        )

    if lesson_session.status in {"failed", "abandoned"}:
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "This session cannot be completed.",
            "SESSION_NOT_COMPLETABLE",
        )

    answered_ids = {attempt.exercise_id for attempt in lesson_session.attempts}
    required_ids = {exercise.id for exercise in lesson.exercises}
    if not required_ids or not required_ids.issubset(answered_ids):
        raise_api_error(
            status.HTTP_400_BAD_REQUEST,
            "All exercises must be answered before completing the lesson.",
            "SESSION_INCOMPLETE",
        )

    result = session.execute(
        update(LessonSession)
        .where(LessonSession.id == lesson_session.id, LessonSession.status == "in_progress")
        .values(status="completed", completed_at=now_utc.astimezone(UTC))
    )
    if result.rowcount == 0:
        session.refresh(lesson_session)
        if lesson_session.status == "completed":
            return _completion_payload(
                session,
                lesson_session,
                lesson,
                user,
                now_utc,
                _is_replay_completion(session, user, lesson_session),
            )
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "This session cannot be completed.",
            "SESSION_NOT_COMPLETABLE",
        )

    session.refresh(lesson_session)
    existing_completion = session.scalars(
        select(UserLessonCompletion).where(
            UserLessonCompletion.user_id == user.id,
            UserLessonCompletion.lesson_id == lesson.id,
        )
    ).first()
    is_replay = existing_completion is not None
    xp_awarded = REPLAY_XP_REWARD if is_replay else lesson.xp_reward
    lesson_session.xp_awarded = xp_awarded
    user.stats.total_xp += xp_awarded

    if existing_completion is None:
        session.add(
            UserLessonCompletion(
                user_id=user.id,
                lesson_id=lesson.id,
                first_completed_at=now_utc.astimezone(UTC),
                completions_count=1,
            )
        )
    else:
        existing_completion.completions_count += 1
        session.add(existing_completion)

    session.flush()
    _upsert_skill_progress(session, user, lesson, now_utc, first_completion=not is_replay)

    today = now_utc.date()
    activity = get_daily_activity(session, user.id, today)
    if activity is None:
        session.add(DailyActivity(user_id=user.id, activity_date=today, xp_earned=xp_awarded))
    else:
        activity.xp_earned += xp_awarded
        session.add(activity)

    _apply_streak(user, today)
    session.add(user.stats)
    session.add(lesson_session)
    session.commit()
    session.refresh(lesson_session)
    session.refresh(user)
    return _completion_payload(session, lesson_session, lesson, user, now_utc, is_replay)


def abandon_session(session: Session, user: User, session_id: int) -> AbandonSessionResponse:
    """Mark an in-progress session abandoned. Hearts already lost stay lost.

    Args:
        session: Open SQLAlchemy session.
        user: Current learner.
        session_id: Session primary key.

    Returns:
        Abandoned status payload.
    """
    lesson_session = _owned_session(session, user, session_id)
    if lesson_session.status == "abandoned":
        return AbandonSessionResponse(session_id=lesson_session.id, session_status="abandoned")
    if lesson_session.status != "in_progress":
        raise_api_error(
            status.HTTP_409_CONFLICT,
            "Only an in-progress session can be abandoned.",
            "SESSION_NOT_IN_PROGRESS",
        )
    lesson_session.status = "abandoned"
    session.add(lesson_session)
    session.commit()
    return AbandonSessionResponse(session_id=lesson_session.id, session_status="abandoned")
