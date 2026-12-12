import hashlib
import secrets
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from training_service.app import create_app
from training_service.defense_protocol import proof


class NotebookPermissionTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "notes.sqlite3"
        self.token = secrets.token_hex(32)
        self.instance = uuid.uuid4()
        self.client = self.reopen()

    def reopen(self):
        return create_app(database=self.path, token=self.token, instance_id=self.instance).test_client()

    def memo(self, action, **data):
        return self.client.post("/memos/" + action, json=data)

    def test_reader_can_only_read_and_owner_can_rotate_or_revoke(self):
        owner = self.memo("save", body="Survey A").json["key"]
        reader = self.memo("share", key=owner).json["reader_key"]
        self.assertNotEqual(owner, reader)
        self.assertEqual(self.memo("read", key=reader).json, {"body": "Survey A"})
        for action in ("update", "share", "revoke", "delete"):
            with self.subTest(action=action):
                self.assertEqual(self.memo(action, key=reader, body="Survey B").status_code, 404)
        self.assertEqual(self.memo("update", key=owner, body="Survey B").json, {"updated": True})
        self.assertEqual(self.memo("read", key=reader).json, {"body": "Survey B"})
        second = self.memo("share", key=owner).json["reader_key"]
        self.assertEqual(self.memo("read", key=reader).status_code, 404)
        self.assertEqual(self.memo("read", key=second).status_code, 200)
        self.assertTrue(self.memo("revoke", key=owner).json["revoked"])
        self.assertEqual(self.memo("read", key=second).status_code, 404)

    def test_signed_policy_closes_existing_shares_and_owner_keeps_control(self):
        owner = self.memo("save", body="Private sample").json["key"]
        reader = self.memo("share", key=owner).json["reader_key"]
        self.assertEqual(self.memo("read", key=reader).status_code, 200)
        for path in ("/", "/read/0", "/notes", "/notes/0", "/memos"):
            self.assertNotIn(b"Private sample", self.client.get(path).data)
        nonce = secrets.token_hex(32)
        signature = proof(self.token, "apply", self.instance, "training_http", nonce)
        self.assertEqual(self.client.post("/defense/apply", json={"nonce": nonce, "proof": signature}).status_code, 200)
        self.client = self.reopen()
        self.assertIn("только владельцы", self.client.get("/memos").get_data(as_text=True))
        self.assertEqual(self.memo("read", key=reader).status_code, 404)
        self.assertEqual(self.memo("share", key=owner).status_code, 403)
        self.assertTrue(self.memo("update", key=owner, body="Retained").json["updated"])
        self.assertEqual(self.memo("read", key=owner).json, {"body": "Retained"})
        self.assertTrue(self.memo("delete", key=owner).json["deleted"])
        self.assertEqual(self.memo("read", key=owner).status_code, 404)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memo_readers").fetchone()[0], 0)

    def test_upgrade_and_expiry_preserve_original_storage_deadline(self):
        self.path = self.path.with_name("earlier-instance.sqlite3")
        owner = secrets.token_hex(32)
        expires = int(time.time()) + 100
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE private_memos(digest TEXT PRIMARY KEY, body TEXT NOT NULL, expires INTEGER NOT NULL)")
            db.execute("INSERT INTO private_memos VALUES (?, ?, ?)",
                       (hashlib.sha256(owner.encode()).hexdigest(), "Old note", expires))
        self.client = self.reopen()
        with patch("training_service.memos.time.time", return_value=expires - 1):
            self.assertTrue(self.memo("update", key=owner, body="New text").json["updated"])
            reader = self.memo("share", key=owner).json["reader_key"]
        with patch("training_service.memos.time.time", return_value=expires):
            self.assertEqual(self.memo("read", key=reader).status_code, 404)
            self.assertEqual(self.memo("read", key=owner).status_code, 404)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memo_readers").fetchone()[0], 0)
