from threading import Barrier, get_ident
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase

from .docker_load import MIB, cleanup_partial, counters, summarize, temporary_fleet
from .demo_inventory import RUN_LABEL
from .managed_instances import DOCKER_CONCURRENCY, deploy_automatic, identity, instances, stop_finished
from .models import CheckerEndpoint, Service, TeamService
from .services import create_team_services
from .test_real_checker import HTTPFixtures
from .training_infrastructure import _record


class ManagedBatchTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.game = self.competition
        self.game.refresh_from_db()
        self.game.automatic = True
        self.game.launch_state = "deploying"
        self.game.save()
        for runtime in ("release_http", "catalog_http"):
            self.game.services.add(Service.objects.create(name=runtime, runtime=runtime))
        create_team_services(self.game)
        TeamService.objects.update(container_id="", host_port=None, status="created")
        CheckerEndpoint.objects.update(container_id="", port=None)
        self.client_factory = self.enterContext(patch("competitions.managed_instances.get_docker_client"))
        self.client_factory.return_value.images.get.return_value.id = "test-image"

    def test_only_docker_calls_overlap_and_all_bindings_are_persisted(self):
        coordinator = get_ident()
        barrier = Barrier(DOCKER_CONCURRENCY, timeout=5)

        def launch(client, image, service, endpoint, token):
            self.assertNotEqual(get_ident(), coordinator)
            self.assertEqual(image, "test-image")
            self.assertEqual(identity(service)[1]["ctf.checker_instance"], str(endpoint.instance_id))
            self.assertIsNone(connection.connection)
            barrier.wait()
            service.container_id = f"container-{service.pk}"
            return Mock(id=service.container_id), 50000 + service.pk

        def record(*args):
            self.assertEqual(get_ident(), coordinator)
            return _record(*args)

        with patch("competitions.managed_instances.launch_instance", side_effect=launch), \
                patch("competitions.managed_instances._record", side_effect=record):
            deploy_automatic(self.game)
        self.assertEqual(instances(self.game).filter(status="running").count(), 6)
        for service in instances(self.game):
            self.assertEqual(service.checker_endpoint.container_id, service.container_id)
            self.assertEqual(service.checker_endpoint.port, service.host_port)

    def test_failure_drains_siblings_and_never_starts_next_batch(self):
        batch = list(instances(self.game).order_by("pk")[:DOCKER_CONCURRENCY])
        finished = set()

        def launch(service, image, token):
            service.container_id = f"container-{service.pk}"
            if service.pk == batch[0].pk:
                raise ValidationError("readiness")
            finished.add(service.pk)
            return service.container_id, 50000 + service.pk

        def stop(service, *, rollback):
            self.assertTrue(rollback)
            self.assertEqual(finished, {s.pk for s in batch[1:]})
            return "stopped"

        with patch("competitions.managed_instances._launch", side_effect=launch) as submitted, \
                patch("competitions.managed_instances._stop_instance", side_effect=stop) as stopped:
            with self.assertRaises(ValidationError):
                deploy_automatic(self.game)
        self.assertEqual(submitted.call_count, len(batch))
        self.assertEqual(stopped.call_count, len(batch))
        self.assertEqual(TeamService.objects.filter(status="stopped").count(), len(batch) - 1)
        self.assertEqual(CheckerEndpoint.objects.exclude(container_id="").count(), len(batch) - 1)

    def test_previous_containers_and_outer_transactions_block_launch(self):
        with transaction.atomic(), self.assertRaises(RuntimeError):
            deploy_automatic(self.game)
        service = instances(self.game).first()
        TeamService.objects.filter(pk=service.pk).update(container_id="old")
        with self.assertRaises(ValidationError):
            deploy_automatic(self.game)
        self.client_factory.assert_not_called()

    def test_partial_cleanup_refuses_mismatched_labels(self):
        client = Mock()
        container = client.containers.get.return_value
        container.labels = {"ctf.launch": "other"}
        with self.assertRaises(ValidationError):
            cleanup_partial(client, self.game, "test-image")
        container.stop.assert_not_called()
        container.remove.assert_not_called()
        client.networks.get.assert_not_called()
        client.volumes.get.assert_not_called()

    def test_stop_reports_one_unverified_instance_and_preserves_others(self):
        for item in TeamService.objects.filter(checker_endpoint__isnull=True):
            CheckerEndpoint.objects.create(team_service=item, token_ciphertext="unused")
        self.game.status, self.game.shutdown_state = "finished", "pending"
        self.game.save()
        target = instances(self.game).first()
        barrier = Barrier(DOCKER_CONCURRENCY, timeout=5)

        def stop(service):
            identity(service)
            self.assertIsNone(connection.connection)
            barrier.wait()
            return "review" if service.pk == target.pk else "stopped"

        with patch("competitions.managed_instances._stop_instance", side_effect=stop):
            stop_finished(self.game)
        self.game.refresh_from_db()
        self.assertEqual(self.game.shutdown_state, "review")
        self.assertEqual(instances(self.game).filter(status="stopped").count(), 5)
        self.assertEqual(instances(self.game).get(status="review").pk, target.pk)


