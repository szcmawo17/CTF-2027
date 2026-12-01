"""Exercise the actual CLI, cookie sessions, ephemeral SQLite and socket lifetime."""
import os
import queue
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import skipUnless
from urllib.parse import urljoin, urlsplit

import requests
from django.test import SimpleTestCase


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def browser_process(folder, *options):
    env = dict(os.environ, TMPDIR=str(folder), TMP=str(folder), TEMP=str(folder), PYTHONIOENCODING="utf-8")
    with subprocess.Popen(
        [sys.executable, "-u", "demo.py", "browser", "--no-open", *options], cwd=ROOT, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    ) as process:
        lines = queue.Queue()

        def read_output():
            for line in process.stdout:
                lines.put(line.strip())
            lines.put(None)

        reader = threading.Thread(target=read_output)
        reader.start()
        try:
            accounts = {}
            deadline = time.monotonic() + 90
            while True:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
                if line is None or time.monotonic() > deadline:
                    raise AssertionError("Browser demo did not reach the login prompt")
                if line.startswith(("red-captain  ", "blue-captain  ", "instructor  ")):
                    username, password = line.split()
                    accounts[username] = password
                if line.startswith("Вход в игру: "):
                    yield line.removeprefix("Вход в игру: "), accounts
                    break
        finally:
            try:
                if process.poll() is None:
                    process.stdin.write("\n")
                    process.stdin.flush()
                    process.wait(timeout=30)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                reader.join()
        if process.returncode:
            raise AssertionError(f"Browser demo exited with code {process.returncode}")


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


@skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "Requires opt-in for local HTTP servers")
class BrowserDemoTests(SimpleTestCase):
    def test_live_cli_keeps_instances_until_operator_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with browser_process(folder, "--live") as (login, accounts):
                self.assertEqual(set(accounts), {"instructor", "red-captain", "blue-captain"})
                database, = folder.glob("ctf-demo-*/demo.sqlite3")
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual(db.execute(
                        "SELECT max(name) FROM django_migrations WHERE app='competitions'"
                    ).fetchone()[0], "0020_demo_defense")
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
                    action = re.search(r'action="([^"]+/defense/\d+/)"', player_page.text).group(1)
                    defense = post_form(captain, urljoin(game, action), {})
                    self.assertTrue("Экземпляр подтвердил" in defense.text, "Captain's defense was not confirmed")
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
            self.assertFalse(any(folder.glob("ctf-demo-*")))
            self.assertFalse(any(is_listening(port) for port in [*ports, urlsplit(login).port]))

    def test_default_browser_presents_completed_round_after_services_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with browser_process(folder) as (login, accounts):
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
