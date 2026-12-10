import hashlib
import re
import secrets
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from training_service.app import create_app
from training_service.defense_protocol import proof
from training_service.storage import public_reader
from .checker_scenarios import SCENARIOS
from .models import Service
from .training_infrastructure import RUNTIME_IMAGES


class ServiceContractTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.token = secrets.token_hex(32)
        self.instance = uuid.uuid4()

    def app(self, runtime):
        return create_app(database=self.root / runtime, token=self.token,
                          instance_id=self.instance, runtime=runtime).test_client()

    def defend(self, client, runtime):
        nonce = secrets.token_hex(32)
        return client.post("/defense/apply", json={"nonce": nonce,
            "proof": proof(self.token, "apply", self.instance, runtime, nonce)})

    def test_registered_runtimes_have_checker_and_image(self):
        self.assertEqual(set(SCENARIOS), set(Service.HTTP_RUNTIMES))
        self.assertEqual(set(RUNTIME_IMAGES), set(SCENARIOS))

    def test_public_read_connection_changes_policy_after_confirmation(self):
        for runtime, statement in (("training_http", "UPDATE public_notes SET title=title WHERE 0"),
                                   ("catalog_http", "UPDATE products SET name=name WHERE 0")):
            client = self.app(runtime)
            path = self.root / runtime
            with public_reader(path) as (db, active):
                self.assertFalse(active)
                db.execute(statement)
            self.assertEqual(self.defend(client, runtime).status_code, 200)
            with public_reader(path) as (db, active):
                self.assertTrue(active)
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                    db.execute(statement)
            self.assertEqual(client.get("/").status_code, 200)

    def test_memos_require_the_key_expire_and_survive_reopening(self):
        runtime = "training_http"
        client = self.app(runtime)
        self.assertEqual(client.post("/memos/save", data={"body": "memo"},
                                     headers={"Origin": "https://example.invalid"}).status_code, 403)
        self.assertEqual(client.post("/memos/save", json={"body": "a" * 501}).status_code, 400)
        for protected in (False, True):
            if protected:
                self.defend(client, runtime)
            saved = client.post("/memos/save", json={"body": "Private sample"}).json
            key = saved["key"]
            client = self.app(runtime)
            self.assertEqual(client.post("/memos/read", json={"key": key}).json, {"body": "Private sample"})
            self.assertEqual(client.post("/memos/read", json={"key": "0"*64}).status_code, 404)
            self.assertNotIn(b"Private sample", client.get("/").data)
            with closing(sqlite3.connect(self.root / runtime)) as db:
                digest, expiry = db.execute("SELECT digest, expires FROM private_memos").fetchone()
                self.assertEqual(digest, hashlib.sha256(key.encode()).hexdigest())
            with patch("training_service.memos.time.time", return_value=expiry):
                self.assertEqual(client.post("/memos/read", json={"key": key}).status_code, 404)

    def test_browser_memo_is_scoped_to_its_instance_and_releases_capacity(self):
        client = self.app("training_http")
        form = {"Origin": "http://localhost"}
        response = client.post("/memos/save", data={"body": "Survey <A>"}, headers=form)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        key = re.search(r"<code>([0-9a-f]{64})</code>", response.get_data(as_text=True))[1]
        self.assertIn(b"Survey &lt;A&gt;", client.post("/memos/read", data={"key": key}, headers=form).data)
        other = create_app(database=self.root/"other", token=secrets.token_hex(32),
                           instance_id=uuid.uuid4()).test_client()
        self.assertEqual(other.post("/memos/read", json={"key": key}).status_code, 404)
        with closing(sqlite3.connect(self.root/"training_http")) as db, db:
            expiry = db.execute("SELECT expires FROM private_memos").fetchone()[0]
            db.executemany("INSERT INTO private_memos VALUES (?, 'fixture', ?)",
                           [(f"sample-{n}", expiry) for n in range(127)])
        self.assertEqual(client.post("/memos/save", json={"body": "Next"}).status_code, 429)
        self.assertEqual(client.post("/memos/delete", data={"key": key}, headers=form).status_code, 200)
        self.assertEqual(client.post("/memos/read", json={"key": key}).status_code, 404)
        self.assertEqual(client.post("/memos/save", json={"body": "Next"}).status_code, 200)

    def test_archive_rejects_damaged_file_and_seals_only_valid_release(self):
        runtime = "release_http"
        client = self.app(runtime)
        url = "/downloads/field-guide.txt"
        original = client.get(url).data
        self.assertEqual(original, b"Field guide, edition 1\n")
        with closing(sqlite3.connect(self.root / runtime)) as db:
            with db:
                db.execute("UPDATE releases SET body=? WHERE name='field-guide.txt'", (b"damaged",))
            self.assertEqual(client.get(url).status_code, 409)
            self.assertEqual(self.defend(client, runtime).status_code, 409)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM defense").fetchone()[0], 0)
            with db:
                db.execute("UPDATE releases SET body=? WHERE name='field-guide.txt'", (original,))
            self.assertEqual(self.defend(client, runtime).status_code, 200)
            for statement in ("UPDATE releases SET body=X'00'", "DELETE FROM releases",
                              "INSERT OR REPLACE INTO releases VALUES ('field-guide.txt', X'00')"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "sealed archive"), db:
                    db.execute(statement)
        self.assertEqual(self.app(runtime).get(url).data, original)
        self.assertEqual(client.get("/downloads/unpublished.txt").status_code, 404)
