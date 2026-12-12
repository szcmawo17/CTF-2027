from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .game_services import finish_round, open_round
from .managed_instances import request_stop, stop_finished
from .models import Competition, ScoreEvent
from .scheduler import advance, control_series, heartbeat
from .services import finish_competition
from .test_real_checker import HTTPFixtures


class SchedulerTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.game = self.competition
        self.game.refresh_from_db()
        self.game.automatic = True
        self.game.schedule_state = "active"
        self.game.round_seconds = 45
        self.game.save()

    def complete(self, current):
        self.drain()
        current.started_at = timezone.now() - timedelta(seconds=46)
        current.expires_at = timezone.now() - timedelta(seconds=1)
        current.save()
        self.drain()
        current.refresh_from_db()
        self.assertEqual(current.state, "finished")

    def test_wait_for_time_and_worker_then_pause_resume_and_finish_once(self):
        advance(self.game.pk)
        self.assertFalse(self.game.rounds.exists())
        heartbeat("worker")
        self.game.starts_at = timezone.now() + timedelta(days=1)
        self.game.save()
        advance(self.game.pk)
        self.assertFalse(self.game.rounds.exists())
        self.game.starts_at = None
        self.game.round_count = 2
        self.game.save()
        advance(self.game.pk)
        advance(self.game.pk)
        first = self.game.rounds.get()
        self.assertEqual(first.expires_at - first.started_at, timedelta(seconds=45))
        control_series(self.game, self.organizer, "pause")
        self.complete(first)
        advance(self.game.pk)
        self.assertEqual(self.game.rounds.count(), 1)
        control_series(self.game, self.organizer, "resume")
        advance(self.game.pk)
        self.complete(self.game.rounds.get(number=2))
        advance(self.game.pk)
        advance(self.game.pk)
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.schedule_state), ("finished", "complete"))
        self.assertEqual(ScoreEvent.objects.count(), 8)
        self.client.force_login(self.alice)
        page = self.client.get(reverse("game_detail", args=[self.game.pk]))
        self.assertEqual(len(page.context["past_results"]), 2)
        self.assertEqual(page.context["points"]["total"], 22)

    def test_early_end_keeps_open_round_and_blocks_manual_bypass(self):
        heartbeat("worker")
        advance(self.game.pk)
        first = self.game.rounds.get()
        with self.assertRaises(PermissionDenied):
            control_series(self.game, self.alice, "end")
        with self.assertRaises(ValidationError):
            finish_round(first, self.organizer)
        control_series(self.game, self.organizer, "end")
        advance(self.game.pk)
        self.assertFalse(ScoreEvent.objects.exists())
        self.complete(first)
        with self.assertRaises(ValidationError):
            open_round(self.game, self.organizer, number=2)
        with self.assertRaises(ValidationError):
            finish_competition(self.game, self.organizer)
        advance(self.game.pk)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, "finished")
        self.assertEqual(self.game.rounds.count(), 1)

    def test_schedule_controls_and_constraints(self):
        url = reverse("competition_transition", args=[self.game.pk, "pause"])
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.organizer)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.game.refresh_from_db()
        self.assertEqual(self.game.schedule_state, "paused")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Competition.objects.filter(pk=self.game.pk).update(round_seconds=0)

    def test_wrong_container_is_never_stopped_and_operator_can_retry(self):
        with self.assertRaises(ValidationError):
            request_stop(self.game, self.organizer)
        control_series(self.game, self.organizer, "end")
        advance(self.game.pk)
        request_stop(self.game, self.organizer)
        wrong = Mock(status="running", labels={})
        with patch("competitions.managed_instances.get_docker_client") as sdk:
            sdk.return_value.containers.get.return_value = wrong
            stop_finished(self.game)
        wrong.stop.assert_not_called()
        self.game.refresh_from_db()
        self.assertEqual(self.game.shutdown_state, "review")
        request_stop(self.game, self.organizer)
        self.assertTrue(Competition.objects.filter(pk=self.game.pk, shutdown_state="pending").exists())
