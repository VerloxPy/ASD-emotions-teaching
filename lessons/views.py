import json
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from accounts.utils import child_required
from progress.models import Attempt

from . import plan as lesson_plan
from .models import Emotion, Exercise, Level, ReadingLine
from .selection import (
    AttemptInfo, ExerciseInfo, emotion_mastery, pick_exercises, weak_exercises,
)
from .validators import SHOW_EMOTIONS

SESSION_SIZE = 5  # скільки вправ у одному занятті

# Які шаблони показують які типи вправ. Новий тип = новий рядок + новий шаблон.
EXERCISE_TEMPLATES = {
    Exercise.Type.FACE_TO_EMOTION: "lessons/exercises/face.html",
    Exercise.Type.SITUATION: "lessons/exercises/situation.html",
    Exercise.Type.PHRASE: "lessons/exercises/phrase.html",
    Exercise.Type.MATCH: "lessons/exercises/match.html",
    Exercise.Type.SCALE: "lessons/exercises/scale.html",
    Exercise.Type.NOVEL: "lessons/exercises/novel.html",
    Exercise.Type.READ_ALOUD: "lessons/exercises/read_aloud.html",
    Exercise.Type.SHOW_EMOTION: "lessons/exercises/show.html",
}

SUPPORTED_TYPES = list(EXERCISE_TEMPLATES)

MASTERY_LABELS = ["Ще не пробували.", "починаємо.", "виходить.", "добре знаємо."]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]


# ---------- допоміжне ----------

def _load_history(child):
    exercises = Exercise.objects.filter(type__in=SUPPORTED_TYPES).select_related("level")
    # Вправу на читання без жодного речення в заняття не беремо.
    with_lines = set(ReadingLine.objects.values_list("exercise_id", flat=True))
    infos = [
        ExerciseInfo(e.id, e.level.order, e.order, e.emotion_id)
        for e in exercises
        if e.type != Exercise.Type.READ_ALOUD or e.id in with_lines
    ]
    rows = Attempt.objects.filter(child=child).values_list("exercise_id", "is_correct", "created_at")
    attempts = [AttemptInfo(*row) for row in rows]
    return infos, attempts


def _emotion_rows(infos, attempts):
    mastery = emotion_mastery(infos, attempts)
    emotion_of = {e.id: e.emotion_id for e in infos}
    counts = {}
    for attempt in attempts:
        emotion_id = emotion_of.get(attempt.exercise_id)
        if emotion_id is not None:
            counts[emotion_id] = counts.get(emotion_id, 0) + 1

    rows = []
    for emotion in Emotion.objects.order_by("id"):
        level = mastery.get(emotion.id, 0)
        rows.append({
            "emotion": emotion,
            "color": emotion.display_color,
            "dots": [i < level for i in range(3)],
            "label": MASTERY_LABELS[level],
            "attempts": counts.get(emotion.id, 0),
        })
    return rows


def _next_context(plan, exercise):
    in_session = bool(plan) and exercise.id in plan["ids"]
    if in_session:
        next_id = lesson_plan.next_id(plan, exercise.id)
        next_exercise = Exercise.objects.filter(id=next_id).first() if next_id else None
    else:
        next_exercise = Exercise.objects.filter(
            level=exercise.level, order__gt=exercise.order
        ).first()
    return {"next_exercise": next_exercise, "in_session": in_session}


def _with_step_header(response, plan, exercise_id):
    index = lesson_plan.step_index(plan, exercise_id)
    if index is not None:
        response["X-Step-Index"] = str(index)
    return response


# ---------- головна й заняття ----------

@login_required
@child_required
def home(request):
    child = request.child
    plan = lesson_plan.get(request, child)
    resume_id = lesson_plan.first_undone(plan) if plan else None

    infos, attempts = _load_history(child)
    emotions = _emotion_rows(infos, attempts)

    return render(request, "lessons/home.html", {
        "child": child,
        "resume_id": resume_id,
        "session_size": SESSION_SIZE,
        "emotions": emotions,
    })


@login_required
@child_required
@require_POST
def session_start(request):
    infos, attempts = _load_history(request.child)
    ids = pick_exercises(infos, attempts, n=SESSION_SIZE, now=timezone.now())
    if not ids:
        messages.info(request, "Вправ поки немає. Їх можна додати в адмінці.")
        return redirect("lessons:home")
    lesson_plan.start(request, request.child, ids)
    return redirect("lessons:exercise_detail", id=ids[0])


@login_required
@child_required
def session_resume(request):
    plan = lesson_plan.get(request, request.child)
    next_id = lesson_plan.first_undone(plan) if plan else None
    if next_id:
        return redirect("lessons:exercise_detail", id=next_id)
    return redirect("lessons:home")


