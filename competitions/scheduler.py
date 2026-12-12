"""Persisted tournament transitions. Each tick reads the last committed round."""
import logging
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from .game_services import open_round
from .models import Competition, ProcessHeartbeat
from .mutation import serialized_mutation
from .services import finish_competition, require_organizer

logger = logging.getLogger(__name__)


def heartbeat(name):
    ProcessHeartbeat.objects.update_or_create(name=name, defaults={"seen_at": timezone.now()})


def recent_processes():
    return set(ProcessHeartbeat.objects.filter(
        seen_at__gte=timezone.now() - timedelta(seconds=30)
    ).values_list("name", flat=True))


@serialized_mutation
def control_series(competition, actor, action):
    require_organizer(actor)
    current = Competition.objects.get(pk=competition.pk)
    transitions = {
        ("active", "pause"): "paused", ("paused", "resume"): "active",
        ("active", "end"): "ending", ("paused", "end"): "ending",
    }
    state = transitions.get((current.schedule_state, action))
    if not current.automatic or current.status != "running" or not state:
        raise ValidationError("Расписание изменилось. Обновите обзор.")
    current.schedule_state = state
    current.save(update_fields=["schedule_state"])


@serialized_mutation
def advance(competition_id):
    current = Competition.objects.select_related("current_launch_attempt__initiated_by").get(pk=competition_id)
    if not current.automatic or current.status != "running" or current.launch_state != "idle":
        return
    last = current.rounds.first()
    if last and last.state != "finished":
        return
    actor = current.current_launch_attempt.initiated_by
    number = last.number + 1 if last else 1
    if current.schedule_state == "ending" or number > current.round_count:
        finish_competition(current, actor, scheduled=True)
    elif current.schedule_state == "active" and (not current.starts_at or current.starts_at <= timezone.now()):
        if "worker" in recent_processes():
            open_round(current, actor, number=number, duration=current.round_seconds, backend="http", scheduled=True)


def tick(competition_id=None):
    from .managed_instances import stop_finished
    heartbeat("scheduler")
    games = Competition.objects.filter(automatic=True)
    if competition_id is not None:
        games = games.filter(pk=competition_id)
    for pk in games.filter(status="running").values_list("pk", flat=True):
        try:
            advance(pk)
        except (ValidationError, PermissionDenied):
            logger.warning("Schedule blocked. Check launch permissions and endpoints for competition %s", pk)
    for competition in games.filter(status="finished", shutdown_state="pending"):
        stop_finished(competition)
