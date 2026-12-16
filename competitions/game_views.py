from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .game_services import finish_round, open_round, player_for, submit_flag, team_score
from .game_targets import classic_targets
from .defense_services import apply_defense
from .investigations import SCENARIOS, materials, targets
from .models import Capture, CheckerRun, Competition, DefenseAction, ProcessHeartbeat, Round, ScoreEvent, Service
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
@never_cache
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
    workspace = {}
    if player:
        points = team_score(player.participation)
        events = ScoreEvent.objects.filter(flag__round__competition=competition)
        place = 1 + events.values("participation_id").annotate(
            total=Sum("points")).filter(total__gt=points["total"]).count()
        workspace = {
            "place": place,
            "targets": targets(competition, player).order_by(
                "flag__team_service__participation__team__name", "flag__team_service_id").values(
                    "flag_id", "flag__case_type", "flag__reinforced",
                    "flag__team_service__participation__team__name"),
            "own_services": player.participation.services.filter(service__in=competition.services.all()).select_related("service"),
            "captures": player.captures.filter(attacker=player.participation,
                flag__round__competition=competition).select_related(
                "flag__round", "flag__team_service__service", "flag__team_service__participation__team"
            ).order_by("-created_at", "-pk")[:20],
            "lost": Capture.objects.filter(flag__round__competition=competition,
                flag__team_service__participation=player.participation).select_related(
                "flag__round", "flag__team_service__service", "attacker__team").order_by("-created_at")[:20],
            "events": events.filter(participation=player.participation).select_related(
                "flag__round", "flag__team_service__service", "flag__team_service__participation__team"
            ).order_by("-created_at", "-pk")[:40],
        }
        if not getattr(settings, "PRIVATE_HOST", None):
            workspace["opponent_apps"] = classic_targets(competition, player).order_by(
                "flag__team_service__participation__team__name", "flag__team_service__service__name"
            ).values("flag_id", owner=F("flag__team_service__participation__team__name"),
                     application=F("flag__team_service__service__name"))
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
        **workspace,
    })


@login_required
@require_GET
@never_cache
def investigation(request, competition_id, target):
    competition = get_object_or_404(Competition, pk=competition_id)
    player = player_for(competition, request.user)
    if target >= 2**63:
        raise Http404
    job = get_object_or_404(targets(competition, player), flag_id=target)
    flag = job.flag
    return render(request, "competitions/investigation.html", {
        "competition": competition, "case": SCENARIOS[flag.case_type], "target": target,
        "owner": flag.team_service.participation.team.name, "service_name": flag.team_service.service.name,
        "game_round": flag.round, "reinforced": flag.reinforced, "rows": materials(job, player),
        "server_time": timezone.now(),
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
        result = submit_flag(competition, request.user, request.POST.get("flag", ""), target=request.POST.get("target"))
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
