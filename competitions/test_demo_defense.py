import copy
import io
import secrets
import sqlite3
import tempfile
import time
import uuid
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from docker.errors import APIError
from requests.exceptions import Timeout
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from training_service.app import create_app
from training_service.defense_protocol import proof
from .checker_http import HTTPChecker, HTTPResult, ProtocolFailure
from .defense_services import apply_defense
from .demo_docker import DemoCleanupError, RUN_LABEL, _cleanup_run, docker_instances, validate_sandbox
from .models import CheckerEndpoint, Competition, DefenseAction, PlayerParticipation, ScoreEvent
from .test_real_checker import HTTPFixtures


class DefenseTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.instance = self.red_p.services.get()
        self.instance.status = "running"
        self.instance.save(update_fields=["status"])
        self.url = reverse("game_apply_defense", args=[self.competition.pk, self.instance.pk])

    def test_direct_post_checks_frozen_role_team_and_csrf(self):
        PlayerParticipation.objects.create(user=self.charlie, competition=self.competition, participation=self.red_p, role="member")
        with patch("competitions.defense_services.bounded_http") as transport:
            for user in (self.charlie, self.bob, self.organizer):
                self.client.force_login(user)
                self.assertEqual(self.client.post(self.url).status_code, 403)
            self.client.force_login(self.alice)
            self.assertEqual(self.client.get(self.url).status_code, 405)
            csrf = Client(enforce_csrf_checks=True)
            csrf.force_login(self.alice)
            self.assertEqual(csrf.post(self.url).status_code, 403)
            self.assertFalse(DefenseAction.objects.exists())
            transport.assert_not_called()

    def test_confirmation_repeat_and_browser_journal(self):
        def confirm(payload):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(DefenseAction.objects.get().state, "pending")
            self.assertEqual(payload["instance"], str(self.instance.checker_endpoint.instance_id))
            return HTTPResult("OK")

        self.client.force_login(self.alice)
        with patch("competitions.defense_services.bounded_http", side_effect=confirm) as transport:
            result = self.client.post(self.url, {"port": "9999", "runtime": "other"}, follow=True)
            self.assertContains(result, "Подтверждено")
            self.assertNotContains(result, "a" * 64)
            self.client.post(self.url)
            transport.assert_called_once()
        action = DefenseAction.objects.get()
        self.assertEqual(action.captain.user, self.alice)
        self.assertIsNotNone(action.finished_at)
        self.assertFalse(ScoreEvent.objects.exists())

    def test_direct_post_wrong_competition_and_finished_game(self):
        other = Competition.objects.create(name="Other")
        self.client.force_login(self.alice)
        with patch("competitions.defense_services.bounded_http") as transport:
            self.assertEqual(self.client.post(reverse("game_apply_defense", args=[other.pk, self.instance.pk])).status_code, 403)
            Competition.objects.filter(pk=self.competition.pk).update(status="finished")
            self.client.post(self.url)
            transport.assert_not_called()
        self.assertFalse(DefenseAction.objects.exists())

    def test_unknown_outcome_and_instance_change_never_confirmed(self):
        def changed_endpoint(payload):
            CheckerEndpoint.objects.filter(team_service=self.instance).update(port=55123)
            return HTTPResult("OK")

        for behavior in (lambda _: HTTPResult("ERROR", "timeout"), changed_endpoint):
            with patch("competitions.defense_services.bounded_http", side_effect=behavior):
                with self.assertRaises(ValidationError):
                    apply_defense(self.competition.pk, self.instance.pk, self.alice)
        self.assertEqual(DefenseAction.objects.filter(state="unconfirmed").count(), 2)

    def test_active_reservation_rejected_abandoned_request_can_recover(self):
        endpoint = self.instance.checker_endpoint
        action = DefenseAction.objects.create(endpoint=endpoint, instance_id=endpoint.instance_id,
                                              captain=self.red_p.players.get())
        with patch("competitions.defense_services.bounded_http", return_value=HTTPResult("OK")) as transport:
            with self.assertRaises(ValidationError):
                apply_defense(self.competition.pk, self.instance.pk, self.alice)
            transport.assert_not_called()
            DefenseAction.objects.filter(pk=action.pk).update(requested_at=timezone.now()-timedelta(minutes=2))
            apply_defense(self.competition.pk, self.instance.pk, self.alice)
        self.assertEqual(list(DefenseAction.objects.order_by("pk").values_list("state", flat=True)), ["unconfirmed", "confirmed"])