@login_required
@child_required
def session_done(request):
    plan = lesson_plan.get(request, request.child)
    if not plan:
        return redirect("lessons:home")
    unfinished = lesson_plan.first_undone(plan)
    if unfinished:
        return redirect("lessons:exercise_detail", id=unfinished)

    started = datetime.fromisoformat(plan["started"])
    attempts = Attempt.objects.filter(
        child=request.child, exercise_id__in=plan["ids"], created_at__gte=started
    ).order_by("created_at")
    first_results = {}
    for attempt in attempts:
        first_results.setdefault(attempt.exercise_id, attempt.is_correct)

    return render(request, "lessons/session_done.html", {
        "child": request.child,
        "total": len(plan["ids"]),
        "first_try": sum(1 for ok in first_results.values() if ok),
    })


# ---------- перелік усіх вправ і статистика ----------

@login_required
@child_required
def level_list(request):
    levels = list(Level.objects.prefetch_related(
        Prefetch(
            "exercises",
            queryset=Exercise.objects.filter(type__in=SUPPORTED_TYPES).select_related("emotion"),
        )
    ))

    summary = {}
    rows = Attempt.objects.filter(child=request.child).order_by("created_at")
    for exercise_id, is_correct, created_at in rows.values_list(
        "exercise_id", "is_correct", "created_at"
    ):
        item = summary.setdefault(exercise_id, {"attempts": 0, "correct": 0})
        item["attempts"] += 1
        item["correct"] += 1 if is_correct else 0
        item["last_at"] = created_at

    for level in levels:
        for exercise in level.exercises.all():
            item = summary.get(exercise.id, {})
            exercise.attempts_count = item.get("attempts", 0)
            exercise.correct_count = item.get("correct", 0)
            exercise.last_at = item.get("last_at")

    return render(request, "lessons/level_list.html", {"levels": levels})


@login_required
@child_required
def stats(request):
    child = request.child
    infos, attempts = _load_history(child)
    known = {e.id for e in infos}

    total_attempts = len(attempts)
    correct = sum(1 for a in attempts if a.is_correct)
    tried = len({a.exercise_id for a in attempts if a.exercise_id in known})


    today = timezone.localdate()
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    counts = dict.fromkeys(days, 0)
    for attempt in attempts:
        day = timezone.localtime(attempt.created_at).date()
        if day in counts:
            counts[day] += 1
    peak = max(counts.values()) or 1
    week = [
        {
            "label": WEEKDAYS[day.weekday()],
            "count": counts[day],
            "height": max(10, round(100 * counts[day] / peak)) if counts[day] else 0,
            "today": day == today,
        }
        for day in days
    ]

    weak_ids = weak_exercises(infos, attempts, limit=3)
    by_id = {
        e.id: e
        for e in Exercise.objects.filter(id__in=weak_ids).select_related("level", "emotion")
    }

    return render(request, "lessons/stats.html", {
        "child": child,
        "total_attempts": total_attempts,
        "tried": tried,
        "total_exercises": len(infos),
        "percent_ok": round(100 * correct / total_attempts) if total_attempts else 0,
        "week": week,
        "emotions": _emotion_rows(infos, attempts),
        "weak": [by_id[i] for i in weak_ids if i in by_id],
    })


# ----------------------------------------------- вправи ----------

@login_required
@child_required
def exercise_detail(request, id):
    exercise = get_object_or_404(Exercise, id=id)
    template = EXERCISE_TEMPLATES.get(exercise.type, "lessons/exercises/unsupported.html")
    plan = lesson_plan.get(request, request.child)
    context = {
        "exercise": exercise,
        "progress": lesson_plan.progress(plan, exercise.id) if plan else None,
    }
    if exercise.type == Exercise.Type.NOVEL:
        context["novel_url"] = f"{settings.MEDIA_URL}{exercise.data.get('build', '')}"
    if exercise.type == Exercise.Type.READ_ALOUD:
        context["lines"] = list(exercise.lines.select_related("emotion"))
        context["show_text"] = request.child.can_read
    if exercise.type == Exercise.Type.SHOW_EMOTION:
        target = exercise.data.get("target", "happy")
        context["target_key"] = target
        context["target_name"] = SHOW_EMOTIONS.get(target, {}).get("name", "")
        context["target_emoji"] = SHOW_EMOTIONS.get(target, {}).get("emoji", "🙂")
        context["show_map"] = SHOW_EMOTIONS
    return render(request, template, context)


@login_required
@child_required
@require_POST
def exercise_answer(request, id):
    exercise = get_object_or_404(
        Exercise, id=id, type__in=[Exercise.Type.FACE_TO_EMOTION, Exercise.Type.SITUATION]
    )
    chosen = request.POST.get("choice")

    if chosen not in exercise.data.get("options", []):
        return HttpResponseBadRequest("Невідомий варіант відповіді")

    correct = exercise.data.get("correct")
    is_correct = chosen == correct

    Attempt.objects.create(
        child=request.child, exercise=exercise,
        answer={"chosen": chosen}, is_correct=is_correct,
    )
    plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/feedback.html", {
        "is_correct": is_correct,
        "correct": correct,
        "explanation": exercise.data.get("explanation", ""),
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id)


