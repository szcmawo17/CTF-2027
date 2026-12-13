import os

import docker
from django.conf import settings

from .models import TeamService


LOCAL_ENGINE = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def get_docker_client():
    if getattr(settings, "MANAGED_ACCESS", False):
        return docker.DockerClient(base_url=LOCAL_ENGINE, timeout=15)
    return docker.from_env()

def validate_container_ports(container):
    """Проверяет, что сервис опубликован только на localhost."""
    container.reload()

    bindings = (
        container.attrs["HostConfig"]["PortBindings"] or {}
    ).get("5000/tcp") or []

    if not bindings or any(
        binding.get("HostIp") != "127.0.0.1"
        for binding in bindings
    ):
        raise RuntimeError(
            "Контейнер использует небезопасную публикацию порта. "
            "Необходимо пересоздать контейнер."
        )


def deploy_team_service(team_service):
    if team_service.service.runtime in team_service.service.HTTP_RUNTIMES:
        from .training_infrastructure import deploy_training_service
        return deploy_training_service(team_service)
    client = get_docker_client()

    # Проверяем, есть ли уже контейнер
    if team_service.container_id:
        try:
            container = client.containers.get(
                team_service.container_id
            )
            validate_container_ports(container)

            if container.status == "running":
                print("Контейнер уже работает:", container.id)
                return container

            if container.status == "exited":
                container.start()
                container.reload()

                team_service.status = "running"
                team_service.save(update_fields=["status"])

                print("Существующий контейнер запущен:", container.id)
                return container

            raise RuntimeError(
                f"Контейнер находится в состоянии: {container.status}"
            )

        except docker.errors.NotFound:
            print("Старый контейнер не найден. Создаём новый.")

    # Создаём контейнер
    container = client.containers.run(
        "ctf-test-service",
        detach=True,
        ports={"5000/tcp": ("127.0.0.1", None)},
        labels={
            "ctf.team_service_id": str(team_service.id)
        }
    )

    container.reload()

    port = container.attrs["NetworkSettings"]["Ports"][
        "5000/tcp"
    ][0]["HostPort"]

    # Сохраняем информацию в базе
    team_service.container_id = container.id
    team_service.host_port = int(port)
    team_service.status = "running"

    team_service.save(
        update_fields=[
            "container_id",
            "host_port",
            "status"
        ]
    )

    print(
        f"Развёрнут сервис {team_service.service} "
        f"для команды {team_service.participation.team}: порт {port}"
    )

    return container

def stop_team_service(team_service):
    """
    Останавливает контейнер сервиса команды.
    """

    if not team_service.container_id:
        raise ValueError("У сервиса отсутствует контейнер.")

    client = get_docker_client()

    container = client.containers.get(
        team_service.container_id
    )

    if container.status == "running":
        container.stop(timeout=10)

    team_service.status = "stopped"
    team_service.save(update_fields=["status"])

    return container


def restart_team_service(team_service):
    """
    Запускает ранее остановленный контейнер.
    """

    if not team_service.container_id:
        raise ValueError("У сервиса отсутствует контейнер.")

    client = get_docker_client()

    container = client.containers.get(
        team_service.container_id
    )
    validate_container_ports(container)

    if container.status != "running":
        container.start()

    container.reload()

    team_service.status = "running"
    team_service.save(update_fields=["status"])

    return container

def sync_team_service_status(team_service):
    """Синхронизирует статус сервиса с реальным состоянием Docker."""
    if not team_service.container_id:
        new_status = "created"
    else:
        client = get_docker_client()

        try:
            container = client.containers.get(
                team_service.container_id
            )
            container.reload()

            if container.status == "exited":
                new_status = "stopped"
            else:
                new_status = container.status

        except docker.errors.NotFound:
            new_status = "missing"

    if team_service.status != new_status:
        team_service.status = new_status
        team_service.save(update_fields=["status"])

    return new_status
