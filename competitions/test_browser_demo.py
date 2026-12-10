"""Exercise the actual CLI, cookie sessions, ephemeral SQLite and socket lifetime."""
import csv
import io
import json
import os
import queue
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from urllib.parse import urljoin, urlsplit

import requests
from django.test import SimpleTestCase, TestCase

from .demo_round import advance_schedule
from .game_services import finish_round
from .services import finish_competition
from .test_game_engine import GameFixtures


ROOT = Path(__file__).resolve().parents[1]


def docker_status(*options):
    result = subprocess.run([sys.executable, "demo.py", "docker-status", *options], cwd=ROOT,
                            capture_output=True, check=True, timeout=60)
    return json.loads(result.stdout)["runs"]


@contextmanager
def browser_process(folder, *options, expect_crash=False):
    using_docker = "--docker" in options
    env = dict(os.environ, TMPDIR=str(folder), TMP=str(folder), TEMP=str(folder), PYTHONIOENCODING="utf-8")
    executable = sys.executable
    if expect_crash and os.name == "nt" and sys.prefix != sys.base_prefix:
        # A Windows venv executable launches a second process. Keep a handle
        # to the interpreter serving Django, using the same venv as its launcher.
        executable = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    with subprocess.Popen(
        [executable, "-u", "demo.py", "browser", "--no-open", *options], cwd=ROOT, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    ) as process:
        lines = queue.Queue()
        run_id = None
        cleaned_runs = set()

        def read_output():
            for line in process.stdout:
                line = line.strip()
                cleaned = re.fullmatch(r"Cleanup verified for demo-run ([0-9a-f]{32})", line)
                if cleaned:
                    cleaned_runs.add(cleaned[1])
                lines.put(line)
            lines.put(None)

        reader = threading.Thread(target=read_output)
        reader.start()
        try:
            accounts = {}
            deadline = time.monotonic() + (900 if using_docker else 90)
            while True:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
                if line is None:
                    code = process.wait(timeout=10)
                    raise AssertionError(f"Browser demo exited before login (code {code}, run {run_id})")
                if time.monotonic() > deadline:
                    raise AssertionError(f"Browser demo did not reach the login prompt (run {run_id})")
                started = re.match(r"Docker demo-run ([0-9a-f]{32})\.", line)
                if started:
                    run_id = started[1]
                if line.startswith(("red-captain  ", "blue-captain  ", "instructor  ")):
                    username, password = line.split()
                    accounts[username] = password
                if line.startswith("Вход в игру: "):
                    if using_docker and not run_id:
                        raise AssertionError("Expected a labelled Docker run")
                    if using_docker:
                        expected = {"containers": 4, "running_containers": 4, "volumes": 4, "networks": 4, "images": 1}
                        if docker_status().get(run_id) != expected:
                            raise AssertionError(f"Unexpected live inventory for demo-run {run_id}")
                    yield SimpleNamespace(login=line.removeprefix("Вход в игру: "), accounts=accounts,
                                          process=process, run_id=run_id)
                    break
        finally:
            try:
                if process.poll() is None:
                    process.stdin.write("\n")
                    process.stdin.flush()
                    process.wait(timeout=180 if using_docker else 30)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                reader.join()
        if expect_crash:
            if not process.returncode or run_id in cleaned_runs:
                raise AssertionError("Expected the test demo to exit before its cleanup")
            return
        if process.returncode:
            raise AssertionError(f"Browser demo exited with code {process.returncode} (run {run_id})")
        if using_docker and run_id not in cleaned_runs:
            raise AssertionError(f"Cleanup was not verified for demo-run {run_id}")
        if using_docker and docker_status("--run-id", run_id):
            raise AssertionError(f"Inventory still contains resources for demo-run {run_id}")


def post_form(session, url, fields):
    csrf = next(cookie.value for cookie in session.cookies if cookie.name.startswith("ctf_demo_csrf_"))
    return session.post(url, data={**fields, "csrfmiddlewaretoken": csrf}, timeout=10)