@login_required
@child_required
@require_POST
def novel_result(request, id):
    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.NOVEL)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Некоректні дані")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Некоректні дані")

    fits = payload.get("fits") is True

    Attempt.objects.create(
        child=request.child, exercise=exercise, answer=payload, is_correct=fits,
    )

    plan = lesson_plan.get(request, request.child)
    if fits:
        plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/novel_feedback.html", {
        "fits": fits,
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id) if fits else response


@login_required
@child_required
@require_POST
def reading_result(request, id):

    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.READ_ALOUD)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Некоректні дані")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Некоректні дані")

    def count(key):
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
            return None
        return value

    lines_done, replays, recorded = count("lines_done"), count("replays"), count("recorded")
    if None in (lines_done, replays, recorded):
        return HttpResponseBadRequest("Некоректні дані")

    total = exercise.lines.count()
    lines_done = min(lines_done, total)


    Attempt.objects.create(
        child=request.child, exercise=exercise,
        answer={"lines_done": lines_done, "replays": replays, "recorded": recorded},
        is_correct=True,
    )
    plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/reading_feedback.html", {
        "lines_done": lines_done,
        "total": total,
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id)


def _choice_index(request, size):
    try:
        index = int(request.POST.get("choice", ""))
    except ValueError:
        return None
    return index if 0 <= index < size else None


@login_required
@child_required
@require_POST
def phrase_answer(request, id):

    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.PHRASE)
    options = exercise.data.get("options", [])
    index = _choice_index(request, len(options))
    if index is None:
        return HttpResponseBadRequest("Невідомий варіант відповіді")
    option = options[index]
    fits = option.get("fits") is True

    Attempt.objects.create(
        child=request.child, exercise=exercise, answer={"chosen": index}, is_correct=fits,
    )
    plan = lesson_plan.get(request, request.child)
    if fits:
        plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/phrase_feedback.html", {
        "fits": fits,
        "feedback": option.get("feedback", ""),
        **_next_context(plan, exercise),
    })
    response["X-Fits"] = "1" if fits else "0"
    response["X-Choice"] = str(index)
    return _with_step_header(response, plan, exercise.id) if fits else response


@login_required
@child_required
@require_POST
def scale_answer(request, id):
    """«Шкала сили емоції»: дитина обирає значення від 1 до кількості підписів."""
    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.SCALE)
    labels = exercise.data.get("labels", [])
    index = _choice_index(request, len(labels))
    if index is None:
        return HttpResponseBadRequest("Невідомий варіант відповіді")
    value = index + 1
    correct = exercise.data.get("correct", [])
    is_correct = value in correct

    Attempt.objects.create(
        child=request.child, exercise=exercise, answer={"chosen": value}, is_correct=is_correct,
    )
    plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/scale_feedback.html", {
        "is_correct": is_correct,
        "typical": " або ".join(f"«{labels[v - 1]}»" for v in correct if 1 <= v <= len(labels)),
        "explanation": exercise.data.get("explanation", ""),
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id)


@login_required
@child_required
@require_POST
def match_result(request, id):
    """«Знайди пару»: пари перевіряються в браузері, на сервер надходять лише підсумки."""
    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.MATCH)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Некоректні дані")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Некоректні дані")

    total = len(exercise.data.get("pairs", []))
    pairs, mistakes = payload.get("pairs"), payload.get("mistakes")
    for value in (pairs, mistakes):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
            return HttpResponseBadRequest("Некоректні дані")
    if pairs != total:
        return HttpResponseBadRequest("Некоректні дані")

    Attempt.objects.create(
        child=request.child, exercise=exercise,
        answer={"pairs": pairs, "mistakes": mistakes}, is_correct=mistakes == 0,
    )
    plan = lesson_plan.mark_done(request, request.child, exercise.id)

    response = render(request, "lessons/partials/match_feedback.html", {
        "mistakes": mistakes,
        "explanation": exercise.data.get("explanation", ""),
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id)

@login_required
@child_required
@require_POST
def show_result(request, id):
    """«Покажи емоцію»: розпізнавання відбувається в браузері, відео на сервер не йде."""
    exercise = get_object_or_404(Exercise, id=id, type=Exercise.Type.SHOW_EMOTION)
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponseBadRequest("Некоректні дані")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("Некоректні дані")

    skipped = payload.get("skipped") is True
    Attempt.objects.create(
        child=request.child, exercise=exercise,
        answer={"skipped": skipped}, is_correct=not skipped,
    )
    plan = lesson_plan.mark_done(request, request.child, exercise.id)

    target = exercise.data.get("target", "happy")
    response = render(request, "lessons/partials/show_feedback.html", {
        "skipped": skipped,
        "emotion_name": SHOW_EMOTIONS.get(target, {}).get("name", ""),
        "explanation": exercise.data.get("explanation", ""),
        **_next_context(plan, exercise),
    })
    return _with_step_header(response, plan, exercise.id)


@login_required
def centers_map(request):
    """Мапа центрів для дітей з аутизмом. Пошук виконується в браузері через Google Places."""
    return render(request, "lessons/map.html", {
        "maps_key": settings.GOOGLE_MAPS_API_KEY,
        "map_id": settings.GOOGLE_MAPS_MAP_ID,
    })