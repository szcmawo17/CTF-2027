"""Opt-in four-instance demo using the normal worker and real loopback HTTP."""
import os
import tempfile
from pathlib import Path
from unittest import skipUnless

from cryptography.fernet import Fernet
from django.test import TransactionTestCase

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
            with self.settings(CHECKER_KEY_FILE=key), localhost_instances(directory) as launch:
                competition = play(launch)
            self.assertEqual(competition.status, "finished")
