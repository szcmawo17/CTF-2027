"""Opt-in four-instance demo using the normal worker and real loopback HTTP."""
import os
import sqlite3
from contextlib import closing
import tempfile
from pathlib import Path
from unittest import skipUnless

from cryptography.fernet import Fernet
from django.test import TransactionTestCase
from django.urls import reverse
from django.core.management import call_command

from .demo_round import localhost_instances, play, prepare_competition, install_round_data
from .game_services import open_round, finish_round
from .services import finish_competition
from .models import CheckerJob, CompetitionMutationLock, ScoreEvent, TeamService


@skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "Requires opt-in for local HTTP servers")
class RealHTTPIntegrationTests(TransactionTestCase):
    def test_public_failure_and_recovery(self):
        CompetitionMutationLock.objects.get_or_create(pk=1)
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            key = directory / "checker.key"
            key.write_bytes(Fernet.generate_key())
            with self.settings(CHECKER_KEY_FILE=key), localhost_instances(directory) as launch:
                competition, organizer = prepare_competition(launch, "Availability", output=lambda _: None)
                notes = TeamService.objects.get(participation__competition=competition,
                    participation__team__name="Red", service__runtime="training_http")
                path = directory / f"{notes.checker_endpoint.instance_id}.sqlite3"
                for number, totals in enumerate(((22, 22), (43, 44), (65, 66)), start=1):
                    game = open_round(competition, organizer, number=number, backend="http")
                    install_round_data(game)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("UPDATE public_notes SET body=? WHERE id=0",
                                   ("Unavailable" if number == 2 else "Welcome to Notes",))
                    finish_round(game, organizer)
                    call_command("checker_worker", max_jobs=9)
                    jobs = CheckerJob.objects.filter(flag__round=game, state="done")
                    self.assertEqual(jobs.count(), 12)
                    job = jobs.get(flag__team_service=notes, operation="check_service")
                    self.assertEqual((job.result, job.error_code),
                                     ("MUMBLE", "public_detail") if number == 2 else ("OK", ""))
                    self.assertEqual(jobs.filter(operation="get_flag", result="OK").count(), 4)
                    self.assertEqual(ScoreEvent.objects.filter(flag__round=game, kind="availability").count(),
                                     3 if number == 2 else 4)
                    if number == 2:
                        self.client.force_login(organizer)
                        self.assertContains(self.client.get(reverse("organizer_overview", args=[competition.pk])),
                                            "содержимое неверно")
                        self.client.logout()
                    if number == 3:
                        finish_competition(competition, organizer)
                    page = self.client.get(reverse("game_scoreboard", args=[competition.pk]))
                    self.assertEqual({row["team"].name: row["total"] for row in page.context["rows"]},
                                     dict(zip(("Red", "Blue"), totals)))

    def test_two_teams_two_services_round(self):
        CompetitionMutationLock.objects.get_or_create(pk=1)
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            key = directory / "checker.key"
            key.write_bytes(Fernet.generate_key())
            with self.settings(CHECKER_KEY_FILE=key, ALLOWED_HOSTS=["127.0.0.1", "testserver"]), localhost_instances(directory) as launch:
                competition = play(launch)
            self.assertEqual(competition.status, "finished")
            game = reverse("game_detail", args=[competition.pk])
            self.assertRedirects(self.client.get(game), f"{reverse('login')}?next={game}")
            self.assertContains(self.client.get(reverse("competition_detail", args=[competition.pk])), "организатор")
            scores = self.client.get(reverse("game_scoreboard", args=[competition.pk]))
            self.assertEqual(len(scores.context["rows"]), 2)
            for player in competition.players.select_related("user", "participation"):
                self.client.force_login(player.user)
                page = self.client.get(game)
                self.assertContains(page, "HTTP")
                self.assertContains(page, "Подтверждено")
                self.assertEqual(len(page.context["own_results"]), 2)
                self.assertTrue(all(action.captain.participation_id == player.participation_id
                                    for action in page.context["defense_history"]))
                self.assertEqual(len(page.context["captures"]), int(player.user.username == "red-captain"))
                for flag in competition.rounds.get().flags.all():
                    self.assertNotContains(page, flag.digest)
                self.assertNotContains(page, "CTF{")
