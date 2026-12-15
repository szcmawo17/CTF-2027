"""Disposable, opt-in load exercise for the local managed Docker backend."""
import io
import time
import uuid
from contextlib import closing, contextmanager
from unittest.mock import patch

import docker
from django.core.management import call_command

from .demo_docker import build_image
from .demo_inventory import LOCAL_ENGINE, RUN_LABEL
from .managed_instances import (
    extra_resources, identity, instances, registered_container, request_stop,
    verify_container, verify_resource, verify_topology,
)
from .training_infrastructure import RUNTIME_IMAGES


MIB = 1024 ** 2


def counters(stats):
    """Linux cgroup usage includes cache. CPU is cumulative nanoseconds."""
    interfaces = stats["networks"].values()
    return (
        stats["cpu_stats"]["cpu_usage"]["total_usage"],
        stats["memory_stats"]["usage"],
        stats["pids_stats"]["current"],
        sum(n["rx_bytes"] for n in interfaces),
        sum(n["tx_bytes"] for n in interfaces),
    )


def summarize(samples):
    if len(samples) < 2:
        raise RuntimeError("Not enough Docker samples")
    start, end = samples[0], samples[-1]
    cores = []
    for before, after in zip(samples, samples[1:]):
        if after[0] <= before[0] or any(after[i] < before[i] for i in (1, 4, 5)):
            raise RuntimeError("Docker counters reset")
        cores.append((after[1] - before[1]) / (after[0] - before[0]))
    return dict(samples=len(samples), seconds=round((end[0] - start[0]) / 1e9, 2),
                cpu_mean_cores=round((end[1] - start[1]) / (end[0] - start[0]), 3),
                cpu_peak_cores=round(max(cores), 3),
                memory_first_mib=round(start[2] / MIB, 2), memory_last_mib=round(end[2] / MIB, 2),
                memory_peak_mib=round(max(s[2] for s in samples) / MIB, 2),
                pids_peak=max(s[3] for s in samples),
                rx_mib=round((end[4] - start[4]) / MIB, 2), tx_mib=round((end[5] - start[5]) / MIB, 2))


class Fleet:
    def __init__(self, client, game, size, image_id, emit):
        self.client, self.game, self.size = client, game, size
        self.image_id, self.emit = image_id, emit
        self.samples = []
        self.ids = []

    def ready(self):
        self.game.refresh_from_db()
        self.emit(launch=self.game.current_launch_attempt_id.hex)
        services = list(instances(self.game))
        if len(services) != self.size or any(extra_resources(
                self.client, self.game.current_launch_attempt_id, services).values()):
            raise RuntimeError("Unexpected launch inventory")
        for service in services:
            container = registered_container(self.client, service)
            verify_topology(self.client, service, container)
            if container.status != "running" or container.attrs["Image"] != self.image_id:
                raise RuntimeError("Unexpected container state or image")
            self.ids.append(container.id)
        if len(set(self.ids)) != self.size:
            raise RuntimeError("Repeated container ID")
        self.sample()

    def sample(self, *, force=False):
        if not force and self.samples and time.monotonic_ns() - self.samples[-1][0] < 5_000_000_000:
            return
        rows = []
        start = time.monotonic_ns()
        for cid in self.ids:
            data = self.client.api.stats(cid, stream=False, one_shot=True)
            if data["id"] != cid:
                raise RuntimeError("Docker stats identity mismatch")
            rows.append(counters(data))
        midpoint = (time.monotonic_ns() + start) // 2
        self.samples.append((midpoint, *(sum(col) for col in zip(*rows))))

    def finish(self, host, scheduler):
        self.sample(force=True)
        self.emit(resources=summarize(self.samples))
        for service in instances(self.game):
            container = registered_container(self.client, service)
            if (container.status != "running" or container.attrs["RestartCount"]
                    or container.attrs["State"]["OOMKilled"]):
                raise RuntimeError("Unexpected container interruption")
        start = time.monotonic()
        request_stop(self.game, host)
        while True:
            self.game.refresh_from_db()
            if self.game.shutdown_state == "stopped":
                break
            if (self.game.shutdown_state != "pending" or scheduler.poll() is not None
                    or time.monotonic() - start > 120):
                raise RuntimeError("Scheduler did not confirm shutdown")
            time.sleep(.25)
        self.emit(stopped=self.size, shutdown_ms=round((time.monotonic() - start) * 1000))
        for service in instances(self.game):
            container = registered_container(self.client, service)
            if container.status != "exited" or container.attrs["State"]["ExitCode"] != 0:
                raise RuntimeError("Training process did not exit cleanly")
        call_command("competition_resources", self.game.pk, remove_stopped=str(self.game.current_launch_attempt_id),
                     stdout=io.StringIO())
        self.verify_empty()

    def verify_empty(self):
        run = self.game.current_launch_attempt_id
        if any(extra_resources(self.client, run, []).values()):
            raise RuntimeError("Launch resources remain")


def cleanup_partial(client, game, image_id):
    """On failure use only exact names derived from this fresh database and UUID."""
    game.refresh_from_db()
    if not game.current_launch_attempt_id:
        return
    for service in instances(game):
        if not hasattr(service, "checker_endpoint"):
            continue
        name, labels = identity(service)
        try:
            container = client.containers.get(name)
        except docker.errors.NotFound:
            container = None
        if container:
            verify_container(container, service)
            if (container.attrs["Image"] != image_id or
                    (service.container_id and container.id != service.container_id)):
                raise RuntimeError("Refusing to remove an unknown container")
            verify_topology(client, service, container)
            if container.status == "running":
                container.stop(timeout=5)
            container.remove()
        for collection in (client.networks, client.volumes):
            try:
                resource = collection.get(name)
            except docker.errors.NotFound:
                continue
            verify_resource(resource, name, labels)
            resource.remove()


@contextmanager
def temporary_fleet(game, teams, emit):
    size = 3 * teams
    run = uuid.uuid4().hex
    tag = f"ctf-load-{run}:local"
    with closing(docker.DockerClient(base_url=LOCAL_ENGINE, timeout=30)) as client:
        info = client.info()
        if info["OSType"] != "linux" or int(info["ServerVersion"].split(".")[0]) < 28:
            raise RuntimeError("Requires local Linux Engine 28+")
        if info["MemTotal"] < (size * 128 + 512) * MIB:
            raise RuntimeError("Insufficient Docker memory for the requested team count")
        if client.images.list(name=tag) or game.current_launch_attempt_id:
            raise RuntimeError("Fresh launch required")
        emit(engine=info["ServerVersion"], cores=info["NCPU"], memory_mib=round(info["MemTotal"] / MIB),
             image_run=run)
        image = build_image(client, run, tag)
        if image.labels.get(RUN_LABEL) != run:
            raise RuntimeError("Build identity mismatch")
        fleet = Fleet(client, game, size, image.id, emit)
        try:
            with patch.dict(RUNTIME_IMAGES, dict.fromkeys(RUNTIME_IMAGES, tag)):
                yield fleet
        finally:
            game.refresh_from_db()
            if game.current_launch_attempt_id:
                if game.shutdown_state != "removed":
                    cleanup_partial(client, game, image.id)
                fleet.verify_empty()
            current = client.images.get(tag)
            if current.id != image.id or current.labels.get(RUN_LABEL) != run:
                raise RuntimeError("Image identity changed")
            client.images.remove(tag, noprune=True)
            if client.images.list(name=tag):
                raise RuntimeError("Temporary image remains")
            emit(docker_cleanup="OK")
