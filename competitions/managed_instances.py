"""Docker lifecycle for ordinary automatic tournaments, scoped to one launch."""
import time
from contextlib import closing

import docker
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from requests.exceptions import RequestException

from .checker_http import HTTPChecker, ProtocolFailure
from .infrastructure import get_docker_client
from .models import Competition, TeamService
from .mutation import serialized_mutation
from .services import require_organizer
from .training_infrastructure import _validated_port, container_options, has_training_limits


def identity(service):
    competition = service.participation.competition
    run = competition.current_launch_attempt_id.hex
    return f"ctf-game-{run}-{service.pk}", {
        "ctf.launch": run, "ctf.competition": str(competition.pk),
        "ctf.team_service_id": str(service.pk), "ctf.runtime": service.service.runtime,
        "ctf.checker_instance": str(service.checker_endpoint.instance_id),
    }


def verify_resource(resource, name, labels):
    actual = resource.attrs.get("Labels") or {}
    if resource.name != name or any(actual.get(key) != value for key, value in labels.items()):
        raise ValidationError("Метки ресурса не соответствуют запуску.")


def verify_container(container, service):
    name, labels = identity(service)
    if (container.name != name or any(container.labels.get(k) != v for k, v in labels.items())
            or container.attrs["HostConfig"]["NetworkMode"] != name
            or not has_training_limits(container.attrs, name)):
        raise ValidationError("Не удалось подтвердить принадлежность и ограничения контейнера.")


def launch_instance(client, image, service, endpoint, token):
    name, labels = identity(service)
    network = client.networks.create(name, driver="bridge", labels=labels, check_duplicate=True,
        options={"com.docker.network.bridge.host_binding_ipv4": "127.0.0.1",
                 "com.docker.network.bridge.enable_ip_masquerade": "false"})
    verify_resource(network, name, labels)
    if (network.attrs.get("Driver") != "bridge" or
            network.attrs["Options"].get("com.docker.network.bridge.enable_ip_masquerade") != "false"):
        raise ValidationError("Не подтверждены параметры сети экземпляра.")
    volume = client.volumes.create(name=name, driver="local", labels=labels)
    verify_resource(volume, name, labels)
    options = container_options(service, endpoint, token, volume=name)
    options["labels"].update(labels)
    container = client.containers.create(image, name=name, network=name, use_config_proxy=False, **options)
    container.reload()
    verify_container(container, service)
    service.container_id = container.id
    container.start()
    port = _validated_port(container, endpoint)
    if set(container.attrs["NetworkSettings"]["Networks"]) != {name}:
        raise ValidationError("Проверьте сеть экземпляра.")
    checker = HTTPChecker(port, endpoint.instance_id, token, None, service.service.runtime)
    deadline = time.monotonic() + 15
    while True:
        try:
            checker.check_service(service.pk)
            return container, port
        except ProtocolFailure as error:
            if error.code not in ("unreachable", "transport", "timeout") or time.monotonic() >= deadline:
                raise ValidationError("Экземпляр не прошёл проверку готовности.") from None
            time.sleep(.2)


@serialized_mutation
def request_stop(competition, actor):
    require_organizer(actor)
    changed = Competition.objects.filter(pk=competition.pk, automatic=True, status="finished",
        shutdown_state__in=["keep", "review"]).update(shutdown_state="pending")
    if not changed:
        raise ValidationError("Остановка доступна после завершения автоматической серии.")


def instances(competition):
    return TeamService.objects.filter(participation__competition=competition, participation__is_active=True,
        service__in=competition.services.all()).select_related(
        "participation__competition", "checker_endpoint", "service")


def registered_container(client, service):
    try:
        endpoint = service.checker_endpoint
    except ObjectDoesNotExist:
        raise ValidationError("Нет регистрации экземпляра.") from None
    if not service.container_id or service.container_id != endpoint.container_id or service.host_port != endpoint.port:
        raise ValidationError("Привязка экземпляра изменилась.")
    container = client.containers.get(service.container_id)
    verify_container(container, service)
    if container.id != service.container_id:
        raise ValidationError("Идентификатор контейнера изменился.")
    return container


def stop_finished(competition):
    pending = Competition.objects.filter(pk=competition.pk, automatic=True, status="finished", shutdown_state="pending")
    if not pending.exists():
        return
    failed = False
    try:
        with closing(get_docker_client()) as client:
            for service in instances(competition):
                try:
                    container = registered_container(client, service)
                    if container.status == "running":
                        container.stop(timeout=5)
                        container.reload()
                    if container.status != "exited":
                        raise ValidationError("Остановка не подтверждена.")
                    TeamService.objects.filter(pk=service.pk, container_id=container.id).update(status="stopped")
                except (docker.errors.DockerException, RequestException, ValidationError):
                    failed = True
                    TeamService.objects.filter(pk=service.pk).update(status="review")
    except (docker.errors.DockerException, RequestException):
        failed = True
    pending.update(shutdown_state="review" if failed else "stopped")
