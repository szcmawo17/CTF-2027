from django.test import TransactionTestCase

from config.local_storage import SetupError
from .game_services import finish_round
from .installation_audit import installation_report
from .models import CheckerJob, Competition, ScoreEvent, TeamService
from .services import finish_competition
from .test_real_checker import HTTPFixtures


class OfflineAuditTests(HTTPFixtures, TransactionTestCase):
    def close_game(self):
        current = self.open_http()
        self.drain()
        finish_round(current, self.organizer)
        self.drain()
        finish_competition(self.competition, self.organizer)
        TeamService.objects.update(status="stopped")

    def test_running_and_incomplete_shutdown_block_moving_history(self):
        with self.assertRaisesRegex(SetupError, "Finish tournaments"):
            installation_report()
        self.close_game()
        self.assertEqual(installation_report()["jobs"], 6)
        for state in ("pending", "review"):
            Competition.objects.update(shutdown_state=state)
            with self.assertRaisesRegex(SetupError, "Stop tournament"):
                installation_report()
        Competition.objects.update(shutdown_state="stopped")
        TeamService.objects.update(status="running")
        with self.assertRaisesRegex(SetupError, "Stop tournament"):
            installation_report()

    def test_changed_job_result_is_not_silently_accepted(self):
        self.close_game()
        CheckerJob.objects.filter(operation="check_service").update(result="MUMBLE")
        with self.assertRaisesRegex(SetupError, "Checker jobs"):
            installation_report()

    def test_lost_score_event_is_detected_without_repair(self):
        self.close_game()
        ScoreEvent.objects.filter(kind="availability").delete()
        with self.assertRaisesRegex(SetupError, "Score events"):
            installation_report()
        self.assertFalse(ScoreEvent.objects.filter(kind="availability").exists())

    def test_missing_round_coverage_blocks_backup(self):
        self.close_game()
        self.competition.rounds.update(number=2)
        with self.assertRaisesRegex(SetupError, "Incomplete round"):
            installation_report()

    def test_equal_totals_do_not_hide_different_checker_history(self):
        self.close_game()
        before = installation_report()
        CheckerJob.objects.filter(operation="check_service").update(attempts=2)
        after = installation_report()
        self.assertEqual(before["standings_sha256"], after["standings_sha256"])
        self.assertNotEqual(before["history_sha256"], after["history_sha256"])
