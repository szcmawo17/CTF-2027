"""Docker lifecycle for ordinary automatic tournaments, scoped to one launch."""
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import batched

import docker
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import connection
from django.views.decorators.debug import sensitive_variables
from requests.exceptions import RequestException

from .checker_http import HTTPChecker, ProtocolFailure
from .infrastructure import LOCAL_ENGINE, get_docker_client
from .models import Competition, TeamService
from .mutation import serialized_mutation
from .services import require_organizer
from .training_infrastructure import (
    RUNTIME_IMAGES, _prepare, _record, _validated_port, container_options, has_training_limits,
)
from .checker_secrets import unseal


DOCKER_CONCURRENCY = 3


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


def verify_topology(client, service, container):
    """Re-read the actual network and disk, including membership, before trusting a binding."""
    name, labels = identity(service)
    network = client.networks.get(name)
    volume = client.volumes.get(name)
    verify_resource(network, name, labels)
    verify_resource(volume, name, labels)
    options = network.attrs.get("Options") or {}
    members = set(network.attrs.get("Containers") or {})
    if (network.attrs.get("Driver") != "bridge" or volume.attrs.get("Driver") != "local"
            or volume.attrs.get("Options") or options.get("com.docker.network.bridge.enable_ip_masquerade") != "false"
            or options.get("com.docker.network.bridge.host_binding_ipv4") != "127.0.0.1"
            or members - {container.id}):
        raise ValidationError("Нарушена привязка сети или тома.")
    if container.status == "running":
        settings = container.attrs["NetworkSettings"]
        if (members != {container.id} or set(settings["Networks"]) != {name}
                or settings["Networks"][name]["NetworkID"] != network.id
                or set(settings["Ports"]) != {"5000/tcp"}):
            raise ValidationError("Изменились адреса экземпляра.")


def resource_state(client, service):
    if service.status == "review":
        return "review"
    try:
        container = registered_container(client, service)
    except docker.errors.NotFound:
        return "missing"
    except ValidationError:
        return "mismatch"
    try:
        verify_topology(client, service, container)
    except (ValidationError, docker.errors.NotFound):
        return "mismatch"
    actual = {"running": "running", "exited": "stopped"}.get(container.status, "review")
    return actual if actual == "review" or actual == service.status else "mismatch"


def extra_resources(client, run, services):
    """Report unregistered objects sharing a launch label. Never use discovery for deletion."""
    selector = {"label": f"ctf.launch={run.hex}"}
    names = {f"ctf-game-{run.hex}-{service.pk}" for service in services}
    ids = {service.container_id for service in services}
    return {
        "containers": sum(obj.id not in ids for obj in client.containers.list(all=True, filters=selector, sparse=True)),
        "networks": sum(obj.name not in names for obj in client.networks.list(filters=selector)),
        "volumes": sum(obj.name not in names for obj in client.volumes.list(filters=selector)),
    }


def docker_summary(competition):
    """One local Engine listing for the dashboard. Detailed checks live in competition_resources."""
    try:
        with closing(docker.APIClient(base_url=LOCAL_ENGINE, timeout=3)) as api:
            if not api.ping():
                return None
            run = competition.current_launch_attempt_id
            if not competition.automatic or not run:
                return {"running": None}
            actual = {row["Id"]: row for row in api.containers(all=True, filters={"label": f"ctf.launch={run.hex}"})}
            running = 0
            for service in instances(competition):
                row = actual.get(service.container_id)
                if row and row["State"] == "running":
                    _, expected = identity(service)
                    if all(row["Labels"].get(k) == v for k, v in expected.items()):
                        running += 1
            return {"running": running}
    except (docker.errors.DockerException, RequestException, OSError, ObjectDoesNotExist):
        return None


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
    verify_topology(client, service, container)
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


@sensitive_variables()
def _launch(service, image_id, token):
    # All relations used by identity() were resolved on the database thread.
    with closing(get_docker_client()) as client:
        container, port = launch_instance(client, image_id, service, service.checker_endpoint, token)
        return container.id, port


@sensitive_variables()
def deploy_automatic(competition):
    """Only the Docker calls run in parallel. Drain a batch before rollback."""
    if connection.in_atomic_block:
        raise RuntimeError("Docker cannot run inside a database transaction")
    services = list(instances(competition).order_by("pk"))
    if not services or any(s.container_id for s in services):
        raise ValidationError("Требуется сверка экземпляров перед запуском.")
    with closing(get_docker_client()) as client:
        images = {runtime: client.images.get(RUNTIME_IMAGES[runtime]).id
                  for runtime in {s.service.runtime for s in services}}
    attempted = []
    try:
        with ThreadPoolExecutor(max_workers=DOCKER_CONCURRENCY) as pool:
            for batch in batched(services, DOCKER_CONCURRENCY):
                prepared = []
                for service in batch:
                    endpoint = _prepare(service)
                    if endpoint.container_id:
                        raise ValidationError("Требуется сверка регистрации экземпляра.")
                    service.checker_endpoint = endpoint
                    token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
                    prepared.append((service, images[service.service.runtime], token))
                attempted.extend(batch)
                tasks = [pool.submit(_launch, *args) for args in prepared]
                failure = None
                for service, task in zip(batch, tasks):
                    try:
                        container_id, port = task.result()
                        _record(service, service.checker_endpoint, container_id, port)
                    except Exception as error:
                        failure = error
                if failure:
                    raise failure
    except Exception:
        # launch_instance retains the verified ID even when readiness or the
        # subsequent DB write fails. Never stop a previous launch by name.
        for service in reversed(attempted):
            if service.container_id:
                status = _stop_instance(service, rollback=True)
                TeamService.objects.filter(pk=service.pk, container_id=service.container_id).update(status=status)
        raise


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
    if container.status == "running" and _validated_port(container, endpoint) != endpoint.port:
        raise ValidationError("Изменился порт экземпляра.")
    return container


def _stop_instance(service, *, rollback=False):
    try:
        with closing(get_docker_client()) as client:
            if rollback:
                container = client.containers.get(service.container_id)
                verify_container(container, service)
                if container.id != service.container_id:
                    return "review"
            else:
                container = registered_container(client, service)
            verify_topology(client, service, container)
            if container.status == "running":
                container.stop(timeout=5)
                container.reload()
            return "stopped" if container.status == "exited" else "review"
    except (docker.errors.DockerException, RequestException, ValidationError, ObjectDoesNotExist, OSError):
        return "review"


def stop_finished(competition):
    pending = Competition.objects.filter(pk=competition.pk, automatic=True, status="finished", shutdown_state="pending")
    if not pending.exists():
        return
    services = list(instances(competition))
    failed = not services
    with ThreadPoolExecutor(max_workers=DOCKER_CONCURRENCY) as pool:
        for service, status in zip(services, pool.map(_stop_instance, services)):
            written = TeamService.objects.filter(pk=service.pk, container_id=service.container_id).update(status=status)
            if status != "stopped" or not written:
                failed = True
    pending.update(shutdown_state="review" if failed else "stopped")
