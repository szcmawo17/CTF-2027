"""Server-side selection for the two read-only views of opponents' match material."""
from django.db.models import F
from django.utils import timezone

from .models import CheckerJob, Service


def classic_game(game):
    # Manual games (including the existing demonstration) keep their old storage.
    return game.play_mode == "classic" and game.automatic


def live_installations(game, player, now=None):
    """Only confirmed PUTs whose complete endpoint binding still matches."""
    now = now or timezone.now()
    if (not game.automatic or not game.roster_verified or not game.roster_frozen_at
            or game.status != "running" or game.launch_state != "idle"
            or player.competition_id != game.pk or player.participation.competition_id != game.pk
            or not player.participation.is_active):
        return CheckerJob.objects.none()
    return CheckerJob.objects.filter(
        operation="put_flag", state="done", result="OK", flag__state="installed",
        flag__checker_run__put_status="OK", flag__round__competition=game, flag__round__state="open",
        flag__round__checker_backend="http", flag__round__started_at__lte=now, flag__round__expires_at__gt=now,
        flag__team_service__participation__competition=game, flag__team_service__participation__is_active=True,
        flag__team_service__service__in=game.services.all(), flag__team_service__status="running",
        flag__team_service__service__runtime__in=Service.HTTP_RUNTIMES,
        endpoint__team_service_id=F("flag__team_service_id"), instance_id=F("endpoint__instance_id"),
        port=F("endpoint__port"), container_id=F("endpoint__container_id"),
        flag__team_service__host_port=F("port"), flag__team_service__container_id=F("container_id"),
    ).exclude(container_id="").exclude(flag__team_service__participation_id=player.participation_id)


def classic_targets(game, player):
    if not classic_game(game):
        return CheckerJob.objects.none()
    return live_installations(game, player).filter(flag__case_type="")
