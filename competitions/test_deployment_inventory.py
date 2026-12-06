"""Interrupt only a disposable demo subprocess after a real Docker create call."""
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import docker
from django.test import SimpleTestCase
from docker.models.containers import ContainerCollection
from docker.models.volumes import VolumeCollection

from .demo_inventory import LOCAL_ENGINE, RUN_FILE, demo_instance_name


def interrupt_deployment(kind):
    import demo

    collection = {"volumes": VolumeCollection, "containers": ContainerCollection}[kind]
    create = collection.create
    created = 0

    def create_then_interrupt(*args, **kwargs):
        nonlocal created
        resource = create(*args, **kwargs)
        created += 1
        if created == 2:
            print(f"Interrupted resource: {resource.name}", flush=True)
            os._exit(73)
        return resource

    with patch.object(collection, "create", create_then_interrupt):
        demo.main()


@skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "Requires disposable Docker resources")
class DeploymentInventoryTests(SimpleTestCase):
    def exercise_interruption(self, kind):
        from .demo_docker import _cleanup_run
        from .demo_inventory import demo_inventory, demo_registrations

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary, closing(docker.DockerClient(base_url=LOCAL_ENGINE)) as client:
            folder = Path(temporary)
            existing = {c.id for c in client.containers.list(all=True, sparse=True)}
            env = dict(os.environ, TMPDIR=temporary, TMP=temporary, TEMP=temporary, PYTHONIOENCODING="utf-8")
            executable = sys.executable
            if os.name == "nt" and sys.prefix != sys.base_prefix:
                executable = sys._base_executable
                env["__PYVENV_LAUNCHER__"] = sys.executable
            script = f"from competitions.test_deployment_inventory import interrupt_deployment; interrupt_deployment('{kind}')"
            try:
                child = subprocess.run([executable, "-c", script, "browser", "--live", "--docker", "--no-open"],
                                       cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=900)
                self.assertEqual(child.returncode, 73)
                directory, = folder.glob("ctf-demo-*")
                run, rows = demo_registrations(directory)
                marker = re.search(rf"^Interrupted resource: ctf-demo-{run}-(\d+)\r?$", child.stdout.decode(), re.M)
                self.assertIsNotNone(marker)
                partial = int(marker[1])
                complete, = [pk for pk, identity in rows if identity]
                self.assertIn((partial, ""), rows)
                self.assertEqual(len(rows), 4)
                status = subprocess.run([sys.executable, "demo.py", "docker-status", "--demo-dir", str(directory)],
                                        cwd=root, capture_output=True, check=True, timeout=60)
                report = json.loads(status.stdout)
                self.assertEqual(report["services"]["matched"], [complete])
                self.assertEqual(report["services"]["unrecorded_containers"], int(kind == "containers"))
                self.assertEqual(report["runs"][run]["running_containers"], 1)
                expected = []
                for pk, _ in rows:
                    allocated = int(pk in (complete, partial))
                    container = int(pk == complete or (pk == partial and kind == "containers"))
                    expected.append({"team_service_id": pk, "networks": allocated, "volumes": allocated,
                                     "containers": container})
                self.assertEqual(report["deployment"], {
                    "instances": expected, "unattributed": {"networks": 0, "volumes": 0, "containers": 0},
                })
            finally:
                # The child has exited. This fixture has a fresh database and four service IDs, 1..4.
                for marker_file in folder.glob(f"ctf-demo-*/{RUN_FILE}"):
                    run = uuid.UUID(marker_file.read_text().strip()).hex
                    names = {demo_instance_name(run, pk) for pk in range(1, 5)}
                    _cleanup_run(client, run, f"ctf-demo-{run}:local", names, existing)
            self.assertEqual(demo_inventory(client.api, run)["runs"], {})

    def test_exit_after_volume_creation(self):
        self.exercise_interruption("volumes")

    def test_exit_after_container_creation_before_registration(self):
        self.exercise_interruption("containers")
