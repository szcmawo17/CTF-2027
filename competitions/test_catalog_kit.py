import secrets
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest import TestCase

from training_service.app import create_app
from training_service.defense_protocol import proof
from training_service.storefront import catalog_reader


class CatalogKitTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "catalog.sqlite3"
        self.token = secrets.token_hex(32)
        self.instance = uuid.uuid4()

    def client(self):
        return create_app(database=self.path, instance_id=self.instance,
                          token=self.token, runtime="catalog_http").test_client()

    def protect(self, client):
        nonce = secrets.token_hex(32)
        signature = proof(self.token, "apply", self.instance, "catalog_http", nonce)
        self.assertEqual(client.post("/defense/apply", json={"nonce": nonce, "proof": signature}).status_code, 200)

    def test_calculator_and_safe_literal_search_survive_defense(self):
        client = self.client()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO products(name) VALUES (?)", ("Field_50% kit",))
            db.execute("CREATE TABLE private_marker (marker TEXT)")
            db.execute("INSERT INTO private_marker VALUES (?)", ("private fixture",))
            db.execute("ALTER TABLE products ADD COLUMN internal_marker TEXT")
        for protected in (False, True):
            if protected:
                self.protect(client)
            with self.subTest(protected=protected):
                for term, names in [("50%", ["Field_50% kit"]), ("_", ["Field_50% kit"]),
                                    ("engineer's", ["Engineer's notebook"]), ("private fixture", [])]:
                    result = client.get("/catalog", query_string={"q": term})
                    self.assertEqual(result.json, {"products": names})
                comparison = client.get("/compare?name=Atlas&name=Pocket+compass&qty=2&qty=3&limit=700")
                self.assertEqual(comparison.status_code, 200)
                self.assertIn("624 г", comparison.get_data(as_text=True))
                self.assertIn("Запас веса <output>76 г", comparison.get_data(as_text=True))
                over = client.get("/compare?name=Atlas&name=Pocket+compass&qty=2&qty=3&limit=500")
                self.assertIn("Перевес <output>124 г", over.get_data(as_text=True))
                with catalog_reader(self.path) as (db, active):
                    self.assertEqual(active, protected)
                    # Run the same fixed statement in both sessions and roll back the control.
                    change = "UPDATE product_specs SET grams=241 WHERE name='Atlas'"
                    if protected:
                        with self.assertRaises(sqlite3.DatabaseError):
                            db.execute(change)
                        with self.assertRaises(sqlite3.DatabaseError):
                            db.execute("SELECT marker FROM private_marker")
                        with self.assertRaises(sqlite3.DatabaseError):
                            db.execute("SELECT internal_marker FROM products")
                    else:
                        self.assertEqual(db.execute(change).rowcount, 1)
                        db.rollback()
        page = self.client().get("/product?name=Atlas")
        self.assertIn("240 г", page.get_data(as_text=True))

    def test_legacy_products_and_instance_specific_weights(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE products (name TEXT PRIMARY KEY)")
            db.execute("INSERT INTO products VALUES ('Existing item')")
        client = self.client()
        self.assertEqual(client.get("/product?name=Existing+item").status_code, 200)
        missing_weight = client.get("/compare?name=Existing+item&name=Atlas")
        self.assertIn("пока не указан вес", missing_weight.get_data(as_text=True))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE product_specs SET grams=250 WHERE name='Atlas'")
        self.protect(client)
        resumed = self.client().get("/compare?name=Atlas&name=Pocket+compass")
        self.assertIn("298 г", resumed.get_data(as_text=True))

    def test_reject_ambiguous_or_unbounded_input(self):
        client = self.client()
        for args in ("qty=3", "qty=3&qty=0", "qty=1&qty=100", "qty=-1&qty=2",
                     "limit=8.5", "limit=50001", "limit=4&limit=5", "qty=3&qty=1&qty=1"):
            with self.subTest(args=args):
                page = client.get("/compare?name=Atlas&name=Pocket+compass&" + args)
                self.assertEqual(page.status_code, 400)
                self.assertIn("Укажите количество", page.get_data(as_text=True))
        for path in ("/", "/catalog"):
            for query in ("q=x&q=y", "q=%0A", "q=" + "x" * 81):
                self.assertEqual(client.get(path + "?" + query).status_code, 400)
