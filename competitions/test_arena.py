"""Policy checks with known test records. No flag collection or submission."""
import hashlib
import secrets
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from training_service.app import create_app
from training_service.arena_protocol import ACTIONS, make_request
from training_service.defense_protocol import proof

from .checker_http import HTTPChecker, ProtocolFailure
from .checker_protocol import CheckerStatus
from .demo_round import localhost_instances
from .game_services import open_round
from .gateway_http import PublicReply, fetch_arena
from .models import CheckerEndpoint, Competition, TeamService
from .test_real_checker import HTTPFixtures


class ApplicationPolicyTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.instance = uuid.uuid4()
        self.token = secrets.token_hex(32)
        self.headers = {"Authorization": "Bearer " + self.token}
        self.record = dict(id=14, value="CTF{" + "1" * 32 + "2" * 32 + "}",
                           expires_at=time.time() + 180, classic=True)

    def app(self, runtime):
        return create_app(database=self.root / (runtime + ".sqlite3"), token=self.token,
                          instance_id=self.instance, runtime=runtime).test_client()

    def test_guest_visibility_and_saved_links_after_defense_and_restart(self):
        fixtures = (
            ("training_http", "shift-1234abcd", "shared", "brief", "appendix"),
            ("catalog_http", "lot-1234abcd", "lookup", "lot", "quote"),
            ("release_http", "rc-1234abcd", "index", "manifest", "download"),
        )
        for runtime, ref, listing, first, second in fixtures:
            with self.subTest(runtime=runtime):
                client = self.app(runtime)

                def read(action, reference=ref, record=14):
                    message = make_request(self.token, self.instance, runtime, action, record, reference)
                    return client.post("/arena/" + action, json=message)

                with patch("training_service.arena.secrets.token_hex", return_value="1234abcd"):
                    installed = client.post("/checker/put", headers=self.headers, json=self.record)
                self.assertEqual(installed.json, {"stored": True, "classic": True})
                self.assertEqual(client.post("/checker/get", headers=self.headers, json={"id": 14}).status_code, 404)
                self.assertEqual(client.post("/checker/put", headers=self.headers,
                                             json=dict(self.record, classic=False)).status_code, 409)
                listing_ref = ref if listing == "lookup" else ""
                self.assertIn(ref.encode(), read(listing, listing_ref).data)
                a, b = read(first), read(second)
                self.assertEqual((a.status_code, b.status_code), (200, 200))
                self.assertIn(b"1" * 32, a.data)
                self.assertNotIn(b"2" * 32, a.data)
                self.assertIn(b"2" * 32, b.data)
                self.assertNotIn(b"1" * 32, b.data)
                self.assertNotIn(b"CTF{", a.data + b.data)
                self.assertEqual(read(first, "absent").status_code, 404)
                if runtime == "release_http":
                    self.assertIn(hashlib.sha256(b.data).hexdigest().encode(), a.data)
                if runtime == "catalog_http":
                    self.assertNotIn(b"/lot/", read("lookup", "absent").data)
                    self.assertEqual(read("lookup", "invalid value").status_code, 403)

                nonce = secrets.token_hex(32)
                signature = proof(self.token, "apply", self.instance, runtime, nonce)
                self.assertEqual(client.post("/defense/apply", json={"nonce": nonce, "proof": signature}).status_code, 200)
                for restarted in (False, True):
                    if restarted:
                        client = self.app(runtime)
                    self.assertEqual(client.post("/checker/put", headers=self.headers, json=self.record).status_code, 200)
                    self.assertNotIn(ref.encode(), read(listing, listing_ref).data)
                    for operation in (first, second):
                        denied = read(operation)
                        self.assertEqual(denied.status_code, 403)
                        self.assertNotIn(b"1" * 32, denied.data)
                        self.assertNotIn(b"2" * 32, denied.data)
                    check = client.post("/checker/get", headers=self.headers, json={"id": 14, "classic": True})
                    self.assertTrue(check.json["value"] == self.record["value"])
                with patch("training_service.arena.secrets.token_hex", return_value="1234abcd"):
                    self.assertEqual(client.post("/checker/put", headers=self.headers,
                                                 json=dict(self.record, id=15)).status_code, 200)
                self.assertEqual(read(first, record=15).status_code, 403)

    def test_signed_read_is_scoped_and_expires_before_the_checker_grace_period(self):
        client = self.app("training_http")
        client.post("/checker/put", headers=self.headers, json=self.record)
        message = make_request(self.token, self.instance, "training_http", "index", 14, "")
        other = make_request(self.token, uuid.uuid4(), "training_http", "index", 14, "")
        for invalid in ({}, other, dict(message, record=15), dict(message, ref="other"), dict(message, extra=True)):
            self.assertEqual(client.post("/arena/index", json=invalid).status_code, 403)
        self.assertEqual(client.post("/arena/shared", json=message).status_code, 403)
        self.assertEqual(client.post("/arena/index", headers=self.headers, json={}).status_code, 403)
        self.assertEqual(client.post("/checker/get", json=message).status_code, 403)
        with patch("time.time", return_value=self.record["expires_at"] + 1):
            self.assertEqual(client.post("/arena/index", json=message).status_code, 403)
            fresh = make_request(self.token, self.instance, "training_http", "index", 14, "")
            self.assertEqual(client.post("/arena/index", json=fresh).status_code, 404)
            self.assertEqual(client.post("/checker/get", headers=self.headers,
                                         json={"id": 14, "classic": True}).status_code, 200)

    def test_real_http_two_instances_per_runtime_and_normal_user_functions(self):
        for runtime in ACTIONS:
            with self.subTest(runtime=runtime), localhost_instances(self.root) as launch:
                clients = []
                service = SimpleNamespace(service=SimpleNamespace(runtime=runtime))
                for i in range(2):
                    endpoint = SimpleNamespace(instance_id=uuid.uuid4())
                    token = secrets.token_hex(32)
                    _, port = launch(service, endpoint, token)
                    checker = HTTPChecker(port, endpoint.instance_id, token, time.time() + 180, runtime, classic=True)
                    value = "CTF{" + secrets.token_hex(32) + "}"
                    self.assertEqual(checker.put_flag(i, 17, value), CheckerStatus.OK)
                    clients.append((checker, hashlib.sha256(value.encode()).hexdigest()))
                    self.assertEqual(checker.check_service(i), CheckerStatus.OK)
                    entry = fetch_arena(port, endpoint.instance_id, token, runtime, 17, "index", "")
                    self.assertEqual(entry.status, 200)
                    self.assertNotIn(b"CTF{", entry.body)
                self.assertNotEqual(clients[0][1], clients[1][1])
                self.assertEqual(clients[0][0].apply_defense(runtime), CheckerStatus.OK)
                for i, (checker, digest) in enumerate(clients):
                    self.assertEqual(checker.check_service(i), CheckerStatus.OK)
                    self.assertEqual(checker.get_flag(i, 17, digest), CheckerStatus.OK)
                    self.assertEqual(checker.get_flag(i, 17, clients[1 - i][1]), CheckerStatus.MUMBLE)

    def test_wrong_game_image_and_invalid_reply_are_rejected(self):
        checker = HTTPChecker(55000, self.instance, self.token, time.time() + 180, classic=True)
        with patch.object(checker, "_identify"), patch.object(checker, "_post", return_value={"stored": True}):
            with self.assertRaises(ProtocolFailure) as raised:
                checker.put_flag(1, 14, self.record["value"])
            self.assertEqual(raised.exception.code, "classic_image")
        with patch.object(HTTPChecker, "_identify"), patch("competitions.gateway_http.http.client.HTTPConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"<main>unverified</main>"
            response.headers.get_content_type.return_value = "text/html"
            response.getheader.return_value = "0" * 64
            self.assertIsNone(fetch_arena(55000, self.instance, self.token, "training_http", 14, "index", ""))


class ArenaGatewayTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.game = self.competition
        self.game.refresh_from_db()
        self.game.automatic = True
        self.game.save()
        TeamService.objects.update(status="running")
        self.current = open_round(self.game, self.organizer, number=1, backend="http", scheduled=True)
        self.item = self.blue_p.services.get()
        self.target = self.current.flags.get(team_service=self.item)
        self.url = reverse("opponent_app", args=[self.game.pk, self.target.pk])
        self.client.force_login(self.alice)

    @patch("competitions.gateway.bounded_call")
    def test_only_live_registered_target_and_permitted_read(self, call):
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.drain()
        self.assertContains(self.client.get(reverse("game_detail", args=[self.game.pk])), self.url)
        peer = Client()
        self.assertEqual(peer.get(self.url).status_code, 302)
        for user, status in ((self.bob, 404), (self.charlie, 403), (self.organizer, 403)):
            peer.force_login(user)
            self.assertEqual(peer.get(self.url).status_code, status)
        self.assertEqual(self.client.get(reverse("team_app", args=[self.game.pk, self.item.pk])).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 405)
        other = Competition.objects.create(name="Other", automatic=True, status="running")
        self.assertEqual(self.client.get(reverse("opponent_app", args=[other.pk, self.target.pk])).status_code, 403)
        for suffix in ("checker/get", "defense/apply", "memos/", "download/?ref=rc", "?url=local",
                       "brief/?ref=x&ref=y", "brief/?ref=bad/path"):
            self.assertEqual(self.client.get(self.url + suffix).status_code, 404)
        call.assert_not_called()
        call.return_value = PublicReply(200, "text/html", b'<main><a href="/shared/">Shared</a></main>')
        response = self.client.get(self.url)
        self.assertContains(response, self.url + "shared/")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        call.return_value = PublicReply(200, "text/html", b'<main><a href="/checker/get">No</a></main>')
        self.assertEqual(self.client.get(self.url).status_code, 502)
        CheckerEndpoint.objects.filter(team_service=self.item).update(port=60000)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(call.call_count, 2)

    @patch("competitions.gateway.bounded_call")
    def test_closed_round_and_other_modes_are_excluded(self, call):
        self.drain()
        for mode, auto in (("practice", True), ("investigation", True), ("classic", False)):
            Competition.objects.filter(pk=self.game.pk).update(play_mode=mode, automatic=auto)
            self.assertEqual(self.client.get(self.url).status_code, 404)
        call.assert_not_called()
        Competition.objects.filter(pk=self.game.pk).update(play_mode="classic", automatic=True)

        def expire(*args):
            self.current.started_at = timezone.now() - timedelta(seconds=40)
            self.current.expires_at = timezone.now() - timedelta(seconds=1)
            self.current.save()
            return PublicReply(200, "text/html", b"<main>stale</main>")

        call.side_effect = expire
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        call.assert_called_once()
