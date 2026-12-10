"""One local release archive with a manifest shipped in the application image."""
import hashlib
import sqlite3
from contextlib import closing

from flask import Blueprint, Response, abort, render_template


FILES = {"field-guide.txt": b"Field guide, edition 1\n", "inventory.txt": b"Notebook\nCompass\n"}
MANIFEST = {name: hashlib.sha256(body).hexdigest() for name, body in FILES.items()}


def seal_archive(db):
    for name, expected in MANIFEST.items():
        row = db.execute("SELECT body FROM releases WHERE name=?", (name,)).fetchone()
        if row is None or not isinstance(row[0], bytes) or hashlib.sha256(row[0]).hexdigest() != expected:
            return False
    for op in ("INSERT", "UPDATE", "DELETE"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS seal_{op} BEFORE {op} ON releases "
                   "BEGIN SELECT RAISE(ABORT, 'sealed archive'); END")
    return True


def releases(path):
    pages = Blueprint("releases", __name__)
    with closing(sqlite3.connect(path)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='releases'").fetchone():
            db.execute("BEGIN")
            db.execute("CREATE TABLE releases (name TEXT PRIMARY KEY, body BLOB NOT NULL)")
            db.executemany("INSERT INTO releases VALUES (?, ?)", FILES.items())

    def verified(name):
        if name not in MANIFEST:
            abort(404)
        with closing(sqlite3.connect(path)) as db:
            row = db.execute("SELECT body FROM releases WHERE name=?", (name,)).fetchone()
        if not row or not isinstance(row[0], bytes) or hashlib.sha256(row[0]).hexdigest() != MANIFEST[name]:
            abort(409)
        return row[0]

    @pages.get("/")
    def index():
        return render_template("releases.html", names=MANIFEST)

    @pages.get("/releases/<name>")
    def detail(name):
        body = verified(name)
        return render_template("releases.html", name=name, digest=MANIFEST[name], size=len(body))

    @pages.get("/downloads/<name>")
    def download(name):
        return Response(verified(name), mimetype="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    return pages
