"""Opt-in ordinary tournament on a private file database shared by OS processes."""
import io
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from unittest.mock import patch


@unittest.skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "Disposable Docker only")
class AutomaticDockerTests(unittest.TestCase):
    def test_scheduled_competition(self):
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, DJANGO_SETTINGS_MODULE="config.demo_settings", CTF_DEMO_DIR=folder,
                       DJANGO_SECRET_KEY=secrets.token_hex(48))
            subprocess.run([sys.executable, "-u", "-m", __name__], env=env, check=True, timeout=420)

    def tournament(self):
        import docker
        from django.conf import settings
        from django.contrib.auth.models import Permission, User
        from django.core.management import call_command, CommandError
        from django.test import Client
        from django.urls import reverse
        from .demo_docker import build_image
        from .demo_inventory import LOCAL_ENGINE, RUN_LABEL
        from .demo_round import verify_private_storage
        from .game_services import audit_scores, scoreboard
        from .managed_instances import instances, registered_container
        from .models import CheckerJob, Competition, Service, Team
        from .training_infrastructure import RUNTIME_IMAGES

        self.assertEqual(settings.DATABASES["default"]["NAME"], settings.DEMO_DIR / "demo.sqlite3")
        settings.MANAGED_ACCESS = True
        call_command("migrate", interactive=False, verbosity=0)
        call_command("init_checker_key", str(settings.CHECKER_KEY_FILE))

        def login(user):
            browser = Client(enforce_csrf_checks=True)
            browser.force_login(user)
            return browser

        def post(browser, url, **data):
            data["csrfmiddlewaretoken"] = browser.cookies[settings.CSRF_COOKIE_NAME].value
            self.assertEqual(browser.post(url, data).status_code, 302)

        organizer = User.objects.create(username="host", is_staff=True)
        organizer.user_permissions.add(*Permission.objects.filter(codename__in=["add_competition", "change_competition"]))
        host = login(organizer)
        create = reverse("competition_create")
        host.get(create)
        services = [Service.objects.create(name=runtime, runtime=runtime) for runtime in Service.HTTP_RUNTIMES]
        post(host, create, name="Field Cup", description="Automatic", automatic="on", round_count=3,
             round_seconds=45, stop_after_finish="on", services=[s.pk for s in services])
        game = Competition.objects.get()
        self.assertTrue(game.automatic)

        def action(operation):
            post(host, reverse("competition_transition", args=[game.pk, operation]))

        action("register")
        captains = {}
        for name in ("North", "South"):
            browser = Client(enforce_csrf_checks=True)
            browser.get(reverse("signup"))
            password = secrets.token_urlsafe(24)
            post(browser, reverse("signup"), username=name, password1=password, password2=password)
            browser.get(reverse("team_create"))
            post(browser, reverse("team_create"), name=name)
            team = Team.objects.get(name=name)
            browser.get(reverse("competition_detail", args=[game.pk]))
            post(browser, reverse("competition_register_team", args=[game.pk, team.pk]))
            captains[name] = browser

        def wait_until(predicate):
            deadline = time.monotonic() + 85
            while not predicate():
                if time.monotonic() > deadline:
                    self.fail("Timed out waiting for the worker")
                time.sleep(.5)

        def tick():
            subprocess.run([sys.executable, "manage.py", "run_scheduler", "--once"], check=True, timeout=65)

        tag_id = uuid.uuid4().hex
        tag = f"ctf-test-{tag_id}:local"
        with closing(docker.DockerClient(base_url=LOCAL_ENGINE)) as client:
            image = build_image(client, tag_id, tag)
            self.assertEqual(image.labels[RUN_LABEL], tag_id)
            worker = scheduler = None
            try:
                # Only image tags are test-specific. Launch uses the production SDK path.
                with patch.dict(RUNTIME_IMAGES, {runtime: tag for runtime in Service.HTTP_RUNTIMES}):
                    action("start")
                game.refresh_from_db()
                self.assertEqual(game.status, "running")
                self.assertEqual(instances(game).count(), 6)
                verify_private_storage(instances(game))
                overview = host.get(reverse("organizer_overview", args=[game.pk]))
                self.assertIn("по меткам · 6", overview.content.decode())
                def verify_resources(state):
                    report = io.StringIO()
                    call_command("competition_resources", game.pk, stdout=report)
                    self.assertEqual(report.getvalue().count("verification " + state), 6)
                    self.assertNotIn("Manual review", report.getvalue())

                verify_resources("running")
                with self.assertRaises(CommandError):
                    call_command("competition_resources", game.pk, remove_stopped=str(game.current_launch_attempt_id))
                urls = {}
                for item in instances(game):
                    name = item.participation.team.name
                    url = reverse("team_app", args=[game.pk, item.pk])
                    urls[name, item.service.runtime] = url
                    self.assertEqual(captains[name].get(url).status_code, 200)
                    other = captains["North" if name == "South" else "South"]
                    self.assertEqual(other.get(url).status_code, 404)
                    self.assertEqual(captains[name].get(url + "checker/health").status_code, 404)
                    self.assertEqual(host.get(url).status_code, 403)
                    self.assertEqual(Client().get(url).status_code, 302)
                north = captains["North"]
                notes = urls["North", "training_http"]
                catalog = urls["North", "catalog_http"]
                releases = urls["North", "release_http"]
                self.assertIn("Личный блокнот", north.get(notes + "memos").content.decode())
                self.assertIn("624 г", north.get(catalog + "compare?name=Atlas&name=Pocket+compass&qty=2&qty=3").content.decode())
                self.assertEqual(north.get(releases + "downloads/field-guide.txt").content, b"Field guide, edition 1\n")
                def memo(action, **fields):
                    fields["csrfmiddlewaretoken"] = north.cookies[settings.CSRF_COOKIE_NAME].value
                    return north.post(notes + "memos/" + action, fields)

                owner = re.search(rb"<code>([0-9a-f]{64})</code>", memo("save", body="Sample note").content)
                self.assertIsNotNone(owner)
                key = owner[1].decode()
                self.assertIn(b"Sample note", memo("read", key=key).content)
                for item in instances(game):
                    target = registered_container(client, item)
                    network = client.networks.get(target.name)
                    self.assertEqual(network.attrs["Options"]["com.docker.network.bridge.enable_ip_masquerade"], "false")
                    self.assertEqual(set(network.attrs["Containers"]), {target.id})
                    check = "import os; assert os.getuid()==10001 and not any(map(os.path.exists, ['/var/run/docker.sock','/app/db.sqlite3']))"
                    self.assertEqual(target.exec_run(["python", "-c", check]).exit_code, 0)
                archive = instances(game).get(service__runtime="release_http", participation__team__name="South")
                container = registered_container(client, archive)

                def check_publications(current, protected):
                    # Check visibility in the listings only. No document, stamp or submission is needed.
                    guest = captains["South"]
                    screen = guest.get(reverse("game_detail", args=[game.pk])).content.decode()
                    flags = current.flags.filter(team_service__participation__team__name="North")
                    self.assertEqual(flags.count(), 3)
                    for flag in flags.select_related("team_service__service"):
                        path = reverse("opponent_app", args=[game.pk, flag.pk])
                        self.assertIn(path, screen)
                        self.assertEqual(north.get(path).status_code, 404)
                        page = guest.get(path)
                        self.assertEqual(page.status_code, 200)
                        runtime = flag.team_service.service.runtime
                        if runtime == "training_http":
                            self.assertIn(path + "shared/", page.content.decode())
                            listing = guest.get(path + "shared/")
                            link = "brief/"
                        elif runtime == "catalog_http":
                            self.assertIn(path + "lookup/", page.content.decode())
                            sku = re.search(rb"<code>(lot-[0-9a-f]{8})</code>", page.content)
                            self.assertIsNotNone(sku)
                            listing = guest.get(path + "lookup/", {"ref": sku[1].decode()})
                            link = "lot/"
                        else:
                            listing = page
                            link = "manifest/"
                        self.assertEqual(listing.status_code, 200)
                        self.assertEqual(path + link in listing.content.decode(), not protected)
                    print("Guest listings", current.number, "restricted" if protected else "visible", flush=True)

                worker = subprocess.Popen([sys.executable, "manage.py", "checker_worker", "--watch", "--max-jobs", "54"])
                from .scheduler import recent_processes
                wait_until(lambda: "worker" in recent_processes())
                tick()
                for number in range(1, 4):
                    wait_until(lambda: game.rounds.filter(number=number).exists())
                    current = game.rounds.get(number=number)
                    wait_until(lambda: current.flags.filter(state="installed").count() == 6)
                    if number == 1:
                        action("pause")
                        check_publications(current, protected=False)
                    if number == 2:
                        for item in instances(game).filter(participation__team__name="North"):
                            post(captains["North"], reverse("game_apply_defense", args=[game.pk, item.pk]))
                            self.assertTrue(item.checker_endpoint.defense_actions.filter(state="confirmed").exists())
                        self.assertEqual(memo("share", key=key).status_code, 403)
                        self.assertIn(b"Sample note", memo("read", key=key).content)
                        self.assertEqual(memo("delete", key=key).status_code, 200)
                        self.assertIn("Atlas", north.get(catalog + "?q=atlas").content.decode())
                        self.assertEqual(north.get(releases + "SHA256SUMS").status_code, 200)
                    if number >= 2:
                        check_publications(current, protected=True)
                    if number == 2:
                        change = """import sqlite3
with sqlite3.connect('/data/notes.sqlite3') as db:
    db.execute("UPDATE releases SET body=? WHERE name='field-guide.txt'", (b'changed sample',))
"""
                        self.assertEqual(container.exec_run(["python", "-c", change]).exit_code, 0)
                    wait_until(lambda: game.rounds.filter(number=number, state="finished").exists())
                    jobs = CheckerJob.objects.filter(flag__round=current, state="done")
                    self.assertEqual(jobs.count(), 18)
                    self.assertEqual(jobs.filter(result="OK").count(), 17 if number == 2 else 18)
                    self.assertEqual(jobs.filter(operation="put_flag", result="OK").count(), 6)
                    self.assertEqual(jobs.filter(operation="get_flag", result="OK").count(), 6)
                    if number == 2:
                        self.assertTrue(jobs.filter(flag__team_service=archive, operation="check_service",
                                                    result="MUMBLE", error_code="manifest").exists())
                        self.assertEqual(container.exec_run(["python", "-m", "training_service.releases", "restore"]).exit_code, 0)
                        post(captains["South"], reverse("game_apply_defense", args=[game.pk, archive.pk]))
                        self.assertTrue(archive.checker_endpoint.defense_actions.filter(state="confirmed").exists())
                    self.assertTrue(audit_scores(game)["ok"])
                    page = north.get(reverse("game_detail", args=[game.pk]))
                    self.assertIn("Последние проверки команды", page.content.decode())
                    self.assertNotIn("127.0.0.1:", page.content.decode())
                    totals = {r["team"].name: r["total"] for r in scoreboard(game)}
                    self.assertEqual(totals, {"North": 33 * number, "South": 33 * number - int(number >= 2)})
                    print("Round", number, totals, flush=True)
                    if number == 1:
                        tick()
                        self.assertEqual(game.rounds.count(), 1)
                        action("resume")
                        scheduler = subprocess.Popen([sys.executable, "manage.py", "run_scheduler", "--competition", str(game.pk)])
                self.assertEqual(worker.wait(timeout=15), 0)
                self.assertEqual(scheduler.wait(timeout=75), 0)
                game.refresh_from_db()
                self.assertEqual((game.status, game.shutdown_state), ("finished", "stopped"))
                for (team, runtime), url in urls.items():
                    self.assertEqual(captains[team].get(url).status_code, 404)
                for service in instances(game):
                    self.assertEqual(registered_container(client, service).status, "exited")
                verify_resources("stopped")
                with self.assertRaises(CommandError):
                    call_command("competition_resources", game.pk, remove_stopped=str(uuid.uuid4()))
                call_command("competition_resources", game.pk, remove_stopped=str(game.current_launch_attempt_id))
                verify_resources("missing")
                self.assertEqual(CheckerJob.objects.filter(flag__round__competition=game).count(), 54)
                ranking = Client().get(reverse("game_scoreboard", args=[game.pk]))
                self.assertIn("Итоговый", ranking.content.decode())
                self.assertTrue(audit_scores(game)["ok"])
            finally:
                for process in (scheduler, worker):
                    if process and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=15)
                game.refresh_from_db()
                if game.current_launch_attempt_id:
                    run = game.current_launch_attempt_id.hex
                    selector = {"label": f"ctf.launch={run}"}
                    for collection, options in ((client.containers, {"all": True}), (client.networks, {}), (client.volumes, {})):
                        for resource in collection.list(filters=selector, **options):
                            self.assertTrue(resource.name.startswith(f"ctf-game-{run}-"))
                            if isinstance(resource, docker.models.containers.Container):
                                resource.stop(timeout=5)
                            resource.remove()
                        self.assertFalse(collection.list(filters=selector, **options))
                    print("Verified cleanup", run)
                client.images.remove(tag, noprune=True)


if __name__ == "__main__":
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "config.demo_settings" or os.environ.get("CTF_RUN_DOCKER_INTEGRATION") != "1":
        raise SystemExit("Requires the opt-in Docker test harness.")
    import django
    django.setup()
    from django.db import connections
    try:
        AutomaticDockerTests().tournament()
    finally:
        connections.close_all()
