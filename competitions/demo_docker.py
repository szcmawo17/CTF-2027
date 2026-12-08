"""Resources for one local demo. All names originate here, never from requests."""
import io
import tarfile
import uuid
from contextlib import contextmanager
from pathlib import Path

import docker
from requests.exceptions import RequestException

from .demo_inventory import LOCAL_ENGINE, RUN_FILE, RUN_LABEL, demo_instance_name, demo_inventory
from .training_infrastructure import _validated_port, container_options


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
            for name in ("Dockerfile", "requirements.txt", "__init__.py", "app.py", "defense_protocol.py",
                         "storefront.py", "templates/catalog.html", "templates/notes.html"):
                archive.add(source / name, arcname=name, recursive=False)
        context.seek(0)
        image, _ = client.images.build(fileobj=context, custom_context=True, tag=tag, labels={RUN_LABEL: run},
                                       rm=True, forcerm=True, use_config_proxy=False)
    return image


class DemoCleanupError(RuntimeError):
    """The final inventory was incomplete or still contained resources."""


def _try_cleanup(operation, *args, **kwargs):
    # A missing reply can mean Docker already applied the operation. The
    # independent inventory below determines whether cleanup succeeded.
    try:
        return operation(*args, **kwargs)
    except (docker.errors.DockerException, RequestException):
        return None


def _cleanup_run(client, run, tag, names, existing):
    selector = {"label": f"{RUN_LABEL}={run}"}
    for container in _try_cleanup(client.containers.list, all=True, filters=selector) or ():
        if container.id not in existing and container.name in names and container.labels.get(RUN_LABEL) == run:
            _try_cleanup(container.remove, force=True)
    for collection in (client.volumes, client.networks):
        for resource in _try_cleanup(collection.list, filters=selector) or ():
            if resource.name in names and (resource.attrs.get("Labels") or {}).get(RUN_LABEL) == run:
                _try_cleanup(resource.remove)
    for image in _try_cleanup(client.images.list, name=tag) or ():
        if tag in image.tags and image.labels.get(RUN_LABEL) == run:
            _try_cleanup(client.images.remove, tag, noprune=True)

    hint = f"Inspect with: python demo.py docker-status --run-id {run}"
    try:
        report = demo_inventory(client.api, run)
        tag_present = bool(client.images.list(name=tag))
    except (docker.errors.DockerException, RequestException, RuntimeError):
        raise DemoCleanupError(f"Could not verify cleanup for demo-run {run}. {hint}") from None
    remaining = [f"{kind}={count}" for kind, count in report["runs"].get(run, {}).items() if count]
    if report["invalid_run_labels"]:
        remaining.append("invalid run label")
    if tag_present:
        remaining.append(f"tag={tag}")
    if remaining:
        raise DemoCleanupError(f"Demo cleanup incomplete for {run} ({', '.join(remaining)}). {hint}")
    print("Cleanup verified for demo-run", run, flush=True)


@contextmanager
def docker_instances(directory=None):
    run = uuid.uuid4().hex
    prefix = f"ctf-demo-{run}"
    labels = {RUN_LABEL: run}
    selector = {"label": f"{RUN_LABEL}={run}"}
    client = docker.DockerClient(base_url=LOCAL_ENGINE, timeout=30)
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
        if directory is not None:
            with (directory / RUN_FILE).open("xb") as marker:
                marker.write((run + "\n").encode("ascii"))
            print(f"Demo recovery directory: {directory}", flush=True)
        try:
            image = build_image(client, run, tag)
            if image.labels.get(RUN_LABEL) != run:
                raise RuntimeError("Unexpected build result")

            def launch(service, endpoint, token):
                name = demo_instance_name(run, service.pk)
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
            _cleanup_run(client, run, tag, names, existing)
    finally:
        client.close()
