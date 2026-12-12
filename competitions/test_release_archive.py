import hashlib
import secrets
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from training_service.app import create_app
from training_service.defense_protocol import proof
from training_service.releases import restore_archive
from .checker_http import HTTPChecker
from .checker_protocol import ProtocolFailure
from .checker_scenarios import check_releases


class ReleaseArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "instance.sqlite3"
        self.token = secrets.token_hex(32)
        self.instance = uuid.uuid4()
        self.client = create_app(database=self.path, token=self.token, instance_id=self.instance,
                                 runtime="release_http").test_client()

    def seal(self):
        nonce = secrets.token_hex(32)
        return self.client.post("/defense/apply", json={
            "nonce": nonce, "proof": proof(self.token, "apply", self.instance, "release_http", nonce),
        })

    def test_compare_local_digest_and_verify_complete_portable_manifest(self):
        manifest = self.client.get("/SHA256SUMS")
        self.assertEqual(manifest.status_code, 200)
        self.assertIn("attachment", manifest.headers["Content-Disposition"])
        sums = {name: digest for digest, name in (line.split("  ") for line in manifest.text.splitlines())}
        self.assertEqual(set(sums), {"field-guide.txt", "inventory.txt"})
        for name, digest in sums.items():
            download = self.client.get("/downloads/" + name)
            self.assertEqual(digest, hashlib.sha256(download.data).hexdigest())
            url = f"/releases/{name}/verify"
            self.assertIn("сумма совпадает", self.client.post(url, data={"digest": digest.upper()}).text)
            self.assertIn("отличается", self.client.post(url, data={"digest": "0" * 64}).text)
            self.assertEqual(self.client.post(url, data={"digest": "short"}).status_code, 400)
        self.assertEqual(self.client.get("/releases/not-published").status_code, 404)
        self.assertEqual(self.client.post("/restore").status_code, 404)

    def test_recover_missing_and_changed_files_preserves_other_storage_then_seals(self):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("INSERT INTO notes VALUES (2525, 'synthetic sentinel', 4102444800)")
                db.execute("DELETE FROM releases WHERE name='field-guide.txt'")
                db.execute("UPDATE releases SET body=? WHERE name='inventory.txt'", (b"changed sample",))
            self.assertEqual(self.client.get("/releases/inventory.txt").status_code, 409)
            self.assertEqual(self.client.get("/downloads/field-guide.txt").status_code, 409)
            self.assertEqual(self.seal().status_code, 409)
            self.assertEqual(restore_archive(self.path), 2)
            self.assertEqual(restore_archive(self.path), 0)
            self.assertEqual(self.seal().status_code, 200)
            self.assertIn("Защита включена", self.client.get("/").text)
            self.assertEqual(restore_archive(self.path), 0)
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("UPDATE releases SET body=? WHERE name='inventory.txt'", (b"fixture",))
            self.assertEqual(self.client.get("/downloads/inventory.txt").data, b"Notebook\nCompass\n")
            self.assertEqual(db.execute("SELECT value FROM notes WHERE id=2525").fetchone(), ("synthetic sentinel",))

    def test_failed_repair_rolls_back_all_publications(self):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("UPDATE releases SET body=?", (b"sample",))
                db.execute("CREATE TRIGGER simulate_failure BEFORE UPDATE ON releases "
                           "WHEN new.name='inventory.txt' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                restore_archive(self.path)
            self.assertEqual(db.execute("SELECT DISTINCT body FROM releases").fetchall(), [(b"sample",)])

    def test_unknown_publication_stops_repair_and_sealing(self):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("INSERT INTO releases VALUES ('unknown.txt', ?)", (b"fixture",))
            with self.assertRaisesRegex(ValueError, "неизвестные публикации"):
                restore_archive(self.path)
            self.assertEqual(self.seal().status_code, 409)
            self.assertEqual(self.client.get("/downloads/unknown.txt").status_code, 404)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM releases").fetchone(), (3,))

    def test_checker_rejects_wrong_manifest_or_other_download_even_with_http_200(self):
        checker = HTTPChecker(12345, self.instance, self.token, None, "release_http")
        for broken_path in (None, "/downloads/inventory.txt", "/SHA256SUMS"):
            with self.subTest(broken=broken_path):
                def read(path, code, media_type):
                    response = self.client.get(path)
                    self.assertEqual((response.status_code, response.mimetype), (200, media_type))
                    return b"synthetic mismatch" if path == broken_path else response.data

                with patch.object(checker, "read_public", side_effect=read):
                    if broken_path is None:
                        check_releases(checker)
                    else:
                        with self.assertRaises(ProtocolFailure) as caught:
                            check_releases(checker)
                        self.assertEqual((caught.exception.status, caught.exception.code), ("MUMBLE", "manifest"))
