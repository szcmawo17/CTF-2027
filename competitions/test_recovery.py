"""Recovery drills are run on fresh managed installations in separate processes."""
import hashlib
import os
import secrets
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from config.local_storage import SetupError
from platform_local import archive_password, operator_lock
from .test_platform_local import LocalInstallationCase


# The CLI has no noninteractive password option. Stub the terminal only in the test child.
TERMINAL = """
from unittest.mock import patch
import sys
import platform_local
phrase = sys.stdin.readline().rstrip()
with patch('platform_local.interactive_terminal', return_value=True), patch('platform_local.getpass', return_value=phrase):
    try:
        platform_local.main()
    except platform_local.SetupError as error:
        raise SystemExit(str(error)) from None
"""


class RecoveryTests(LocalInstallationCase):
    def setUp(self):
        super().setUp()
        self.archive = self.root.parent / "cup.ctfbak"
        self.target = self.root.parent / "recovered"
        self.password = secrets.token_urlsafe(32)
        self.login_password = secrets.token_urlsafe(24)
        self.cli("init")

    def invoke(self, action, *, home=None, password=None, ok=True, archive=None):
        args = [sys.executable, "-X", "utf8", "-c", TERMINAL, action, archive or self.archive]
        if action == "restore":
            args.extend(["--target", self.target])
        result = subprocess.run(args, env=dict(self.env, CTF_LOCAL_HOME=str(home or self.root)),
                                input=(password or self.password).encode(), capture_output=True, timeout=60)
        output = result.stdout + result.stderr
        self.assertFalse(self.password.encode() in output)
        self.assertEqual(result.returncode == 0, ok, output)
        return output

    def test_refuse_overwrite_and_concurrent_launcher(self):
        with patch.dict(os.environ, CTF_LOCAL_HOME=str(self.root)), operator_lock():
            self.assertIn(b"already has a launcher", self.invoke("backup", ok=False))
        self.assertFalse(self.archive.exists())
        self.assertIn(b"outside the repository", self.invoke("backup", ok=False, archive=Path.cwd() / "x.ctfbak"))
        self.assertIn(b"outside the installation", self.invoke("backup", ok=False, archive=self.root / "x.ctfbak"))
        self.invoke("backup")
        before = self.archive.read_bytes()
        self.assertIn(b"Destination exists", self.invoke("backup", ok=False))
        self.assertTrue(before == self.archive.read_bytes())
        self.target.mkdir()
        (self.target / "keep").write_text("untouched")
        self.assertIn(b"Destination exists", self.invoke("restore", ok=False))
        self.assertEqual((self.target / "keep").read_text(), "untouched")

    def test_damaged_archive_and_wrong_passphrase_do_not_publish_any_files(self):
        self.invoke("backup")
        original = self.archive.read_bytes()
        self.assertFalse(b"SQLite format 3" in original)
        for key in ("django.key", "checker.key"):
            self.assertFalse((self.root / key).read_bytes() in original)
        self.assertIn(b"authentication failed", self.invoke("restore", password=secrets.token_urlsafe(32), ok=False))
        for data in (original[:20], original[:-1], original + b"extra",
                     original[:51] + bytes([original[51] ^ 1]) + original[52:]):
            self.archive.write_bytes(data)
            self.invoke("restore", ok=False)
            self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.parent.glob("ctf-recovery-*")))

    def test_no_passphrase_in_arguments_and_no_echo_fallback(self):
        self.assertIn(b"interactive terminal", self.cli("backup", self.archive, ok=False))
        if os.name == "nt":
            result = subprocess.run(self.command + ["backup", self.archive], env=self.env,
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            self.assertIn(b"interactive terminal", result.stderr)
        with patch("platform_local.interactive_terminal", return_value=True):
            with patch("platform_local.getpass", return_value="short"):
                with self.assertRaises(SetupError):
                    archive_password(confirm=True)
            with patch("platform_local.getpass", side_effect=[self.password, "different"]):
                with self.assertRaises(SetupError):
                    archive_password(confirm=True)
        self.assertFalse(self.archive.exists())

    def test_snapshot_includes_committed_wal_and_rejects_pending_migrations(self):
        with closing(sqlite3.connect(self.root / "platform.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE competitions_service SET description='committed in WAL'")
            db.commit()
            self.invoke("backup")
            self.invoke("restore")
            with closing(sqlite3.connect(self.target / "platform.sqlite3")) as recovered:
                rows = recovered.execute("SELECT description FROM competitions_service").fetchall()
                self.assertEqual(rows, [("committed in WAL",)] * 3)
                recovered.execute("INSERT INTO django_migrations (app, name, applied) "
                                  "VALUES ('competitions', '9999_unknown', CURRENT_TIMESTAMP)")
                recovered.commit()
            self.assertIn(b"Unknown migrations", self.invoke("backup", home=self.target,
                          archive=self.root.parent / "future.ctfbak", ok=False))
            db.execute("DELETE FROM django_migrations WHERE app='competitions' AND name LIKE '0023%'")
            db.commit()
            invalid = self.root.parent / "old.ctfbak"
            self.assertIn(b"Pending migrations", self.invoke("backup", archive=invalid, ok=False))
            self.assertFalse(invalid.exists())

    def fixture(self, home, action):
        script = ("import django; django.setup(); "
                  "from competitions.test_recovery import tournament_drill; "
                  "tournament_drill(" + repr(action) + ")")
        env = dict(self.env, CTF_LOCAL_HOME=str(home), DJANGO_SETTINGS_MODULE="config.local_settings")
        return subprocess.run([sys.executable, "-X", "utf8", "-c", script], env=env, check=True,
                              input=self.login_password.encode(), stdout=subprocess.PIPE,
                              timeout=180).stdout.splitlines()[-1]

    @unittest.skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "Requires loopback services")
    def test_tournament_survives_loss_of_source_installation(self):
        result = self.fixture(self.root, "play")
        before = self.cli("audit").splitlines()[-1]
        self.assertIn(b"finished=1 rounds=3 endpoints=6 jobs=54 captures=1 events=35", before)
        source = self.root / "platform.sqlite3"
        digest = hashlib.sha256(source.read_bytes()).digest()
        saved = self.invoke("backup")
        self.assertEqual(saved.splitlines()[-1], before)
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), digest)
        with closing(sqlite3.connect(source)) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM django_session").fetchone()[0], 0)
            self.assertGreater(db.execute("SELECT COUNT(*) FROM competitions_processheartbeat").fetchone()[0], 0)

        # Neither command can use the original installation or the development database.
        missing = self.root.parent / "missing"
        self.assertEqual(self.invoke("verify-backup", home=missing).splitlines()[-1], before)
        self.assertFalse(missing.exists())
        self.assertFalse(self.target.exists())
        restored = self.invoke("restore", home=missing)
        self.assertEqual(restored.splitlines()[-1], before)
        self.assertFalse(missing.exists())
        self.assertCountEqual([path.name for path in self.target.iterdir()],
                              ["platform.sqlite3", "django.key", "checker.key"])
        for key in ("django.key", "checker.key"):
            self.assertTrue((self.root / key).read_bytes() == (self.target / key).read_bytes())
        with closing(sqlite3.connect(self.target / "platform.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM django_session").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM competitions_processheartbeat").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM competitions_defenseaction "
                                        "WHERE state='confirmed'").fetchone()[0], 3)
        self.assertEqual(self.fixture(self.target, "read"), result)
        self.env["CTF_LOCAL_HOME"] = str(self.target)
        self.assertEqual(self.cli("audit").splitlines()[-1], before)
        print("Recovered tournament: 43:23, 76:55, 109:88. Public totals, CSV and 54 jobs match.", flush=True)

        # Replace only a disposable copy's checker key with a different, valid key.
        from cryptography.fernet import Fernet
        (self.target / "checker.key").write_bytes(Fernet.generate_key())
        self.assertIn(b"matching checker key", self.cli("audit", ok=False))