class LabDefenseTests(SimpleTestCase):
    def test_catalog_search_connection_becomes_read_only_and_keeps_literal_results(self):
        modes = []
        queries = []
        term = "Engineer's"

        class ObservedConnection(sqlite3.Connection):
            def execute(self, statement, parameters=()):
                if statement.startswith("SELECT name FROM products"):
                    modes.append(super().execute("PRAGMA query_only").fetchone()[0])
                    queries.append((statement, parameters))
                return super().execute(statement, parameters)

        connect = sqlite3.connect
        with tempfile.TemporaryDirectory() as folder:
            token, instance = secrets.token_hex(32), str(uuid.uuid4())
            client = create_app(database=Path(folder) / "catalog", token=token, instance_id=instance,
                                runtime="catalog_http").test_client()
            def observe(*args, **kwargs):
                return connect(*args, factory=ObservedConnection, **kwargs)
            with patch("training_service.app.sqlite3.connect", side_effect=observe):
                def search():
                    return client.get("/catalog", query_string={"q": term}).json["products"]
                self.assertEqual(search(), ["Engineer's notebook"])
                nonce = secrets.token_hex(32)
                body = {"nonce": nonce, "proof": proof(token, "apply", instance, "catalog_http", nonce)}
                self.assertEqual(client.post("/defense/apply", json=body).status_code, 200)
                self.assertEqual(search(), ["Engineer's notebook"])
        self.assertEqual(modes, [0, 1])
        initial, patched = queries
        self.assertNotIn(term, initial[0])
        self.assertEqual(initial[1], ())
        self.assertNotIn(term, patched[0])
        self.assertIn("?", patched[0])
        self.assertEqual(patched[1], (term,))

    def test_catalog_serves_only_public_products_before_and_after_defense(self):
        with tempfile.TemporaryDirectory() as folder:
            token, instance = secrets.token_hex(32), str(uuid.uuid4())
            client = create_app(database=Path(folder) / "catalog", token=token, instance_id=instance,
                                runtime="catalog_http").test_client()
            record = {"id": 4, "value": "CTF{" + "4" * 64 + "}", "expires_at": time.time() + 60}
            headers = {"Authorization": "Bearer " + token}
            self.assertEqual(client.post("/checker/put", headers=headers, json=record).status_code, 200)

            def check_search():
                for term, expected in [
                    ("", ["Atlas", "Engineer's notebook", "Pocket compass"]),
                    ("NOTEBOOK", ["Engineer's notebook"]), ("'", ["Engineer's notebook"]),
                    ("%", []), ("_", []), (record["value"], []),
                ]:
                    with self.subTest(term=term):
                        response = client.get("/catalog", query_string={"q": term})
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json, {"products": expected})

            check_search()
            nonce = secrets.token_hex(32)
            body = {"nonce": nonce, "proof": proof(token, "apply", instance, "catalog_http", nonce)}
            self.assertEqual(client.post("/defense/apply", json=body).status_code, 200)
            check_search()
            self.assertEqual(client.post("/checker/get", headers=headers, json={"id": 4}).json["value"], record["value"])

    def test_presets_survive_reopen_keep_private_flags_and_public_functions(self):
        with tempfile.TemporaryDirectory() as folder:
            for runtime in ("training_http", "catalog_http"):
                token, instance = secrets.token_hex(32), str(uuid.uuid4())
                options = dict(database=Path(folder) / runtime, token=token, instance_id=instance, runtime=runtime)
                client = create_app(**options).test_client()
                record = {"id": 9, "value": "CTF{" + "a" * 64 + "}", "expires_at": time.time() + 60}
                headers = {"Authorization": "Bearer " + token}
                self.assertEqual(client.post("/checker/put", json=record, headers=headers).status_code, 200)
                nonce = secrets.token_hex(32)
                self.assertEqual(client.post("/defense/apply", json={"nonce": nonce}).status_code, 403)
                self.assertEqual(client.post("/defense/apply", json={"nonce": nonce,
                    "proof": proof(token, "apply", str(uuid.uuid4()), runtime, nonce)}).status_code, 403)
                body = {"nonce": nonce, "proof": proof(token, "apply", instance, runtime, nonce)}
                for _ in range(2):
                    self.assertEqual(client.post("/defense/apply", json=body).json,
                                     {"proof": proof(token, "confirmed", instance, runtime, nonce)})
                client = create_app(**options).test_client()
                self.assertEqual(client.get("/notes/9").status_code, 404)
                self.assertTrue(client.post("/checker/health", headers=headers).json["healthy"])
                self.assertEqual(client.post("/checker/get", json={"id": 9}, headers=headers).json["value"], record["value"])
                if runtime == "catalog_http":
                    for term, expected in [("Engineer's", ["Engineer's notebook"]), ("%", []), ("_", [])]:
                        self.assertEqual(client.get("/catalog", query_string={"q": term}).json["products"], expected)
                    self.assertEqual(client.get("/catalog", query_string={"q": "a" * 81}).status_code, 400)
                    self.assertEqual(client.get("/notes").status_code, 404)
                else:
                    self.assertEqual(client.get("/notes").json["notes"], [0])
                    self.assertEqual(client.get("/notes/0").status_code, 200)
                    self.assertEqual(client.get("/catalog").status_code, 404)

    def test_unsigned_confirmation_rejected(self):
        checker = HTTPChecker(54321, uuid.uuid4(), "a" * 64, None)
        with patch.object(checker, "_post", return_value={"proof": "wrong"}), self.assertRaises(ProtocolFailure):
            checker.apply_defense("catalog_http")


