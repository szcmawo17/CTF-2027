import os
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.db import OperationalError, connections
from django.urls import reverse
from django.utils import timezone

from .demo_round import localhost_instances, provision_demo_service, verify_private_storage
from .game_services import audit_scores
from .models import CheckerJob, Competition, ScoreEvent, Service, TeamService
from .services import save_competition_setup
from .test_lifecycle import LifecycleFixtures


def permission(codename):
    return Permission.objects.get(content_type__app_label="competitions", codename=codename)


class TournamentManagementTests(LifecycleFixtures, TestCase):
    def test_staff_and_change_permission_required_add_permission_is_separate(self):
        create = reverse("competition_create")
        manage = reverse("manage_competitions")
        setup = reverse("competition_setup", args=[self.competition.pk])
        publish = reverse("competition_transition", args=[self.competition.pk, "register"])
        self.assertNotContains(self.client.get(reverse("competition_list")), manage)
        for request, url in ((self.client.get, manage), (self.client.get, setup),
                             (self.client.post, create), (self.client.post, publish)):
            self.assertEqual(request(url).status_code, 302)
        self.alice.user_permissions.add(permission("add_competition"), permission("change_competition"))
        self.bob.is_staff = True
        self.bob.save(update_fields=["is_staff"])
        self.bob.user_permissions.add(permission("add_competition"))
        for user in (self.alice, self.bob):
            self.client.force_login(user)
            for request, url in ((self.client.get, manage), (self.client.post, create),
                                 (self.client.post, setup), (self.client.post, publish)):
                self.assertEqual(request(url).status_code, 403)
        self.client.force_login(self.organizer)
        self.assertContains(self.client.get(reverse("competition_list")), manage)
        self.assertContains(self.client.get(manage), self.competition.name)
        self.assertNotContains(self.client.get(manage), create)
        self.assertEqual(self.client.post(create).status_code, 403)
        self.assertEqual(self.client.get(setup).status_code, 200)
        self.assertEqual(self.client.get(publish).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.organizer)
        self.assertEqual(csrf.post(publish).status_code, 403)
        self.assertEqual(self.client.post(reverse("competition_transition", args=[self.competition.pk, "other"])).status_code, 404)
        self.competition.refresh_from_db()
        self.assertEqual(self.competition.status, "draft")

    def test_form_edits_only_settings_and_rechecks_freeze(self):
        self.client.force_login(self.organizer)
        c = self.competition
        setup = reverse("competition_setup", args=[c.pk])
        data = {"name": "New title", "description": "Open cup", "status": "finished", "roster_verified": ""}
        invalid = self.client.post(setup, {**data, "services": [self.service.pk + 100]})
        self.assertIn("services", invalid.context["form"].errors)
        c.refresh_from_db()
        self.assertEqual(c.name, "CTF")
        self.assertRedirects(self.client.post(setup, data), reverse("organizer_overview", args=[c.pk]))
        c.refresh_from_db()
        self.assertEqual((c.name, c.status, c.roster_verified, c.services.count()), ("New title", "draft", True, 0))
        self.client.post(reverse("competition_transition", args=[c.pk, "register"]))
        self.client.post(setup, {**data, "services": [self.service.pk]})
        self.assertEqual(list(c.services.all()), [self.service])
        for status, launch_state, frozen_at in (("registration", "deploying", None),
                ("registration", "review", timezone.now()), ("registration", "idle", timezone.now()),
                ("running", "idle", timezone.now()), ("finished", "idle", timezone.now())):
            with self.subTest(status=status, launch=launch_state, frozen=frozen_at is not None):
                Competition.objects.filter(pk=c.pk).update(status=status, launch_state=launch_state, roster_frozen_at=frozen_at)
                self.assertEqual(self.client.post(setup, {**data, "name": "Late change"}).status_code, 302)
                with self.assertRaises(ValidationError):
                    save_competition_setup(self.organizer, competition_id=c.pk, name="Stale form", description="", services=[])
                c.refresh_from_db()
                self.assertEqual((c.name, list(c.services.all())), ("New title", [self.service]))

    def test_status_filter_and_start_requirements_precede_deployment(self):
        c = self.competition
        Competition.objects.create(name="Final table", status="finished")
        self.client.force_login(self.organizer)
        page = self.client.get(reverse("manage_competitions"), {"status": "finished"})
        self.assertEqual([x.name for x in page.context["page"]], ["Final table"])
        self.assertEqual(len(self.client.get(reverse("manage_competitions"), {"status": "invalid"}).context["page"]), 2)
        self.register_red()
        start = reverse("competition_transition", args=[c.pk, "start"])
        overview = reverse("organizer_overview", args=[c.pk])
        with patch("competitions.services.deploy_competition_services") as deploy:
            self.assertNotContains(self.client.get(overview), start)
            self.assertContains(self.client.post(start, follow=True), "минимум две команды")
            self.client.force_login(self.bob)
            self.client.post(reverse("competition_register_team", args=[c.pk, self.blue.pk]))
            self.client.force_login(self.organizer)
            c.services.clear()
            self.assertContains(self.client.post(start, follow=True), "хотя бы один сервис")
            c.services.add(self.service)
            Competition.objects.filter(pk=c.pk).update(roster_verified=False)
            self.assertContains(self.client.post(start, follow=True), "подтверждённый состав")
            Competition.objects.filter(pk=c.pk).update(roster_verified=True)
            c.services.add(*Service.objects.bulk_create([Service(name=f"Service {n}") for n in range(127)]))
            self.assertContains(self.client.get(overview), start)
            c.services.add(Service.objects.create(name="Extra service"))
            self.assertContains(self.client.post(start, follow=True), "до 256 экземпляров")
            deploy.assert_not_called()
        c.refresh_from_db()
        self.assertTrue(c.registration_open)
        self.assertFalse(c.launch_attempts.exists())


