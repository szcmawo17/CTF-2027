"""Provision only the fixed teaching image; reuse existing launch audit policy."""
import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection
from django.views.decorators.debug import sensitive_variables

from .checker_secrets import seal, unseal
from .models import CheckerEndpoint, TeamService
from .mutation import serialized_mutation

IMAGE = "ctf-training-notes:defense-v1"
CATALOG_IMAGE = "ctf-training-catalog:local"


RUNTIME_IMAGES = {"training_http": IMAGE, "catalog_http": CATALOG_IMAGE, "release_http": "ctf-training-releases:local"}
if getattr(settings, "TRAINING_IMAGE", ""):
    RUNTIME_IMAGES = dict.fromkeys(RUNTIME_IMAGES, settings.TRAINING_IMAGE)


def container_options(service, endpoint, token, *, volume=None):
    environment = {"CHECKER_TOKEN": token, "CHECKER_INSTANCE": str(endpoint.instance_id)}
    if service.service.runtime != "training_http":
        environment["TRAINING_RUNTIME"] = service.service.runtime
    return dict(
        ports={"5000/tcp": ("127.0.0.1", None)}, environment=environment,
        labels={"ctf.team_service_id": str(service.pk), "ctf.checker_instance": str(endpoint.instance_id),
                "ctf.runtime": service.service.runtime},
        user="10001:10001", read_only=True, cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"], mem_limit="128m", nano_cpus=500_000_000, pids_limit=64,
        tmpfs={"/tmp": "rw,noexec,nosuid,size=8m"},
        volumes={volume or f"ctf-training-{endpoint.instance_id.hex}": {"bind": "/data", "mode": "rw"}},
    )


@sensitive_variables()
@serialized_mutation(durable=True)
def _prepare(service):
    endpoint = CheckerEndpoint.objects.filter(team_service=service).first()
    if endpoint is None:
        endpoint = CheckerEndpoint(team_service=service)
        endpoint.token_ciphertext = seal(secrets.token_hex(32), f"endpoint:{endpoint.instance_id}")
        endpoint.save()
    return endpoint


@serialized_mutation(durable=True)
def _record(service, endpoint, container_id, port):
    current = CheckerEndpoint.objects.get(pk=endpoint.pk)
    if current.instance_id != endpoint.instance_id:
        raise ValidationError("Изменился экземпляр учебного сервиса.")
    current.container_id, current.port = container_id, port
    current.save(update_fields=["container_id", "port"])
    TeamService.objects.filter(pk=service.pk).update(container_id=container_id, host_port=port, status="running")


def has_training_limits(attrs, volume):
    config, host = attrs.get("Config", {}), attrs.get("HostConfig", {})
    mounts = attrs.get("Mounts", [])
    disks = [m for m in mounts if m.get("Type") != "tmpfs"]
    bindings = host.get("PortBindings") or {}
    return (
        config.get("User") == "10001:10001" and host.get("ReadonlyRootfs") and not host.get("Privileged")
        and host.get("CapDrop") == ["ALL"] and not host.get("CapAdd")
        and "no-new-privileges:true" in (host.get("SecurityOpt") or [])
        and host.get("Memory") == 128 * 1024**2 and host.get("NanoCpus") == 500_000_000 and host.get("PidsLimit") == 64
        and not host.get("Devices") and not host.get("VolumesFrom") and not host.get("PublishAllPorts")
        and set(host.get("Tmpfs") or {}) == {"/tmp"}
        and len(disks) == 1 and disks[0].get("Type") == "volume" and disks[0].get("Name") == volume
        and disks[0].get("Destination") == "/data" and disks[0].get("RW")
        and all(m.get("Destination") == "/tmp" for m in mounts if m.get("Type") == "tmpfs")
        and set(bindings) == {"5000/tcp"} and len(bindings["5000/tcp"] or []) == 1
        and bindings["5000/tcp"][0].get("HostIp") == "127.0.0.1"
    )


def validate_instance(container, service, endpoint):
    container.reload()
    attrs = container.attrs
    labels = attrs.get("Config", {}).get("Labels") or {}
    if (not has_training_limits(attrs, f"ctf-training-{endpoint.instance_id.hex}")
            or attrs["HostConfig"].get("NetworkMode") not in ("default", "bridge")
            or labels.get("ctf.runtime") != service.service.runtime
            or labels.get("ctf.team_service_id") != str(service.pk)
            or labels.get("ctf.checker_instance") != str(endpoint.instance_id)):
        raise ValidationError("Проверьте ограничения контейнера, его метки, порт и том экземпляра.")


def _validated_port(container, endpoint):
    container.reload()
    labels = container.attrs.get("Config", {}).get("Labels", {}) or {}
    config = container.attrs.get("HostConfig", {})
    bindings = (container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}).get("5000/tcp") or []
    if (labels.get("ctf.checker_instance") != str(endpoint.instance_id)
            or labels.get("ctf.team_service_id") != str(endpoint.team_service_id)
            or len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1"
            or not config.get("ReadonlyRootfs") or config.get("Privileged")
            or container.attrs.get("Config", {}).get("User") != "10001:10001"):
        raise ValidationError("Параметры учебного контейнера не соответствуют ожидаемым.")
    port = int(bindings[0]["HostPort"])
    if not 1024 <= port <= 65535:
        raise ValidationError("Недопустимый порт учебного сервиса.")
    return port


@sensitive_variables()
def deploy_training_service(service):
    if connection.in_atomic_block:
        raise RuntimeError("Docker cannot run inside a database transaction")
    from .infrastructure import get_docker_client
    endpoint = _prepare(service)
    token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
    client = get_docker_client()
    try:
        if service.participation.competition.automatic:
            from .managed_instances import launch_instance
            if service.container_id or endpoint.container_id:
                raise ValidationError("Требуется сверка экземпляра с предыдущим запуском.")
            image = client.images.get(RUNTIME_IMAGES[service.service.runtime])
            container, port = launch_instance(client, image.id, service, endpoint, token)
            service.container_id, service.host_port = container.id, port
            _record(service, endpoint, container.id, port)
            return container
        if service.container_id:
            # Missing/replaced instances require launch review, never recreation.
            container = client.containers.get(service.container_id)
            validate_instance(container, service, endpoint)
            if container.id != service.container_id or endpoint.container_id != container.id or endpoint.port != service.host_port:
                raise ValidationError("Изменился адрес учебного контейнера.")
            if container.status == "exited":
                container.start()
                port = _validated_port(container, endpoint)
            elif container.status == "running":
                port = _validated_port(container, endpoint)
                if port != endpoint.port:
                    raise ValidationError("Изменился опубликованный порт работающего экземпляра.")
            else:
                raise ValidationError("Учебный контейнер не готов.")
        else:
            if endpoint.container_id:
                raise ValidationError("Нужно сверить сохранённый учебный контейнер.")
            image = RUNTIME_IMAGES[service.service.runtime]
            # Require a local operator build. Using the image ID avoids pulling a missing tag.
            image_id = client.images.get(image).id
            container = client.containers.create(image_id, use_config_proxy=False, **container_options(service, endpoint, token))
            validate_instance(container, service, endpoint)
            container.start()
            port = _validated_port(container, endpoint)
        # Preserve ID in memory too, for the existing launch compensation path.
        service.container_id, service.host_port, service.status = container.id, port, "running"
        _record(service, endpoint, container.id, port)
        return container
    finally:
        client.close()
