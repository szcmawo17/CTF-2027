"""Read-only projections for one competition's organizer page."""
from django.db.models import Count, Q

from .models import CheckerJob, CheckerRun, ScoreEvent, TeamService


def recent_events(competition, limit=20):
    events = []
    for attempt in competition.launch_attempts.order_by("-started_at")[:limit]:
        events.append((attempt.started_at, "Начата подготовка соревнования"))
        if attempt.finished_at:
            events.append((attempt.finished_at, f"Запуск · {attempt.get_state_display()}"))
    for game_round in competition.rounds.order_by("-number")[:limit]:
        events.append((game_round.started_at, f"Открыт раунд {game_round.number}"))
        if game_round.finished_at:
            events.append((game_round.finished_at, f"Завершён раунд {game_round.number}"))
    scores = ScoreEvent.objects.filter(participation__competition=competition).select_related(
        "participation__team",
    ).order_by("-created_at", "-pk")
    for event in scores[:limit]:
        events.append((event.created_at, f"{event.participation.team.name} · {event.get_kind_display()} +{event.points}"))
    return sorted(events, key=lambda event: event[0], reverse=True)[:limit]


def competition_overview(competition):
    game_round = competition.rounds.first()
    services = TeamService.objects.filter(participation__competition=competition).values(
        "pk", "participation__team__name", "service__name", "status",
    ).order_by("participation__team__name", "service__name", "pk")
    checks = CheckerRun.objects.filter(flag__round=game_round).values(
        "flag__team_service_id", "put_status", "get_status", "service_status",
    )
    checks_by_service = {check["flag__team_service_id"]: check for check in checks}
    service_rows = [(service, checks_by_service.get(service["pk"])) for service in services]
    jobs = CheckerJob.objects.filter(flag__round=game_round)
    queue = jobs.aggregate(
        done=Count("pk", filter=Q(state="done")), pending=Count("pk", filter=Q(state="pending")),
        running=Count("pk", filter=Q(state="running")), expired=Count("pk", filter=Q(state="expired")),
    )
    log = jobs.order_by("-created_at", "pk").values(
        "created_at", "finished_at", "flag__team_service__participation__team__name",
        "flag__team_service__service__name", "operation", "state", "result",
    )[:30]
    return {
        "competition": competition, "game_round": game_round, "service_rows": service_rows,
        "team_count": competition.participations.filter(is_active=True).count(),
        "service_count": competition.services.count(), "queue": queue,
        "jobs": log, "events": recent_events(competition),
    }
