"""Opt-in four-instance demo using the normal worker and real loopback HTTP."""
import os
import tempfile
from pathlib import Path
from unittest import skipUnless

from cryptography.fernet import Fernet
from django.test import TransactionTestCase
from django.urls import reverse

from .demo_round import localhost_instances, play
from .models import CompetitionMutationLock


@skipUnless(os.environ.get("CTF_RUN_HTTP_INTEGRATION") == "1", "Requires opt-in for local HTTP servers")
class RealHTTPIntegrationTests(TransactionTestCase):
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
