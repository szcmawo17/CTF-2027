from collections import Counter
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event, get_ident
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import OperationalError, connection, transaction
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .checker_http import HTTPResult
from .checker_jobs import claim_job, record_result
from .checker_metrics import phase_metrics
from .checker_worker import serve_queue
from .game_services import audit_scores, finish_round, scoreboard
from .models import CheckerJob, FlagMaterial, ScoreEvent
from .test_real_checker import HTTPFixtures


class ParallelWorkerTests(HTTPFixtures, TransactionTestCase):
    def checking(self):
        current = self.open_http()
        self.drain()
        finish_round(current, self.organizer)
        return current

    def test_overlap_with_serial_writes_and_no_network_database_access(self):
        self.open_http()
        main = get_ident()
        barrier = Barrier(2, timeout=5)

        def transport(payload):
            self.assertNotEqual(get_ident(), main)
            self.assertIsNone(connection.connection)
            barrier.wait()
            return HTTPResult("OK")

        def write(claim, result):
            self.assertEqual(get_ident(), main)
            return record_result(claim, result)

        with patch("competitions.checker_worker.bounded_http", side_effect=transport), \
                patch("competitions.checker_worker.record_result", side_effect=write):
            self.assertEqual(serve_queue(Event(), watch=False, concurrency=2), 2)
        self.assertEqual(CheckerJob.objects.filter(state="done", attempts=1).count(), 2)
        self.assertFalse(FlagMaterial.objects.exists())

    def test_deadline_order_and_exclusive_endpoint_across_claims(self):
        self.checking()
        urgent = CheckerJob.objects.filter(operation="check_service").last()
        urgent.deadline = timezone.now() + timedelta(seconds=10)
        urgent.save(update_fields=["deadline"])
        first = claim_job()
        self.assertEqual(first.job_id, urgent.pk)
        second = claim_job()
        self.assertNotEqual(CheckerJob.objects.get(pk=second.job_id).endpoint_id, urgent.endpoint_id)
        self.assertIsNone(claim_job())
        self.assertTrue(record_result(first, HTTPResult("OK")))
        self.assertEqual(CheckerJob.objects.get(pk=claim_job().job_id).endpoint_id, urgent.endpoint_id)

    def test_slow_instance_does_not_block_another_instances_next_job(self):
        current = self.checking()
        slow = str(CheckerJob.objects.order_by("created_at", "pk").filter(state="pending").first().instance_id)
        fast_finished = Event()

        def transport(payload):
            if payload["instance"] == slow and payload["operation"] == "get_flag":
                self.assertTrue(fast_finished.wait(5))
            elif payload["instance"] != slow and payload["operation"] == "check_service":
                fast_finished.set()
            return HTTPResult("OK")

        with patch("competitions.checker_worker.bounded_http", side_effect=transport):
            self.assertEqual(serve_queue(Event(), watch=False, concurrency=2), 4)
        current.refresh_from_db()
        self.assertEqual(current.state, "finished")
        self.assertTrue(audit_scores(self.competition)["ok"])
        self.assertEqual(ScoreEvent.objects.count(), 4)

    def test_stop_drains_reserved_jobs_and_restart_finishes_once(self):
        self.checking()
        stop = Event()
        barrier = Barrier(2, action=stop.set, timeout=5)

        def transport(payload):
            barrier.wait()
            return HTTPResult("OK")

        with patch("competitions.checker_worker.bounded_http", side_effect=transport):
            self.assertEqual(serve_queue(stop, concurrency=2), 2)
        self.assertEqual(CheckerJob.objects.filter(state="pending", attempts=0).count(), 2)
        self.assertFalse(CheckerJob.objects.filter(state="running").exists())
        self.assertFalse(ScoreEvent.objects.exists())
        with patch("competitions.checker_worker.bounded_http", return_value=HTTPResult("OK")):
            self.assertEqual(serve_queue(Event(), watch=False, concurrency=4), 2)
            self.assertEqual(serve_queue(Event(), watch=False, concurrency=4), 0)
        self.assertEqual([row["total"] for row in scoreboard(self.competition)], [11, 11])
        self.assertTrue(audit_scores(self.competition)["ok"])

    def test_parallel_retry_and_failed_public_check_do_not_duplicate_awards(self):
        self.checking()
        calls = Counter()
        red_service = self.red_p.services.get().pk

        def transport(payload):
            if payload["operation"] == "check_service":
                key = payload["team_service"]
                calls[key] += 1
                if key == red_service:
                    return HTTPResult("MUMBLE", "public_detail")
                if calls[key] == 1:
                    return HTTPResult("ERROR", "transport", retryable=True)
            return HTTPResult("OK")

        with patch("competitions.checker_worker.bounded_http", side_effect=transport):
            self.assertEqual(serve_queue(Event(), watch=False, concurrency=4), 5)
        self.assertEqual(sorted(calls.values()), [1, 2])
        self.assertTrue(audit_scores(self.competition)["ok"])
        self.assertEqual([row["total"] for row in scoreboard(self.competition)], [11, 10])
        self.client.force_login(self.organizer)
        page = self.client.get(reverse("organizer_overview", args=[self.competition.pk]))
        self.assertContains(page, "Время проверок")
        self.assertEqual(page.context["timings"]["checks"]["retries"], 1)
        self.assertEqual(page.context["timings"]["checks"]["done"], 4)

    def test_max_jobs_counts_attempts_including_in_flight(self):
        self.open_http()
        with patch("competitions.checker_worker.bounded_http", return_value=HTTPResult("OK")) as request:
            output = StringIO()
            call_command("checker_worker", concurrency=4, max_jobs=1, watch=True, stdout=output)
            self.assertIn("Processed jobs: 1", output.getvalue())
            self.assertEqual(request.call_count, 1)
            self.assertEqual(CheckerJob.objects.filter(state="pending", attempts=0).count(), 1)
            call_command("checker_worker", concurrency=4, max_jobs=5, stdout=output)
            self.assertEqual(request.call_count, 2)

    def test_busy_write_reuses_finished_result(self):
        self.open_http()
        attempted = Event()

        def save(claim, result):
            if not attempted.is_set():
                attempted.set()
                cause = RuntimeError()
                cause.sqlite_errorcode = 5
                raise OperationalError("busy") from cause
            return record_result(claim, result)

        with patch("competitions.checker_worker.record_result", side_effect=save), \
                patch("competitions.checker_worker.bounded_http", return_value=HTTPResult("OK")) as request:
            self.assertEqual(serve_queue(Event(), concurrency=2, limit=2, interval=.01), 2)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(CheckerJob.objects.filter(state="done", attempts=1).count(), 2)

    def test_invalid_parallelism_and_nested_transactions_do_not_reserve_work(self):
        self.open_http()
        for value in (0, 9):
            with self.assertRaises(CommandError):
                call_command("checker_worker", concurrency=value)
        with transaction.atomic(), self.assertRaises(RuntimeError):
            serve_queue(Event(), watch=False, concurrency=2)
        self.assertFalse(CheckerJob.objects.exclude(attempts=0).exists())


class QueueMetricTests(SimpleTestCase):
    def test_nearest_rank_retries_and_expired_jobs(self):
        now = timezone.now()
        rows = [dict(created_at=now, started_at=now + timedelta(seconds=i),
                     finished_at=now + timedelta(seconds=i + 2), attempts=1,
                     deadline=now + timedelta(seconds=30), state="done") for i in range(1, 21)]
        rows[0]["attempts"] = 3
        rows.append(dict(rows[0], state="expired", attempts=0, started_at=None))
        self.assertEqual(phase_metrics(rows), {
            "jobs": 21, "done": 20, "expired": 1, "retries": 2, "wait_p95_ms": 19000,
            "attempt_p95_ms": 2000, "min_margin_ms": 8000, "peak": 2,
        })