def tournament_drill(action):
    """Run inside a fresh managed test installation. No Docker or external endpoints."""
    from django.conf import settings
    from django.contrib.auth.models import Permission, User
    from django.core.management import call_command
    from django.db import connections
    from django.test import Client
    from django.urls import reverse

    from .checker_protocol import LOCAL_CONCURRENCY
    from .checker_secrets import unseal
    from .defense_services import apply_defense
    from .demo_round import localhost_instances, provision_demo_service
    from .game_services import finish_round, open_round, scoreboard, submit_flag
    from .models import CheckerJob, Competition, Service, TeamService
    from .participation_services import register_team
    from .scheduler import heartbeat
    from .services import create_team_services, finish_competition, open_registration, start_competition
    from .team_services import create_team

    check = unittest.TestCase()
    password = sys.stdin.readline().rstrip()
    check.assertTrue(password and os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1")
    if action == "play":
        check.assertEqual(Competition.objects.count(), 0)
        host = User.objects.create_user(username="organizer", is_staff=True, password=password)
        host.user_permissions.add(Permission.objects.get(codename="change_competition"))
        game = Competition.objects.create(name="Recovery Cup")
        game.services.set(Service.objects.all())
        open_registration(game, host)
        for name in ("North", "South"):
            captain = User.objects.create_user(username=name)
            register_team(game, create_team(name, captain), captain)
        north = User.objects.get(username="North")
        with localhost_instances(settings.LOCAL_HOME) as launch:
            def deploy(current):
                create_team_services(current)
                for instance in TeamService.objects.all():
                    provision_demo_service(instance, launch)

            game = start_competition(game, host, deploy=deploy)
            for service in TeamService.objects.filter(participation__team__name="North"):
                apply_defense(game.pk, service.pk, north)
            notes = TeamService.objects.get(participation__team__name="South", service__runtime="training_http")
            storage = settings.LOCAL_HOME / f"{notes.checker_endpoint.instance_id}.sqlite3"
            for number, totals in enumerate(([43, 23], [76, 55], [109, 88]), 1):
                current = open_round(game, host, number=number, backend="http")
                if number == 1:
                    # Synthetic scoring fixture only. No application attack is performed.
                    flag = current.flags.get(team_service=notes)
                    sample = unseal(flag.material.ciphertext, f"flag:{flag.pk}")
                call_command("checker_worker", max_jobs=6, concurrency=LOCAL_CONCURRENCY)
                if number == 1:
                    check.assertTrue(submit_flag(game, north, sample).accepted)
                    check.assertFalse(submit_flag(game, north, sample).accepted)
                    del sample
                if number > 1:
                    with closing(sqlite3.connect(storage)) as db, db:
                        db.execute("UPDATE public_notes SET body=? WHERE id=0",
                                   ("Unavailable" if number == 2 else "Welcome to Notes",))
                finish_round(current, host)
                call_command("checker_worker", max_jobs=12, concurrency=LOCAL_CONCURRENCY)
                check.assertEqual([row["total"] for row in scoreboard(game)], totals)
            finish_competition(game, host)
        TeamService.objects.update(status="stopped")
        heartbeat("worker")

    game = Competition.objects.get()
    browser = Client(HTTP_HOST="127.0.0.1")
    public = browser.get(reverse("game_scoreboard", args=[game.pk]))
    check.assertEqual(public.status_code, 200)
    for total in (109, 88):
        check.assertIn(f'class="total">{total}</td>'.encode(), public.content)
    check.assertTrue(browser.login(username="organizer", password=password))
    csv = browser.get(reverse("organizer_scores_csv", args=[game.pk]))
    check.assertEqual(csv.status_code, 200)
    check.assertIn(b"North,10,90,9,109,", csv.content)
    check.assertIn(b"South,0,80,8,88,", csv.content)
    jobs = list(CheckerJob.objects.order_by("pk").values_list("pk", "operation", "result", "error_code", "attempts"))
    check.assertEqual(len(jobs), 54)
    check.assertEqual(sum(row[2] == "MUMBLE" and row[3] == "public_detail" for row in jobs), 1)
    connections.close_all()
    print(hashlib.sha256(csv.content + repr(jobs).encode()).hexdigest())