@contextmanager
def watching_worker():
    """Run the operator's command across rounds using the shared Django test database."""
    stop = Event()

    def work():
        try:
            call_command("checker_worker", watch=True)
        finally:
            connections.close_all()

    with patch("competitions.management.commands.checker_worker.Event", return_value=stop), ThreadPoolExecutor(1) as pool:
        future = pool.submit(work)
        def until(predicate):
            deadline = time.monotonic() + 90
            while True:
                try:
                    if predicate():
                        return
                except OperationalError as error:
                    if (getattr(error.__cause__, "sqlite_errorcode", 0) & 255) not in (5, 6):
                        raise
                if future.done():
                    future.result()
                    raise AssertionError("Worker exited before completing the round")
                if time.monotonic() > deadline:
                    raise AssertionError("Timed out waiting for checker jobs")
                time.sleep(.15)
        try:
            yield until
        finally:
            stop.set()
            future.result(timeout=15)


class TournamentWebFlowTests(LifecycleFixtures, TransactionTestCase):
    def change_archive_fixture(self, directory, archive, *, dockerized, restore):
        # Only the test operator can alter the synthetic file. No service route
        # accepts repair commands, a database path, or replacement bytes.
        damage = "UPDATE releases SET body=? WHERE name='field-guide.txt'"
        if not dockerized:
            from training_service.releases import restore_archive
            path = directory / f"{archive.checker_endpoint.instance_id}.sqlite3"
            if restore:
                self.assertEqual(restore_archive(path), 1)
            else:
                with closing(sqlite3.connect(path)) as db, db:
                    self.assertEqual(db.execute(damage, (b"changed fixture",)).rowcount, 1)
            return

        import docker
        from .demo_inventory import LOCAL_ENGINE, RUN_FILE, RUN_LABEL, demo_instance_name
        run = (directory / RUN_FILE).read_text(encoding="ascii").strip()
        with closing(docker.DockerClient(base_url=LOCAL_ENGINE)) as client:
            container = client.containers.get(archive.container_id)
            self.assertEqual(container.name, demo_instance_name(run, archive.pk))
            self.assertEqual(container.labels[RUN_LABEL], run)
            self.assertEqual(container.labels["ctf.checker_instance"], str(archive.checker_endpoint.instance_id))
            self.assertEqual(container.labels["ctf.runtime"], "release_http")
            if restore:
                command = ["python", "-m", "training_service.releases", "restore"]
            else:
                command = ["python", "-c", "import sqlite3,sys; db=sqlite3.connect('/data/notes.sqlite3'); "
                           "assert db.execute(sys.argv[1], (b'changed fixture',)).rowcount == 1; db.commit()", damage]
            result = container.exec_run(command, user="10001:10001")
            self.assertEqual(result.exit_code, 0, "Disposable archive fixture operation failed")

    def role_client(self, user):
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        return client

    def submit(self, client, url, data=None):
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(url, {"csrfmiddlewaretoken": token, **(data or {})})
        self.assertEqual(response.status_code, 302)
        return response

    def play_tournament(self, instances):
        self.organizer.user_permissions.add(permission("add_competition"))
        organizer = self.role_client(self.organizer)
        red, blue = self.role_client(self.alice), self.role_client(self.bob)
        public = Client()
        notes = Service.objects.create(name="Notes", runtime="training_http")
        catalog = Service.objects.create(name="Catalog", runtime="catalog_http")
        releases = Service.objects.create(name="Releases", runtime="release_http")
        new = reverse("competition_create")
        self.assertContains(organizer.get(reverse("manage_competitions")), new)
        self.assertContains(organizer.get(new), f"{notes.name} — {notes.get_runtime_display()}")
        created = self.submit(organizer, new, {
            "name": "Open Cup", "description": "Team tournament", "services": [notes.pk, catalog.pk, releases.pk], "status": "running",
        })
        c = Competition.objects.get(name="Open Cup")
        overview = reverse("organizer_overview", args=[c.pk])
        detail = reverse("competition_detail", args=[c.pk])
        scores = reverse("game_scoreboard", args=[c.pk])
        game = reverse("game_detail", args=[c.pk])
        def action(name):
            return reverse("competition_transition", args=[c.pk, name])

        self.assertRedirects(created, overview)
        self.assertEqual(c.status, "draft")
        self.assertNotContains(public.get(reverse("competition_list")), c.name)
        self.assertEqual(public.get(detail).status_code, 404)
        self.assertContains(organizer.get(overview), action("register"))
        self.submit(organizer, action("register"))
        self.assertContains(public.get(reverse("competition_list")), detail)
        for client, team in ((red, self.red), (blue, self.blue)):
            register = reverse("competition_register_team", args=[c.pk, team.pk])
            self.assertContains(client.get(detail), register)
            self.submit(client, register)
        self.assertContains(organizer.get(overview), action("start"))

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            key = directory / "checker.key"
            key.write_bytes(Fernet.generate_key())
            with override_settings(CHECKER_KEY_FILE=str(key)), instances(directory) as launch:
                # Only the single-instance launcher changes. The website keeps its
                # ordinary permission, transaction, deployment and scoring paths.
                with patch("competitions.training_infrastructure.deploy_training_service",
                           side_effect=lambda service: provision_demo_service(service, launch)) as provision:
                    self.submit(organizer, action("start"))
                    self.submit(organizer, action("start"))
                    self.assertEqual(provision.call_count, 6)
                c.refresh_from_db()
                self.assertEqual(c.status, "running")
                self.assertIsNotNone(c.roster_frozen_at)
                self.assertEqual(c.launch_attempts.count(), 1)
                provisioned = TeamService.objects.filter(participation__competition=c, status="running")
                self.assertEqual(provisioned.values("host_port").distinct().count(), 6)
                self.assertContains(red.get(reverse("profile")), game)
                self.assertContains(organizer.get(overview), game)
                red_page = red.get(game)
                for instance in provisioned:
                    address = f"http://127.0.0.1:{instance.host_port}/"
                    if instance.participation.team_id == self.red.pk:
                        self.assertContains(red_page, address)
                    else:
                        self.assertNotContains(red_page, address)
                verify_private_storage(provisioned)
                archive = provisioned.get(service=releases, participation__team=self.blue)
                with watching_worker() as until:
                    for number in range(1, 4):
                        if number == 2:
                            for service in provisioned.filter(participation__team=self.red):
                                defense = reverse("game_apply_defense", args=[c.pk, service.pk])
                                self.submit(red, defense)
                                self.assertTrue(service.checker_endpoint.defense_actions.filter(state="confirmed").exists())
                        if number in (2, 3):
                            self.change_archive_fixture(directory, archive, dockerized=instances is not localhost_instances,
                                                        restore=number == 3)
                        if number == 3:
                            self.submit(blue, reverse("game_apply_defense", args=[c.pk, archive.pk]))
                            self.assertTrue(archive.checker_endpoint.defense_actions.filter(state="confirmed").exists())
                        self.submit(organizer, reverse("game_open_round", args=[c.pk]), {"number": number, "backend": "http"})
                        current = c.rounds.get(number=number)
                        until(lambda: current.flags.filter(state="installed").count() == 6)
                        self.assertEqual(blue.get(game).status_code, 200)
                        self.assertNotContains(organizer.get(overview), action("finish"))
                        self.submit(organizer, action("finish"))
                        self.assertContains(public.get(scores), "Предварительный")
                        self.submit(organizer, reverse("game_finish_round", args=[c.pk, current.pk]))
                        until(lambda: c.rounds.filter(pk=current.pk, state="finished").exists())
                        jobs = CheckerJob.objects.filter(flag__round=current, state="done")
                        damaged = number == 2
                        self.assertEqual(jobs.count(), 18)
                        self.assertEqual(jobs.filter(operation="get_flag", result="OK").count(), 6)
                        self.assertEqual(jobs.filter(result="OK").count(), 17 if damaged else 18)
                        if damaged:
                            failure = jobs.get(result="MUMBLE")
                            self.assertEqual((failure.flag.team_service_id, failure.operation, failure.error_code),
                                             (archive.pk, "check_service", "manifest"))
                        events = ScoreEvent.objects.filter(flag__round=current)
                        self.assertEqual(events.filter(kind="availability", points=1).count(), 6 - int(damaged))
                        self.assertEqual(events.filter(kind="defense", points=10).count(), 6)
                        self.assertTrue(audit_scores(c)["ok"])
                        totals = {row["team"].name: row["total"] for row in public.get(scores).context["rows"]}
                        self.assertEqual(totals, {"Red": 33 * number, "Blue": 33 * number - int(number >= 2)})
                self.assertContains(organizer.get(overview), action("finish"))
                self.submit(organizer, action("finish"))
                self.assertEqual(provisioned.count(), 6)
                ranking = public.get(scores)
                self.assertContains(ranking, "Итоговый")
                self.assertCountEqual([(r["team"].name, r["rank"], r["total"]) for r in ranking.context["rows"]],
                                      [("Blue", 2, 98), ("Red", 1, 99)])
                self.assertContains(red.get(reverse("profile")), scores)

    @skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "opt-in localhost services")
    def test_site_tournament_over_http(self):
        self.play_tournament(localhost_instances)

    @skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "opt-in disposable Docker resources")
    def test_site_tournament_with_docker(self):
        from .demo_docker import docker_instances
        self.play_tournament(docker_instances)