def sign_in(session, login, username, accounts):
    session.trust_env = False
    session.get(login, timeout=5).raise_for_status()
    return post_form(session, login, {"username": username, "password": accounts[username]})


def is_listening(port):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class ScheduleHandoffTests(GameFixtures, TestCase):
    def test_manual_next_round_takes_over_schedule(self):
        finish_round(self.open(), self.organizer)
        manual_round = self.open(number=2)
        self.assertIsNone(advance_schedule(self.competition, self.organizer, 1, 2, 30))
        manual_round.refresh_from_db()
        self.assertEqual(manual_round.state, "open")
        self.assertEqual(self.competition.rounds.count(), 2)

    def test_manual_finish_stops_schedule(self):
        finish_round(self.open(), self.organizer)
        finish_competition(self.competition, self.organizer)
        self.assertIsNone(advance_schedule(self.competition, self.organizer, 1, 2, 30))
        self.assertEqual(self.competition.rounds.count(), 1)


class LiveBrowserScenario:
    def exercise_schedule(self, *options):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with browser_process(folder, "--live", "--rounds", "2", "--round-seconds", "30", *options) as demo:
                login, accounts = demo.login, demo.accounts
                database, = folder.glob("ctf-demo-*/demo.sqlite3")
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    deadline = time.monotonic() + 150
                    while db.execute("SELECT status FROM competitions_competition").fetchone()[0] != "finished":
                        if time.monotonic() >= deadline:
                            self.fail("Scheduled competition did not finish")
                        time.sleep(0.5)
                    rounds = db.execute(
                        "SELECT number, state, checker_backend, started_at, expires_at, finished_at "
                        "FROM competitions_round ORDER BY number"
                    ).fetchall()
                    self.assertEqual([row[:3] for row in rounds], [(1, "finished", "http"), (2, "finished", "http")])
                    self.assertTrue(all(expires <= finished for _, _, _, _, expires, finished in rounds))
                    self.assertGreaterEqual(rounds[1][3], rounds[0][5])
                    self.assertEqual(db.execute(
                        "SELECT state, result, COUNT(*) FROM competitions_checkerjob GROUP BY state, result"
                    ).fetchall(), [("done", "OK", 24)])
                    ports = [row[0] for row in db.execute("SELECT host_port FROM competitions_teamservice")]
                with requests.Session() as organizer:
                    overview = sign_in(organizer, login, "instructor", accounts)
                    overview.raise_for_status()
                    export = organizer.get(urljoin(overview.url, "results.csv"), timeout=5)
                    export.raise_for_status()
                    rows = list(csv.reader(io.StringIO(export.content.decode("utf-8-sig"))))
                    self.assertCountEqual(rows[1:], [[name, "0", "40", "4", "44", "Итоговые"]
                                                     for name in ("Red", "Blue")])
            self.assertFalse(any(folder.glob("ctf-demo-*")))
            self.assertFalse(any(is_listening(port) for port in [*ports, urlsplit(login).port]))

    def exercise_live_round(self, *options):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with browser_process(folder, "--live", *options) as demo:
                login, accounts = demo.login, demo.accounts
                self.assertEqual(set(accounts), {"instructor", "red-captain", "blue-captain"})
                database, = folder.glob("ctf-demo-*/demo.sqlite3")
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual(db.execute(
                        "SELECT max(name) FROM django_migrations WHERE app='competitions'"
                    ).fetchone()[0], "0021_release_archive_runtime")
                    ports = [row[0] for row in db.execute("SELECT host_port FROM competitions_teamservice")]
                self.assertEqual(len(set(ports)), 4)
                self.assertTrue(all(is_listening(port) for port in ports))
                with requests.Session() as organizer, requests.Session() as captain:
                    overview = sign_in(organizer, login, "instructor", accounts)
                    self.assertEqual(overview.status_code, 200)
                    self.assertTrue("Обзор организатора" in overview.text and "Открыт раунд 1" in overview.text)
                    self.assertEqual(overview.text.count('class="badge OK"'), 4)
                    game = urljoin(overview.url, "../game/")
                    player_page = sign_in(captain, login.split("?")[0] + "?next=" + urlsplit(game).path,
                                          "red-captain", accounts)
                    self.assertEqual(player_page.status_code, 200)
                    self.assertEqual(captain.get(overview.url, timeout=5).status_code, 403)
                    defense_forms = re.findall(r'<form[^>]*action="([^"]+/defense/\d+/)"[^>]*>(.*?)</form>',
                                               player_page.text, re.S)
                    action, = [url for url, form in defense_forms if "Применить защиту — Notes" in form]
                    defense = post_form(captain, urljoin(game, action), {})
                    self.assertTrue("Экземпляр подтвердил" in defense.text, "Captain's defense was not confirmed")
                    self.assertTrue('class="badge confirmed"' in defense.text)
                    with requests.Session() as blue:
                        blue_page = sign_in(blue, login.split("?")[0] + "?next=" + urlsplit(game).path,
                                            "blue-captain", accounts)
                        self.assertTrue("Действий защиты пока нет" in blue_page.text)
                    export = urljoin(overview.url, "results.csv")
                    self.assertEqual(captain.get(export, timeout=5).status_code, 403)
                    before = organizer.get(export, timeout=5)
                    before.raise_for_status()
                    rows = list(csv.reader(io.StringIO(before.content.decode("utf-8-sig"))))
                    self.assertEqual([row[4] for row in rows[1:]], ["0", "0"])
                    game_page = organizer.get(game, timeout=5)
                    finish = re.search(r'action="([^"]+/finish/\d+/)"', game_page.text).group(1)
                    self.assertEqual(organizer.post(urljoin(game, finish), timeout=5).status_code, 403)
                    self.assertEqual(post_form(organizer, urljoin(game, finish), {}).status_code, 200)
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        updated = organizer.get(overview.url, timeout=5)
                        if "Завершён раунд 1" in updated.text:
                            break
                        time.sleep(0.2)
                    self.assertTrue("Завершён раунд 1" in updated.text, "Worker did not finalize the live round")
                    self.assertEqual(updated.text.count('class="badge OK"'), 12)
                    scores = organizer.get(urljoin(game, "../scores/"), timeout=5)
                    self.assertEqual(scores.text.count('class="total">22<'), 2)
                    after = organizer.get(export, timeout=5)
                    after.raise_for_status()
                    rows = list(csv.reader(io.StringIO(after.content.decode("utf-8-sig"))))
                    self.assertCountEqual(rows[1:], [[name, "0", "20", "2", "22", "Предварительные"]
                                                     for name in ("Red", "Blue")])
            self.assertFalse(any(folder.glob("ctf-demo-*")))
            self.assertFalse(any(is_listening(port) for port in [*ports, urlsplit(login).port]))


@skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "Requires opt-in for disposable Docker resources")
class DockerBrowserTests(LiveBrowserScenario, SimpleTestCase):
    def test_inventory_matches_preserved_database_after_demo_process_exit(self):
        import docker
        from .demo_docker import _cleanup_run
        from .demo_inventory import LOCAL_ENGINE, demo_registrations

        with tempfile.TemporaryDirectory() as temporary, closing(docker.DockerClient(base_url=LOCAL_ENGINE)) as client:
            folder = Path(temporary)
            existing = {c.id for c in client.containers.list(all=True, sparse=True)}
            with browser_process(folder, "--live", "--docker", expect_crash=True) as demo:
                directory, = folder.glob("ctf-demo-*")
                run, rows = demo_registrations(directory)
                self.assertEqual(run, demo.run_id)
                self.assertEqual(len(rows), 4)
                names = {f"ctf-demo-{run}-{pk}" for pk, _ in rows}
                tag = f"ctf-demo-{run}:local"
                try:
                    demo.process.kill()
                    demo.process.wait(timeout=30)
                    self.assertFalse(is_listening(urlsplit(demo.login).port))
                    database = directory / "demo.sqlite3"
                    before = database.read_bytes()
                    result = subprocess.run([sys.executable, "demo.py", "docker-status", "--demo-dir", str(directory)],
                                            cwd=ROOT, capture_output=True, check=True, timeout=60)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["run_id"], run)
                    self.assertEqual(report["runs"][run]["running_containers"], 4)
                    self.assertEqual(report["services"], {
                        "matched": [pk for pk, _ in rows], "missing": [], "unassigned": [],
                        "label_mismatch": [], "unrecorded_containers": 0,
                    })
                    self.assertTrue(before == database.read_bytes(), "Diagnostic changed the demo database")
                finally:
                    if demo.process.poll() is not None:
                        _cleanup_run(client, run, tag, names, existing)
            self.assertEqual(docker_status("--run-id", run), {})

    def test_busy_volume_leaves_only_the_protected_instance(self):
        import docker
        from .demo_docker import DemoCleanupError, _cleanup_run, docker_instances
        from .demo_inventory import LOCAL_ENGINE, RUN_LABEL, demo_inventory

        with closing(docker.DockerClient(base_url=LOCAL_ENGINE, timeout=30)) as client:
            with docker_instances() as launch:
                # Both instances belong to this temporary fixture. Keep one
                # container during the first pass so Docker refuses its busy volume.
                containers = []
                for pk in (1, 2):
                    service = SimpleNamespace(pk=pk, service=SimpleNamespace(runtime="training_http"))
                    endpoint = SimpleNamespace(team_service_id=pk, instance_id=uuid.uuid4())
                    identity, _ = launch(service, endpoint, secrets.token_hex(32))
                    containers.append(client.containers.get(identity))
                protected = containers[0]
                run = protected.labels[RUN_LABEL]
                tag = f"ctf-demo-{run}:local"
                names = {container.name for container in containers}
                with self.assertRaises(docker.errors.APIError) as busy:
                    client.volumes.get(protected.name).remove()
                self.assertEqual(busy.exception.status_code, 409)
                with self.assertRaisesRegex(DemoCleanupError, "volumes=1"):
                    _cleanup_run(client, run, tag, names, {protected.id})
                counts = demo_inventory(client.api, run)["runs"][run]
                for kind in ("running_containers", "containers", "volumes", "networks"):
                    self.assertEqual(counts[kind], 1, kind)
                protected.reload()
                self.assertEqual(protected.status, "running")
            self.assertEqual(demo_inventory(client.api, run)["runs"], {})

    def test_scheduled_rounds_finish_on_deadlines(self):
        self.exercise_schedule("--docker")

    def test_live_containers_serve_round_until_operator_exit(self):
        self.exercise_live_round("--docker")


@skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "Requires opt-in for local HTTP servers")
class BrowserDemoTests(LiveBrowserScenario, SimpleTestCase):
    def test_scheduled_rounds_finish_on_deadlines(self):
        self.exercise_schedule()

    def test_live_cli_keeps_instances_until_operator_exit(self):
        self.exercise_live_round()

    def test_default_browser_presents_completed_round_after_services_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with browser_process(folder) as demo:
                login, accounts = demo.login, demo.accounts
                self.assertEqual(set(accounts), {"red-captain", "blue-captain"})
                with requests.Session() as captain:
                    page = sign_in(captain, login, "red-captain", accounts)
                    self.assertEqual(page.status_code, 200)
                    self.assertTrue("Завершён" in page.text)
                    scores = captain.get(urljoin(page.url, "../scores/"), timeout=5)
                    self.assertTrue('class="total">32<' in scores.text and 'class="total">12<' in scores.text)
                database, = folder.glob("ctf-demo-*/demo.sqlite3")
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    ports = [row[0] for row in db.execute("SELECT host_port FROM competitions_teamservice")]
                self.assertEqual(len(ports), 4)
                self.assertFalse(any(is_listening(port) for port in ports))
            self.assertFalse(any(folder.glob("ctf-demo-*")))
            self.assertFalse(is_listening(urlsplit(login).port))
