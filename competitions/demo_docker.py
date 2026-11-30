"""Resources for one local demo. All names originate here, never from requests."""
import io
import os
import tarfile
import uuid
from contextlib import contextmanager
from pathlib import Path

import docker

from .training_infrastructure import _validated_port, container_options

RUN_LABEL = "ctf.demo_run"


def validate_sandbox(attrs, image, volume, network, run, *, started):
    config, host = attrs["Config"], attrs["HostConfig"]
    mounts = attrs.get("Mounts", [])
    disks = [m for m in mounts if m.get("Type") != "tmpfs"]
    bindings = host.get("PortBindings") or {}
    if not (
        attrs["Image"] == image and config["Labels"].get(RUN_LABEL) == run
        and config["User"] == "10001:10001" and host["ReadonlyRootfs"] and not host["Privileged"]
        and host.get("CapDrop") == ["ALL"] and not host.get("CapAdd")
        and "no-new-privileges:true" in (host.get("SecurityOpt") or [])
        and host["Memory"] == 128 * 1024**2 and host["NanoCpus"] == 500_000_000 and host["PidsLimit"] == 64
        and not host.get("Devices") and not host.get("VolumesFrom") and not host.get("PublishAllPorts")
        and host["NetworkMode"] == network and set(host.get("Tmpfs") or {}) == {"/tmp"}
        and len(disks) == 1 and disks[0]["Type"] == "volume" and disks[0].get("Name") == volume
        and disks[0]["Destination"] == "/data" and disks[0].get("RW")
        and all(m["Destination"] == "/tmp" for m in mounts if m["Type"] == "tmpfs")
        and set(bindings) == {"5000/tcp"} and len(bindings["5000/tcp"]) == 1
        and bindings["5000/tcp"][0].get("HostIp") == "127.0.0.1"
    ):
        raise RuntimeError("Demo container isolation check failed")
    if started:
        ports = attrs["NetworkSettings"]["Ports"]
        if set(ports) != {"5000/tcp"} or set(attrs["NetworkSettings"]["Networks"]) != {network}:
            raise RuntimeError("Unexpected published port or network")
        if len(ports["5000/tcp"]) != 1 or ports["5000/tcp"][0]["HostIp"] != "127.0.0.1":
            raise RuntimeError("Expected a single loopback binding")


def build_image(client, run, tag):
    source = Path(__file__).resolve().parents[1] / "training_service"
    with io.BytesIO() as context:
        with tarfile.open(fileobj=context, mode="w") as archive:
            for name in ("Dockerfile", "requirements.txt", "__init__.py", "app.py", "defense_protocol.py"):
                archive.add(source / name, arcname=name, recursive=False)
        context.seek(0)
        image, _ = client.images.build(fileobj=context, custom_context=True, tag=tag, labels={RUN_LABEL: run},
                                       rm=True, forcerm=True, use_config_proxy=False)
    return image


@contextmanager
def docker_instances():
    run = uuid.uuid4().hex
    prefix = f"ctf-demo-{run}"
    labels = {RUN_LABEL: run}
    selector = {"label": f"{RUN_LABEL}={run}"}
    url = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    client = docker.DockerClient(base_url=url, timeout=30)
    tag = f"{prefix}:local"
    names = set()
    try:
        existing = {c.id for c in client.containers.list(all=True, sparse=True)}
        print(f"Docker demo-run {run}. Existing containers: {len(existing)}.", flush=True)
        version = client.version()
        major = version["Version"].split(".", 1)[0]
        if version["Os"] != "linux" or not major.isdigit() or int(major) < 28:
            raise RuntimeError("The loopback demo requires Linux containers and Docker Engine 28 or later")
        if (client.containers.list(all=True, filters=selector) or client.volumes.list(filters=selector)
                or client.networks.list(filters=selector) or client.images.list(name=tag)):
            raise RuntimeError("Demo namespace already in use")
        try:
            image = build_image(client, run, tag)
            if image.labels.get(RUN_LABEL) != run:
                raise RuntimeError("Unexpected build result")

            def launch(service, endpoint, token):
                name = f"{prefix}-{service.pk}"
                names.add(name)
                network = client.networks.create(name, driver="bridge", labels=labels, check_duplicate=True,
                    options={"com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"})
                volume = client.volumes.create(name=name, driver="local", labels=labels)
                if (volume.attrs.get("Labels") != labels or network.attrs.get("Labels") != labels
                        or network.attrs.get("Driver") != "bridge"
                        or network.attrs.get("Options", {}).get("com.docker.network.bridge.host_binding_ipv4") != "127.0.0.1"):
                    raise RuntimeError("Unexpected demo resources")
                options = container_options(service, endpoint, token, volume=volume.name)
                options["labels"].update(labels)
                container = client.containers.create(image.id, name=name, network=network.name,
                                                     use_config_proxy=False, **options)
                container.reload()
                validate_sandbox(container.attrs, image.id, volume.name, network.name, run, started=False)
                container.start()
                port = _validated_port(container, endpoint)
                validate_sandbox(container.attrs, image.id, volume.name, network.name, run, started=True)
                return container.id, port

            yield launch
        finally:
            # Re-discover by this run's UUID even if create succeeded but its reply was lost.
            for container in client.containers.list(all=True, filters=selector):
                if container.id not in existing and container.name in names and container.labels.get(RUN_LABEL) == run:
                    container.remove(force=True)
            for volume in client.volumes.list(filters=selector):
                if volume.name in names and volume.attrs.get("Labels", {}).get(RUN_LABEL) == run:
                    volume.remove()
            for network in client.networks.list(filters=selector):
                if network.name in names and network.attrs.get("Labels", {}).get(RUN_LABEL) == run:
                    network.remove()
            for image in client.images.list(name=tag):
                if tag in image.tags and image.labels.get(RUN_LABEL) == run:
                    client.images.remove(tag, noprune=True)
            if (client.containers.list(all=True, filters=selector) or client.volumes.list(filters=selector)
                    or client.networks.list(filters=selector) or client.images.list(name=tag)):
                raise RuntimeError(f"Demo cleanup requires inspection of run {run}")
            print("Cleanup verified for demo-run", run, flush=True)
    finally:
        client.close()
