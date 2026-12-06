from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.db.models import Exists, OuterRef, Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .game_services import player_for
from .models import Competition, CompetitionParticipation, PlayerParticipation, Team, TeamService
from .participation_services import register_team, withdraw_team
from .services import is_organizer


def competition_list(request):
    competitions = Competition.objects.prefetch_related(Prefetch(
        "participations", queryset=CompetitionParticipation.objects.filter(is_active=True).select_related("team"),
        to_attr="active_participations",
    ))
    if not request.user.has_perm("competitions.view_competition"):
        competitions = competitions.exclude(status="draft")

    return render(
        request,
        "competitions/list.html",
        {"competitions": competitions, "organizer": is_organizer(request.user)},
    )


def game_navigation(competition, user):
    organizer = is_organizer(user)
    can_view_game = organizer
    if user.is_authenticated and not organizer:
        try:
            player_for(competition, user)
        except PermissionDenied:
            pass
        else:
            can_view_game = True
    return {"organizer": organizer, "can_view_game": can_view_game}


def competition_detail(request, competition_id, error=None, response_status=200):
    competition = get_object_or_404(Competition, pk=competition_id)
    if competition.status == "draft" and not request.user.has_perm(
        "competitions.view_competition"
    ):
        raise Http404("Соревнование недоступно.")

    players = PlayerParticipation.objects.select_related("user").order_by("role", "user__username")
    participations = list(
        competition.participations.filter(is_active=True)
        .select_related("team")
        .annotate(has_instances=Exists(TeamService.objects.filter(participation_id=OuterRef("pk"))))
        .prefetch_related(Prefetch("players", queryset=players))
    )
    memberships = list(request.user.team_memberships.select_related("team")) if request.user.is_authenticated else []
    own_team_ids = {membership.team_id for membership in memberships}
    captain_teams = [membership.team for membership in memberships if membership.role == "captain"]
    captain_team_ids = {team.pk for team in captain_teams}
    registered_team_ids = {participation.team_id for participation in participations}
    registration_open = competition.registration_open

    return render(
        request,
        "competitions/detail.html",
        {
            "competition": competition,
            **game_navigation(competition, request.user),
            "registration_error": error,
            "registration_open": registration_open,
            "available_teams": [
                team for team in captain_teams if team.pk not in registered_team_ids
            ] if registration_open else [],
            "participation_rows": [
                {
                    "participation": participation,
                    "own_team": participation.team_id in own_team_ids,
                    "can_withdraw": (
                        registration_open
                        and participation.team_id in captain_team_ids
                        and not participation.has_instances
                    ),
                }
                for participation in participations
            ],
        },
        status=response_status,
    )


@login_required
@require_POST
def competition_register_team(request, competition_id, team_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    team = get_object_or_404(Team, pk=team_id)
    try:
        register_team(competition, team, request.user)
    except ValidationError as error:
        return competition_detail(request, competition_id, error=" ".join(error.messages), response_status=400)
    messages.success(request, "Команда зарегистрирована на соревнование.")
    return redirect("competition_detail", competition_id=competition.pk)


@login_required
@require_POST
def competition_withdraw_team(request, competition_id, team_id):
    competition = get_object_or_404(Competition, pk=competition_id)
    team = get_object_or_404(Team, pk=team_id)
    try:
        withdraw_team(competition, team, request.user)
    except ValidationError as error:
        return competition_detail(request, competition_id, error=" ".join(error.messages), response_status=400)
    messages.success(request, "Команда снята с соревнования.")
    return redirect("competition_detail", competition_id=competition.pk)
