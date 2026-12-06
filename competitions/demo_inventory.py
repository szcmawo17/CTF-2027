"""Read-only inventory of labelled resources on the local demo Engine."""
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import docker
from requests.exceptions import RequestException


RUN_LABEL = "ctf.demo_run"
RUN_FILE = "docker-run.id"
LOCAL_ENGINE = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def demo_instance_name(run, service_id):
    return f"ctf-demo-{run}-{service_id}"


def demo_registrations(directory):
    """Read the demo's run marker and recorded container IDs without starting Django."""
    directory = Path(directory).resolve()
    try:
        with (directory / RUN_FILE).open("rb") as marker:
            data = marker.read(34)
        if not re.fullmatch(rb"[0-9a-f]{32}\n", data):
            raise RuntimeError("Invalid Docker demo run marker.")
        database = (directory / "demo.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(database, uri=True)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            rows = connection.execute("SELECT id, container_id FROM competitions_teamservice ORDER BY id").fetchall()
    except (OSError, sqlite3.Error):
        raise RuntimeError("Cannot read the Docker run marker or temporary demo database.") from None
    return data[:-1].decode("ascii"), rows


def compare_registrations(rows, containers, run):
    observed = {item["Id"]: item["Labels"].get("ctf.team_service_id") for item in containers
                if (item.get("Labels") or {}).get(RUN_LABEL) == run}
    result = {"matched": [], "missing": [], "unassigned": [], "label_mismatch": []}
    for service_id, identity in rows:
        if not identity:
            state = "unassigned"
        elif identity not in observed:
            state = "missing"
        elif observed[identity] != str(service_id):
            state = "label_mismatch"
        else:
            state = "matched"
        result[state].append(service_id)
    result["unrecorded_containers"] = len(observed.keys() - {identity for _, identity in rows})
    return result


def deployment_inventory(rows, resources, run):
    kinds = ("networks", "volumes", "containers")
    by_name = {demo_instance_name(run, pk): {"team_service_id": pk, **dict.fromkeys(kinds, 0)}
               for pk, _ in rows}
    unattributed = dict.fromkeys(kinds, 0)
    for kind in kinds:
        for item in resources[kind]:
            labels = item.get("Labels") or {}
            if labels.get(RUN_LABEL) != run:
                continue
            name = item.get("Name")
            if kind == "containers":
                name = demo_instance_name(run, labels.get("ctf.team_service_id"))
                if f"/{name}" not in (item.get("Names") or []):
                    name = None
            by_name.get(name, unattributed)[kind] += 1
    return {"instances": list(by_name.values()), "unattributed": unattributed}


def demo_inventory(api, run_id=None, *, registrations=None):
    """Count list summaries without inspecting individual objects or their contents."""
    selector = {"label": f"{RUN_LABEL}={run_id}" if run_id else RUN_LABEL}
    volumes = api.volumes(filters=selector)
    if volumes.get("Warnings"):
        raise RuntimeError("Docker reported an incomplete volume listing. Retry the inventory.")
    resources = {
        "containers": api.containers(all=True, filters=selector),
        "volumes": volumes["Volumes"] or [],
        "networks": api.networks(filters=selector),
        "images": api.images(filters=selector),
    }
    runs = {}
    invalid_labels = 0
    for kind, entries in resources.items():
        for item in entries:
            labels = item.get("Labels") or {}
            if RUN_LABEL not in labels:
                continue
            run = labels[RUN_LABEL]
            if not isinstance(run, str) or not re.fullmatch(r"[0-9a-f]{32}", run):
                invalid_labels += 1
                continue
            if run_id and run != run_id:
                continue
            counts = runs.setdefault(run, dict.fromkeys((*resources, "running_containers"), 0))
            counts[kind] += 1
            if kind == "containers" and item["State"] == "running":
                counts["running_containers"] += 1
    report = {"runs": runs, "invalid_run_labels": invalid_labels}
    if registrations is not None:
        report["run_id"] = run_id
        report["services"] = compare_registrations(registrations, resources["containers"], run_id)
        report["deployment"] = deployment_inventory(registrations, resources, run_id)
    return report


def local_demo_inventory(run_id, *, registrations=None):
    try:
        with closing(docker.APIClient(base_url=LOCAL_ENGINE, timeout=30)) as api:
            return demo_inventory(api, run_id, registrations=registrations)
    except (docker.errors.DockerException, RequestException) as error:
        raise RuntimeError(f"Local Docker inventory failed ({type(error).__name__}). Check Docker Desktop.") from None
