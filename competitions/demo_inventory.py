"""Read-only inventory of labelled resources on the local demo Engine."""
import os
import re
from contextlib import closing

import docker
from requests.exceptions import RequestException


RUN_LABEL = "ctf.demo_run"
LOCAL_ENGINE = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def demo_inventory(api, run_id=None):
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
    return {"runs": runs, "invalid_run_labels": invalid_labels}


def local_demo_inventory(run_id):
    try:
        with closing(docker.APIClient(base_url=LOCAL_ENGINE, timeout=30)) as api:
            return demo_inventory(api, run_id)
    except (docker.errors.DockerException, RequestException) as error:
        raise RuntimeError(f"Local Docker inventory failed ({type(error).__name__}). Check Docker Desktop.") from None