class ContainerPolicyTests(SimpleTestCase):
    def test_cleanup_continues_after_busy_volume_and_failed_network_listing(self):
        run = uuid.uuid4().hex
        names = {f"ctf-demo-{run}-1", f"ctf-demo-{run}-2"}
        tag = f"ctf-demo-{run}:local"
        client = Mock()
        client.containers.list.return_value = []
        volumes = [Mock(attrs={"Labels": {RUN_LABEL: run}}) for _ in names]
        for volume, name in zip(volumes, sorted(names)):
            volume.name = name
        volumes[0].remove.side_effect = APIError("private engine details")
        client.volumes.list.return_value = volumes
        client.networks.list.side_effect = Timeout("private engine details")
        client.images.list.side_effect = [[Mock(tags=[tag], labels={RUN_LABEL: run})], []]
        client.api.volumes.return_value = {"Volumes": [{"Labels": {RUN_LABEL: run}}]}
        client.api.containers.return_value = client.api.networks.return_value = client.api.images.return_value = []
        with self.assertRaises(DemoCleanupError) as failure:
            _cleanup_run(client, run, tag, names, set())
        self.assertIn("volumes=1", str(failure.exception))
        self.assertIn(f"docker-status --run-id {run}", str(failure.exception))
        self.assertNotIn("private", str(failure.exception))
        for volume in volumes:
            volume.remove.assert_called_once_with()
        client.images.remove.assert_called_once_with(tag, noprune=True)

    def test_unavailable_final_inventory_never_confirms_cleanup(self):
        client = Mock()
        for collection in (client.containers, client.volumes, client.networks, client.images):
            collection.list.return_value = []
        client.api.volumes.return_value = {"Volumes": [], "Warnings": ["private"]}
        output = io.StringIO()
        run = uuid.uuid4().hex
        with redirect_stdout(output), self.assertRaisesRegex(DemoCleanupError, "Could not verify cleanup"):
            _cleanup_run(client, run, f"ctf-demo-{run}:local", set(), set())
        self.assertEqual(output.getvalue(), "")

    def test_partial_launch_cleanup_limits_resources_to_current_run(self):
        run_id = uuid.uuid4()
        run = run_id.hex
        name = f"ctf-demo-{run}-1"
        tag = f"ctf-demo-{run}:local"
        client = Mock()
        client.version.return_value = {"Os": "linux", "Version": "28.0.0"}
        old = Mock(id="previous")
        # Even if a listing includes an old ID or an unrelated name, leave it alone.
        old.name, old.labels = name, {RUN_LABEL: run}
        stranger = Mock(id="other", labels={RUN_LABEL: run})
        stranger.name = "unrelated"
        new = Mock(id="allocated", labels={RUN_LABEL: run})
        new.name = name
        client.containers.list.side_effect = [[old], [], [old, stranger, new]]
        new.remove.side_effect = Timeout("deletion applied, reply lost")
        client.api.volumes.return_value = {"Volumes": []}
        client.api.containers.return_value = client.api.networks.return_value = client.api.images.return_value = []
        volume = Mock(attrs={"Labels": {RUN_LABEL: run}})
        network = Mock(attrs={"Labels": {RUN_LABEL: run}, "Driver": "bridge",
                              "Options": {"com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"}})
        volume.name = network.name = name
        client.volumes.create.return_value = volume
        client.networks.create.return_value = network
        client.volumes.list.side_effect = [[], [volume]]
        client.networks.list.side_effect = [[], [network]]
        image = Mock(id="local-build", tags=[tag], labels={RUN_LABEL: run})
        client.images.list.side_effect = [[], [image], []]
        client.containers.create.side_effect = RuntimeError("reply lost")
        service = Mock(pk=1)
        service.service.runtime = "catalog_http"
        with patch("competitions.demo_docker.docker.DockerClient", return_value=client), \
             patch("competitions.demo_docker.uuid.uuid4", return_value=run_id), \
             patch("competitions.demo_docker.build_image", return_value=image):
            with self.assertRaisesRegex(RuntimeError, "reply lost"), redirect_stdout(io.StringIO()), docker_instances() as launch:
                launch(service, Mock(instance_id=uuid.uuid4()), "a" * 64)
        new.remove.assert_called_once_with(force=True)
        old.remove.assert_not_called()
        stranger.remove.assert_not_called()
        network.remove.assert_called_once_with()
        volume.remove.assert_called_once_with()
        client.images.remove.assert_called_once_with(tag, noprune=True)
        client.close.assert_called_once()

    def test_only_expected_mounts_limits_ports_and_identity_accepted(self):
        ports = {"5000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "50123"}]}
        attrs = {
            "Image": "image", "Config": {"User": "10001:10001", "Labels": {RUN_LABEL: "run"}},
            "HostConfig": {"PortBindings": ports, "ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"], "Memory": 128 * 1024**2, "NanoCpus": 500_000_000,
                "PidsLimit": 64, "NetworkMode": "net", "Tmpfs": {"/tmp": "rw,noexec"}},
            "Mounts": [{"Type": "volume", "Name": "vol", "Destination": "/data", "RW": True}],
            "NetworkSettings": {"Ports": ports, "Networks": {"net": {}}},
        }
        validate_sandbox(attrs, "image", "vol", "net", "run", started=True)
        for section, key, value in [
            ("HostConfig", "Memory", 0), ("HostConfig", "NanoCpus", 0), ("HostConfig", "PidsLimit", -1),
            ("HostConfig", "Privileged", True), ("HostConfig", "SecurityOpt", []), ("HostConfig", "CapAdd", ["SYS_ADMIN"]),
            ("HostConfig", "ReadonlyRootfs", False), ("HostConfig", "CapDrop", []), ("Config", "User", "0"),
            ("Config", "Labels", {}), ("NetworkSettings", "Ports", {**ports, "9000/tcp": []}),
            ("NetworkSettings", "Ports", {"5000/tcp": [{"HostIp": "0.0.0.0"}]}),
        ]:
            with self.subTest(key=key):
                changed = copy.deepcopy(attrs)
                changed[section][key] = value
                with self.assertRaises(RuntimeError):
                    validate_sandbox(changed, "image", "vol", "net", "run", started=True)
        attrs["Mounts"].append({"Type": "bind", "Destination": "/var/run/docker.sock"})
        with self.assertRaises(RuntimeError):
            validate_sandbox(attrs, "image", "vol", "net", "run", started=True)
