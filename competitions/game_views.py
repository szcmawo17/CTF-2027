from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from .game_services import finish_round, open_round, player_for, submit_flag
from .defense_services import apply_defense
from .models import CheckerRun, Competition, DefenseAction, ProcessHeartbeat, Round, Service
from .organizer import competition_overview
from .services import is_organizer, require_organizer
from .standings import ranked_scoreboard
from .views import game_navigation


@login_required
@require_GET
def organizer_overview(request, competition_id):
    require_organizer(request.user)
    from .managed_instances import docker_summary
    from .scheduler import recent_processes
    with transaction.atomic():
        competition = get_object_or_404(Competition, pk=competition_id)
        context = competition_overview(competition)
        context["processes"] = recent_processes()
        context["seen"] = dict(ProcessHeartbeat.objects.values_list("name", "seen_at"))
    context["inspect_engine"] = getattr(settings, "MANAGED_ACCESS", False) or request.GET.get("inspect") == "1"
    if context["inspect_engine"]:
        context["engine"] = docker_summary(competition)
    context["snapshot_time"] = timezone.now()
    return render(request, "competitions/organizer.html", context)


@login_required
@require_GET
def game_detail(request, competition_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    organizer = is_organizer(request.user)
    try:
        player = player_for(competition, request.user)
    except PermissionDenied:
        if not organizer:
            raise
        player = None
    game_round = competition.rounds.first()
    own_results = CheckerRun.objects.none()
    if player and game_round:
        own_results = CheckerRun.objects.filter(
            flag__round=game_round, flag__team_service__participation=player.participation,
        ).values("flag__team_service__service__name", "put_status", "get_status", "service_status")
    endpoints = ()
    defendable = ()
    history = ()
    past_results = ()
    points = None
    if player:
        points = next((row for row in ranked_scoreboard(competition) if row["team"].pk == player.participation.team_id), None)
        past_results = CheckerRun.objects.filter(flag__team_service__participation=player.participation,
            flag__round__state="finished").order_by("-flag__round__number", "flag__team_service_id").values(
                "flag__round__number", "flag__team_service__service__name", "put_status", "get_status", "service_status")[:30]
        history = DefenseAction.objects.filter(endpoint__team_service__participation=player.participation
            ).select_related("endpoint__team_service__service", "captain__user").order_by("-pk")[:20]
        if competition.status == "running":
            endpoints = player.participation.services.filter(
                service__runtime__in=Service.HTTP_RUNTIMES, status="running", host_port__range=(1024, 65535),
                checker_endpoint__port=F("host_port"), checker_endpoint__container_id=F("container_id"),
            ).exclude(container_id="").values("pk", "service__name", "host_port").order_by("service__name", "pk")
        if player.role == "captain" and competition.status == "running":
            confirmed = DefenseAction.objects.filter(endpoint__team_service=OuterRef("pk"),
                instance_id=OuterRef("checker_endpoint__instance_id"), state="confirmed")
            defendable = player.participation.services.filter(
                service__runtime__in=Service.HTTP_RUNTIMES, status="running", checker_endpoint__port__isnull=False,
            ).filter(~Exists(confirmed)).select_related("service")
    return render(request, "competitions/game.html", {
        "competition": competition, "game_round": game_round, "organizer": organizer,
        "player": player, "own_results": own_results,
        "managed_access": getattr(settings, "MANAGED_ACCESS", False),
        "points": points, "past_results": past_results, "server_time": timezone.now(),
        "endpoints": endpoints, "defendable": defendable, "defense_history": history,
        "next_number": game_round.number + 1 if game_round else 1,
        "submissions_open": (
            competition.status == "running" and game_round is not None
            and game_round.state == "open" and timezone.now() < game_round.expires_at
        ),
        "captures": player.captures.order_by("-created_at")[:20] if player else [],
    })


@login_required
@require_POST
def game_apply_defense(request, competition_id, service_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    try:
        apply_defense(competition.pk, service_id, request.user)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, "Экземпляр подтвердил применение защиты.")
    return redirect("game_detail", competition_id=competition.pk)


@login_required
@require_POST
def game_open_round(request, competition_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    try:
        try:
            number = int(request.POST.get("number", ""))
        except (ValueError, TypeError):
            raise ValidationError("Неверный номер раунда.") from None
        result = open_round(competition, request.user, number=number, backend=request.POST.get("backend", "mock"))
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, "Открыт раунд на 5 минут." if result.checker_backend == "mock" else "HTTP-раунд открыт. Задания установки ожидают worker.")
    return redirect("game_detail", competition_id=competition.pk)


@login_required
@require_POST
def game_finish_round(request, competition_id, round_id):
    game_round = get_object_or_404(Round, pk=round_id, competition_id=competition_id)
    try:
        result = finish_round(game_round, request.user)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, "Раунд завершён, результаты checker и очки сохранены." if result.state == "finished" else "Приём атак закрыт. Итоговые проверки ожидают worker.")
    return redirect("game_detail", competition_id=competition_id)


@sensitive_post_parameters("flag")
@login_required
@require_POST
def game_submit_flag(request, competition_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    try:
        result = submit_flag(competition, request.user, request.POST.get("flag", ""))
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        if result.limited:
            response = render(request, "competitions/game_limit.html", {"competition": competition}, status=429)
            response["Retry-After"] = "60"
            return response
        messages.info(request, result.message)
    # Never echo submitted flags or place them in the URL/session/messages.
    return redirect("game_detail", competition_id=competition_id)


@require_GET
def game_scoreboard(request, competition_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    if competition.status == "draft" and not request.user.has_perm("competitions.view_competition"):
        raise Http404
    return render(request, "competitions/scoreboard.html", {
        "competition": competition, "rows": ranked_scoreboard(competition),
        **game_navigation(competition, request.user),
        "rounds": competition.rounds.all()[:50],
    })