class DockerMeasurementsTests(SimpleTestCase):
    @patch("competitions.docker_load.build_image")
    @patch("competitions.docker_load.docker.DockerClient")
    def test_preflight_refuses_insufficient_memory_before_build(self, factory, build):
        client = factory.return_value
        client.info.return_value = {"OSType": "linux", "ServerVersion": "29.0", "MemTotal": 3 * 1024 * MIB}
        with self.assertRaisesRegex(RuntimeError, "memory"):
            with temporary_fleet(Mock(current_launch_attempt_id=None), 8, Mock()):
                self.fail("Preflight failed to reject insufficient Docker memory")
        build.assert_not_called()
        client.images.remove.assert_not_called()
        client.close.assert_called_once()

    @patch("competitions.docker_load.build_image")
    @patch("competitions.docker_load.docker.DockerClient")
    def test_changed_image_is_not_removed(self, factory, build):
        client = factory.return_value
        client.info.return_value = {"OSType": "linux", "ServerVersion": "29.0", "NCPU": 4,
                                    "MemTotal": 4 * 1024 * MIB}
        client.images.list.return_value = []
        build.side_effect = lambda sdk, run, tag: Mock(id="ours", labels={RUN_LABEL: run})
        client.images.get.return_value.id = "different"
        with self.assertRaisesRegex(RuntimeError, "Image identity"):
            with temporary_fleet(Mock(current_launch_attempt_id=None), 2, Mock()):
                pass
        client.images.remove.assert_not_called()

    def test_all_interfaces_are_included_and_cpu_is_time_weighted(self):
        row = counters({"networks": {"one": {"rx_bytes": 1, "tx_bytes": 5},
                                    "two": {"rx_bytes": 7, "tx_bytes": 9}},
                        "cpu_stats": {"cpu_usage": {"total_usage": 11}},
                        "memory_stats": {"usage": 20}, "pids_stats": {"current": 3}})
        self.assertEqual(row, (11, 20, 3, 8, 14))
        second = 10 ** 9
        samples = [(0, 0, MIB, 2, 0, 0), (second, 2 * second, 3 * MIB, 8, 0, MIB),
                   (4 * second, 3 * second, 2 * MIB, 5, MIB, 2 * MIB)]
        self.assertEqual(summarize(samples), dict(samples=3, seconds=4, cpu_mean_cores=.75,
                         cpu_peak_cores=2, memory_first_mib=1, memory_last_mib=2, memory_peak_mib=3,
                         pids_peak=8, rx_mib=1, tx_mib=2))

    def test_missing_or_reset_counters_cannot_report_success(self):
        for samples in ([], [(1, 0, 0, 0, 0, 0)], [(1, 2, 0, 0, 0, 0), (2, 1, 0, 0, 0, 0)]):
            with self.assertRaises(RuntimeError):
                summarize(samples)
