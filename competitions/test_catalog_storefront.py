import os
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless

import requests
from django.test import SimpleTestCase

from training_service.defense_protocol import proof
from .demo_round import localhost_instances


class CatalogStorefrontTests(SimpleTestCase):
    def exercise_catalog(self, instances):
        service = SimpleNamespace(pk=1, service=SimpleNamespace(runtime="catalog_http"))
        endpoint = SimpleNamespace(instance_id=uuid.uuid4(), team_service_id=1)
        token = secrets.token_hex(32)
        with tempfile.TemporaryDirectory() as folder, instances(Path(folder)) as launch, requests.Session() as client:
            client.trust_env = False  # Contact the local instance directly even on hosts with a proxy.
            _, port = launch(service, endpoint, token)
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 15
            while True:
                try:
                    client.get(base, timeout=2).raise_for_status()
                    break
                except requests.ConnectionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.1)

            def page(path, **params):
                return client.get(base + path, params=params, timeout=3)

            for protected in (False, True):
                if protected:
                    nonce = secrets.token_hex(32)
                    signature = proof(token, "apply", endpoint.instance_id, "catalog_http", nonce)
                    client.post(base + "/defense/apply", json={"nonce": nonce, "proof": signature},
                                  timeout=3).raise_for_status()
                listing = page("/", q="pocket")
                self.assertContainsText(listing, "Pocket compass")
                self.assertNotIn("Atlas", listing.text)
                self.assertContainsText(page("/product", name="Pocket compass"), "48 г")
                comparison = page("/compare", name=["Atlas", "Pocket compass"])
                for weight in ("240 г", "48 г"):
                    self.assertContainsText(comparison, weight)
                self.assertEqual(page("/catalog", q="pocket").json(), {"products": ["Pocket compass"]})
            self.assertContainsText(page("/", q="absent"), "Товары не найдены")
            self.assertEqual(page("/product", name="absent").status_code, 404)
            self.assertEqual(page("/compare", name=["Atlas", "Atlas"]).status_code, 400)
            self.assertEqual(page("/", q="x" * 81).status_code, 400)

    def assertContainsText(self, response, text):
        self.assertEqual(response.status_code, 200)
        self.assertIn(text, response.text)

    def test_local_catalog(self):
        self.exercise_catalog(localhost_instances)

    @skipUnless(os.environ.get("CTF_RUN_DOCKER_INTEGRATION") == "1", "requires disposable Docker resources")
    def test_docker_catalog(self):
        from .demo_docker import docker_instances
        self.exercise_catalog(docker_instances)
