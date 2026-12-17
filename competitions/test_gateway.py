import re
from unittest.mock import patch

from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from .gateway_http import MAX_RESPONSE, PublicReply, fetch_public
from .models import Competition, TeamService
from .test_real_checker import HTTPFixtures


@override_settings(MANAGED_ACCESS=True)
class TeamGatewayTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        TeamService.objects.update(status="running")
        self.competition.refresh_from_db()
        self.item = self.red_p.services.get()
        self.url = reverse("team_app", args=[self.competition.pk, self.item.pk])
        self.client = Client(enforce_csrf_checks=True)

    def test_external_peer_cannot_use_loopback_profile(self):
        self.assertEqual(self.client.get(self.url, REMOTE_ADDR="192.0.2.1",
                                         HTTP_X_FORWARDED_FOR="127.0.0.1").status_code, 403)

    @patch("competitions.gateway.bounded_call")
    def test_scoped_to_active_frozen_team_and_verified_binding(self, call):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(self.charlie)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.alice)
        other = Competition.objects.create(name="Other", status="running",
            roster_frozen_at=self.competition.roster_frozen_at)
        self.assertEqual(self.client.get(reverse("team_app", args=[other.pk, self.item.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("team_app", args=[self.competition.pk, 999999])).status_code, 404)
        for path in ("checker/get", "checker/challenge", "defense/apply", "admin/", "catalog",
                     "http://localhost/", "../", "memos/save", "downloads/inventory.txt"):
            self.assertEqual(self.client.get(self.url + path).status_code, 404)
        self.assertEqual(self.client.get(self.url, {"url": "http://localhost/"}).status_code, 400)
        TeamService.objects.filter(pk=self.item.pk).update(host_port=53535)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        TeamService.objects.filter(pk=self.item.pk).update(host_port=self.item.host_port)
        Competition.objects.filter(pk=self.competition.pk).update(status="finished")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        call.assert_not_called()

    @patch("competitions.gateway.bounded_call")
    def test_rebuild_forms_and_drop_browser_credentials(self, call):
        self.client.force_login(self.alice)
        game = self.client.get(reverse("game_detail", args=[self.competition.pk]))
        self.assertContains(game, self.url)
        self.assertNotContains(game, "127.0.0.1:")
        call.return_value = PublicReply(200, "text/html", b'<main><script src="/other"></script>'
            b'<form method="post" action="/memos/save"><button onclick="bad()">Save</button></form></main>')
        page = self.client.get(self.url + "memos")
        self.assertContains(page, self.url + "memos/save")
        self.assertContains(page, "csrfmiddlewaretoken")
        self.assertNotContains(page, "<script")
        self.assertNotContains(page, "onclick")
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertIn("default-src 'none'", page.headers["Content-Security-Policy"])
        self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
        url = self.url + "memos/save"
        origin = "http://testserver"
        self.assertEqual(self.client.post(url, {"body": "sample"}, HTTP_ORIGIN=origin).status_code, 403)
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode()).group(1)
        fields = {"body": "sample", "csrfmiddlewaretoken": token}
        for invalid in ("null", "https://other.invalid"):
            self.assertEqual(self.client.post(url, fields, HTTP_ORIGIN=invalid).status_code, 403)
        call.assert_called_once()
        response = self.client.post(url, fields, HTTP_ORIGIN=origin, HTTP_AUTHORIZATION="browser")
        self.assertEqual(response.status_code, 200)
        payload = call.call_args.args[1]
        self.assertEqual(payload["values"], [("body", "sample")])
        self.assertNotIn("browser", str(payload))
        self.assertEqual(payload["port"], self.item.host_port)
        call.return_value = PublicReply(200, "text/html", b'<main><a href="/checker/get">bad</a></main>')
        self.assertEqual(self.client.get(self.url).status_code, 502)

    @patch("competitions.gateway_http.HTTPChecker._identify")
    @patch("competitions.gateway_http.http.client.HTTPConnection")
    def test_refuses_redirects_and_oversize_responses(self, connection, identify):
        response = connection.return_value.getresponse.return_value
        for status, data in ((302, b"redirect"), (200, b"a" * (MAX_RESPONSE + 1))):
            response.status = status
            response.read.return_value = data
            self.assertIsNone(fetch_public(12345, "sample", "", "training_http", "GET", "/", []))
        response.read.assert_called_once_with(MAX_RESPONSE + 1)
        self.assertEqual(connection.call_count, 2)
