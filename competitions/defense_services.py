from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .checker_http import bounded_http
from .checker_secrets import unseal
from .game_services import player_for, require_running
from .models import CheckerEndpoint, Competition, DefenseAction, Service
from .mutation import serialized_mutation


@serialized_mutation(durable=True)
def _reserve(competition_id, service_id, actor):
    competition = Competition.objects.get(pk=competition_id)
    player = player_for(competition, actor)
    if player.role != "captain":
        raise PermissionDenied
    service = player.participation.services.select_related("service").filter(pk=service_id).first()
    if service is None:
        raise PermissionDenied
    require_running(competition)
    if not competition.roster_frozen_at or not competition.roster_verified:
        raise ValidationError("Состав ещё не подтверждён.")
    endpoint = CheckerEndpoint.objects.filter(team_service=service, port=service.host_port,
                                              container_id=service.container_id).first()
    if (not endpoint or not endpoint.port or not endpoint.container_id or service.status != "running"
            or service.service.runtime not in Service.HTTP_RUNTIMES):
        raise ValidationError("Нет подготовленного экземпляра для защиты.")
    history = endpoint.defense_actions.filter(instance_id=endpoint.instance_id)
    now = timezone.now()
    # A lost reply or a dead Django process can safely repeat the one-way preset.
    history.filter(state="pending", requested_at__lt=now - timedelta(minutes=1)).update(
        state="unconfirmed", finished_at=now)
    if history.filter(state__in=["pending", "confirmed"]).exists():
        raise ValidationError("Защита уже запрошена или подтверждена.")
    action = history.create(endpoint=endpoint, instance_id=endpoint.instance_id, captain=player)
    return action, endpoint, service.service.runtime


@serialized_mutation(durable=True)
def _complete(action, endpoint, runtime, success):
    same_instance = CheckerEndpoint.objects.filter(
        pk=endpoint.pk, instance_id=endpoint.instance_id, port=endpoint.port, container_id=endpoint.container_id,
        team_service__container_id=endpoint.container_id, team_service__host_port=endpoint.port,
        team_service__service__runtime=runtime,
    ).exists()
    state = "confirmed" if success and same_instance else "unconfirmed"
    updated = DefenseAction.objects.filter(pk=action.pk, state="pending").update(state=state, finished_at=timezone.now())
    return bool(updated and state == "confirmed")


@sensitive_variables()
def apply_defense(competition_id, service_id, actor):
    if connection.in_atomic_block:
        raise RuntimeError("Defense HTTP requires a committed reservation")
    action, endpoint, runtime = _reserve(competition_id, service_id, actor)
    success = False
    try:
        token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
        result = bounded_http({"operation": "apply_defense", "runtime": runtime, "port": endpoint.port,
                               "instance": str(endpoint.instance_id), "token": token, "expires_at": None})
        success = result.status == "OK"
    except (OSError, RuntimeError, ValidationError):
        pass  # A transport failure leaves the remote outcome unknown.
    if not _complete(action, endpoint, runtime, success):
        raise ValidationError("Экземпляр не подтвердил защиту. Запрос можно повторить.")
    return action.pk
