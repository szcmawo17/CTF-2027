"""Use a private installation, never a developer's settings, images or database."""
import http.client
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from config import local_storage


class LocalInstallationCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "installation"
        self.env = dict(os.environ, CTF_LOCAL_HOME=str(self.root), PYTHONUTF8="1")
        self.command = [sys.executable, "-u", str(Path(__file__).resolve().parents[1] / "platform_local.py")]

    def cli(self, *args, ok=True):
        result = subprocess.run(self.command + list(args), env=self.env, input=b"",
                                capture_output=True, timeout=40)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout + result.stderr


class LocalInstallationTests(LocalInstallationCase):
    def test_worker_can_spawn_http_child_with_stop_pipe_open(self):
        # A blocking read on the Windows pipe used to stall spawn until its
        # entire HTTP budget elapsed. This probe uses no network or credentials.
        script = """
import threading
from platform_local import listen_for_stop
from competitions.checker_http import bounded_http
stop = threading.Event()
monitor = threading.Thread(target=listen_for_stop, args=(stop,), daemon=True)
monitor.start()
assert not stop.wait(.25)
result = bounded_http({})
print(result.code, flush=True)
assert stop.wait(10)
"""
        with subprocess.Popen([sys.executable, "-u", "-c", script], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, env=self.env) as probe:
            result = probe.stdout.readline()
            probe.stdin.close()
            self.assertEqual(probe.wait(timeout=15), 0)
            self.assertEqual(result.strip(), b"checker")

    def test_launcher_refuses_unbounded_concurrency(self):
        for value in ("0", "9"):
            self.assertIn(b"--checker-concurrency", self.cli("start", "--checker-concurrency", value, ok=False))

    def test_keys_and_catalog_are_stable_and_migrations_explicit(self):
        self.cli("init")
        keys = [self.root / name for name in ("django.key", "checker.key")]
        before = [key.read_bytes() for key in keys]
        self.cli("init")
        self.assertTrue(all(key.read_bytes() == value for key, value in zip(keys, before)))
        with closing(sqlite3.connect(self.root / "platform.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT runtime FROM competitions_service ORDER BY runtime").fetchall(),
                             [("catalog_http",), ("release_http",), ("training_http",)])
            db.execute("DELETE FROM django_migrations WHERE app='competitions' AND name LIKE '0023%'")
            db.commit()
        self.assertIn(b"Pending migrations", self.cli("start", ok=False))
        keys[1].rename(self.root / "unavailable")
        self.assertIn(b"missing", self.cli("init", ok=False))
        self.assertFalse(keys[1].exists())

    def test_refuse_repository_and_invalid_keys(self):
        with patch.dict(os.environ, CTF_LOCAL_HOME=str(Path(__file__).resolve().parent)):
            with self.assertRaises(local_storage.SetupError):
                local_storage.directory()
        with patch.dict(os.environ, CTF_LOCAL_HOME=str(self.root)):
            local_storage.initialize()
            (self.root / "checker.key").write_bytes(b"invalid")
            with self.assertRaises(local_storage.SetupError):
                local_storage.initialize()

    def test_create_organizer_with_minimal_permissions(self):
        self.cli("init")
        # Exercise the same interactive creation path with an ephemeral password.
        script = """
import secrets, sys
from unittest.mock import patch
from platform_local import main
with patch.object(sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value='organizer'), \\
     patch('platform_local.getpass', return_value=secrets.token_urlsafe(36)):
    main()
from django.contrib.auth.models import User
actor = User.objects.get()
assert actor.is_staff and not actor.is_superuser
assert actor.get_all_permissions() == {'competitions.add_competition', 'competitions.change_competition'}
"""
        subprocess.run([sys.executable, "-c", script, "organizer"], env=self.env, check=True, timeout=30)

    @unittest.skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "Disposable Docker only")
    def test_managed_processes(self):
        import docker
        from .demo_docker import build_image
        from .demo_inventory import LOCAL_ENGINE, RUN_LABEL

        self.cli("init")
        run = uuid.uuid4().hex
        tag = f"ctf-launcher-{run}:local"
        self.env["CTF_TRAINING_IMAGE"] = tag
        with closing(docker.DockerClient(base_url=LOCAL_ENGINE)) as client:
            self.assertIn(b"image tags", self.cli("check", ok=False))
            image = build_image(client, run, tag)
            self.assertEqual(image.labels[RUN_LABEL], run)
            try:
                self.cli("check")
                with socket.socket() as busy:
                    busy.bind(("127.0.0.1", 0))
                    busy.listen()
                    port = busy.getsockname()[1]
                    command = self.command + ["start", "--port", str(port)]
                    # Keep stdin open so the launcher detects its failed web child.
                    with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT) as failed:
                        self.assertNotEqual(failed.wait(timeout=55), 0)
                        self.assertIn(b"web exited", failed.stdout.read())
                with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT) as process:
                    try:
                        deadline = time.monotonic() + 55
                        while time.monotonic() < deadline:
                            line = process.stdout.readline()
                            if not line or b"worker and scheduler reporting" in line:
                                break
                        self.assertIn(b"worker and scheduler reporting", line)
                        self.assertIn(b"already has a launcher", self.cli("start", ok=False))
                        for path in ("/accounts/login/", "/static/team-app/team-service.css"):
                            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as browser:
                                browser.request("GET", path)
                                response = browser.getresponse()
                                self.assertEqual(response.status, 200)
                                self.assertTrue(response.read())
                    finally:
                        process.communicate(input=b"\n", timeout=40)
                self.assertEqual(process.returncode, 0)
                for role in ("web", "worker", "scheduler"):
                    log = (self.root / f"{role}.log").read_text(encoding="utf-8")
                    self.assertIn(f"Stopped {role}", log)
                    for filename in ("django.key", "checker.key"):
                        self.assertFalse((self.root / filename).read_text() in log)
                self.cli("init")
            finally:
                if client.images.get(tag).id == image.id:
                    client.images.remove(tag, noprune=True)
