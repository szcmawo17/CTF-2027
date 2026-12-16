"""Read-only competition summaries built from the game and checker journals."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from .checker_jobs import MAX_ATTEMPTS
from .checker_metrics import queue_metrics
from .investigations import SCENARIOS
from .models import CheckerJob, CheckerRun, ScoreEvent, TeamService
from .roster_services import round_setup_issue
from .services import setup_editable
from .standings import ranked_scoreboard


CHECKER_REASONS = {
    "classic_image": "Образ не подтвердил игровую запись. Для нового турнира нужна актуальная сборка.",
    "memo": "Не удалось сохранить или прочитать запись блокнота", "manifest": "Файл не прошёл сверку с манифестом",
    "comparison": "Неверные характеристики комплекта",
    "public_list": "Список или ссылка недоступны", "public_detail": "Карточка недоступна или содержимое неверно",
    "checker": "Внутренняя ошибка checker", "unreachable": "Соединение отклонено",
    "identity": "Экземпляр не подтвердил подлинность", "timeout": "Истекло время проверки",
    "transport": "Ошибка связи", "endpoint": "Изменился экземпляр", "secret": "Недоступен ключ проверки",
    "expired": "Истёк общий срок задания", "lease_exhausted": "Исчерпаны попытки после истечения аренды",
    "worker_exit": "Дочерний процесс проверки завершился досрочно", "put_failed": "Установка не подтверждена",
}

OPERATIONS = {"put_flag": "Установка", "get_flag": "Сохранность", "check_service": "Доступность"}
JOB_STATES = {"pending": "Ожидает", "running": "В работе", "done": "Обработано", "expired": "Истекло"}
INSTANCE_STATES = {
    "created": "Создан", "running": "Запущен", "stopped": "Остановлен", "missing": "Отсутствует",
    "paused": "Приостановлен", "restarting": "Перезапускается", "dead": "Аварийно остановлен",
    "exited": "Завершил работу", "removing": "Удаляется",
    "review": "Нужна сверка с Docker", "removed": "Удалён",
}


@dataclass(frozen=True)
class TimelineEvent:
    when: datetime
    category: str
    description: str
    subject: str


def recent_events(competition, limit=20):
    events = []
    attempts = competition.launch_attempts.only("started_at", "finished_at", "state").order_by("-started_at", "pk")
    for attempt in attempts[:limit]:
        events.append(TimelineEvent(attempt.started_at, "Запуск", "Начата подготовка соревнования", competition.name))
        if attempt.finished_at:
            events.append(TimelineEvent(attempt.finished_at, "Запуск", attempt.get_state_display(), competition.name))
    for game_round in competition.rounds.order_by("-number")[:limit]:
        events.append(TimelineEvent(game_round.started_at, "Раунд", f"Открыт раунд {game_round.number}", competition.name))
        if game_round.finished_at:
            events.append(TimelineEvent(game_round.finished_at, "Раунд", f"Завершён раунд {game_round.number}", competition.name))
    scores = ScoreEvent.objects.filter(participation__competition=competition).select_related(
        "participation__team", "flag__round", "flag__team_service__participation__team",
    ).order_by("-created_at", "-pk")
    for event in scores[:limit]:
        subject = event.participation.team.name
        if event.kind == "attack" and event.flag.case_type:
            case = SCENARIOS.get(event.flag.case_type)
            title = case.title if case else event.flag.case_type
            owner = event.flag.team_service.participation.team.name
            subject += f" → {owner} · {title} · раунд {event.flag.round.number}"
        events.append(TimelineEvent(event.created_at, "Очки", f"{event.get_kind_display()} +{event.points}", subject))
    # Each job contributes its latest recorded state. Intermediate transitions
    # aren't separate records, so the timeline doesn't reconstruct them.
    jobs = CheckerJob.objects.filter(flag__round__competition=competition).annotate(
        changed_at=Coalesce("finished_at", "started_at", "created_at"),
    ).order_by("-changed_at", "pk").values(
        "changed_at", "operation", "state", "result", "flag__team_service__service__name",
        "flag__round__number", "flag__team_service__participation__team__name",
    )
    for job in jobs[:limit]:
        description = (f"Раунд {job['flag__round__number']} · {job['flag__team_service__service__name']} · "
                       f"{OPERATIONS[job['operation']]} · {JOB_STATES[job['state']]}")
        if job["result"]:
            description += f" · {job['result']}"
        events.append(TimelineEvent(job["changed_at"], "Проверка", description,
                                    job["flag__team_service__participation__team__name"]))
    return sorted(events, key=lambda event: event.when, reverse=True)[:limit]


def recovery_queue(jobs, now):
    """Show unsettled deadlines and attempts even outside the recent journal."""
    active = jobs.filter(state__in=("running", "pending")).filter(
        Q(attempts__gt=0) | Q(deadline__lte=now)
    ).order_by("deadline", "lease_until", "created_at", "pk")
    rows = list(active.values(
        "flag__team_service__participation__team__name", "flag__team_service__service__name",
        "operation", "attempts", "state", "lease_until", "deadline",
    )[:31])
    for row in rows[:30]:
        row["operation_label"] = OPERATIONS[row["operation"]]
        if row["deadline"] <= now:
            label = "Срок задания истёк. Worker зафиксирует ошибку."
        elif row["state"] == "pending":
            label = "В очереди на повтор."
        elif row["lease_until"] > now:
            label = "Задание закреплено за worker."
        elif row["attempts"] >= MAX_ATTEMPTS:
            label = "Аренда истекла. Попытки исчерпаны."
        else:
            label = "Аренда истекла. Worker может повторить задание."
        row["recovery_label"] = label
    return rows[:30], len(rows) > 30


def competition_overview(competition):
    game_round = competition.rounds.first()
    team_count = competition.participations.filter(is_active=True).count()
    selected_services = list(competition.services.order_by("name", "pk").values_list("name", flat=True))
    services = TeamService.objects.filter(participation__competition=competition).values(
        "pk", "participation__team__name", "service__name", "status",
    ).order_by("participation__team__name", "service__name", "pk")
    checks = CheckerRun.objects.filter(flag__round=game_round).values(
        "flag__team_service_id", "put_status", "get_status", "service_status",
    )
    checks_by_service = {check["flag__team_service_id"]: check for check in checks}
    service_rows = []
    for service in services:
        service["status_label"] = INSTANCE_STATES.get(service["status"], service["status"])
        service_rows.append((service, checks_by_service.get(service["pk"])))
    jobs = CheckerJob.objects.filter(flag__round=game_round)
    queue = jobs.aggregate(
        done=Count("pk", filter=Q(state="done")), pending=Count("pk", filter=Q(state="pending")),
        running=Count("pk", filter=Q(state="running")), expired=Count("pk", filter=Q(state="expired")),
    )
    log = list(jobs.order_by("-created_at", "pk").values(
        "created_at", "finished_at", "flag__team_service__participation__team__name",
        "flag__team_service__service__name", "operation", "state", "result", "error_code", "attempts",
    )[:30])
    for job in log:
        job["reason"] = CHECKER_REASONS.get(job["error_code"], "Проверка не завершилась штатно" if job["error_code"] else "")
        job["operation_label"] = OPERATIONS[job["operation"]]
        job["state_label"] = JOB_STATES[job["state"]]
    recovering, more_recovering = recovery_queue(jobs, timezone.now())
    return {
        "competition": competition, "game_round": game_round, "service_rows": service_rows,
        "team_count": team_count, "service_count": len(selected_services), "selected_services": selected_services,
        "setup_editable": setup_editable(competition),
        "start_issue": round_setup_issue(competition, team_count, len(selected_services)),
        "queue": queue, "queue_total": sum(queue.values()),
        "timings": queue_metrics(jobs) if game_round and game_round.checker_backend == "http" else {},
        "overdue": jobs.filter(state__in=("running", "pending"), deadline__lte=timezone.now()).count(),
        "jobs": log, "events": recent_events(competition),
        "recovering": recovering, "more_recovering": more_recovering, "max_attempts": MAX_ATTEMPTS,
    }


def results_status(competition):
    if competition.status == "finished" and not competition.rounds.exclude(state="finished").exists():
        return "Итоговые"
    return "Предварительные"


def check_summary(competition):
    fields = {"put_status": "Установка", "get_status": "Сохранность", "service_status": "Доступность"}
    counts = {field: Counter() for field in fields}
    # Group in the database, including the blank result for unfinished checks.
    groups = CheckerRun.objects.filter(flag__round__competition=competition).values(*fields).annotate(n=Count("pk"))
    for group in groups:
        for field in fields:
            counts[field][group[field]] += group["n"]
    return [
        (label, [counts[field][status] for status in ("OK", "DOWN", "MUMBLE", "ERROR", "")])
        for field, label in fields.items() if counts[field]
    ]


def competition_report(competition):
    return {
        "competition": competition,
        "rows": ranked_scoreboard(competition),
        "results_status": results_status(competition),
        "finished_rounds": competition.rounds.filter(state="finished").count(),
        "check_summary": check_summary(competition),
        "generated_at": timezone.now(),
    }
