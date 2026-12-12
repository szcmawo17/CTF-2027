"""One local release archive with a manifest shipped in the application image."""
import argparse
import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from flask import Blueprint, Response, abort, render_template, request


FILES = {"field-guide.txt": b"Field guide, edition 1\n", "inventory.txt": b"Notebook\nCompass\n"}
MANIFEST = {name: hashlib.sha256(body).hexdigest() for name, body in FILES.items()}
DESCRIPTIONS = {
    "field-guide.txt": "Памятка для полевой группы. Первое издание.",
    "inventory.txt": "Список снаряжения для проверки комплекта перед выходом.",
}


def verified_body(db, name):
    # Check the expected size before loading a BLOB from the mutable volume.
    row = db.execute("SELECT body FROM releases WHERE name=? AND typeof(body)='blob' AND length(body)=?",
                     (name, len(FILES[name]))).fetchone()
    if row and hashlib.sha256(row[0]).hexdigest() == MANIFEST[name]:
        return row[0]
    return None


def seal_archive(db):
    if db.execute("SELECT COUNT(*) FROM releases").fetchone()[0] != len(FILES):
        return False
    if any(verified_body(db, name) is None for name in FILES):
        return False
    for op in ("INSERT", "UPDATE", "DELETE"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS seal_{op} BEFORE {op} ON releases "
                   "BEGIN SELECT RAISE(ABORT, 'sealed archive'); END")
    return True


def restore_archive(path):
    """Repair known publications from this image in one transaction. Keep other tables intact."""
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        protected = db.execute("SELECT 1 FROM defense WHERE id=1").fetchone()
        names = db.execute("SELECT name FROM releases LIMIT ?", (len(FILES) + 1,))
        if any(name not in FILES for name, in names):
            raise ValueError("Обнаружены неизвестные публикации. Требуется проверка оператором.")
        damaged = [name for name in FILES if verified_body(db, name) is None]
        if protected and damaged:
            raise ValueError("Защищённый архив повреждён. Требуется проверка хранилища оператором.")
        for name in damaged:
            db.execute("INSERT INTO releases(name, body) VALUES (?, ?) "
                       "ON CONFLICT(name) DO UPDATE SET body=excluded.body", (name, FILES[name]))
        if any(verified_body(db, name) is None for name in damaged):
            raise ValueError("Не удалось подтвердить восстановление архива.")
        return len(damaged)


def releases(path):
    pages = Blueprint("releases", __name__)
    with closing(sqlite3.connect(path)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='releases'").fetchone():
            db.execute("BEGIN")
            db.execute("CREATE TABLE releases (name TEXT PRIMARY KEY, body BLOB NOT NULL)")
            db.executemany("INSERT INTO releases VALUES (?, ?)", FILES.items())

    def entry(name):
        if name not in MANIFEST:
            abort(404)
        with closing(sqlite3.connect(path)) as db:
            return verified_body(db, name)

    def card(name, *, healthy, **kwargs):
        return render_template("releases.html", name=name, digest=MANIFEST[name], size=len(FILES[name]),
                               description=DESCRIPTIONS[name], healthy=healthy, **kwargs)

    @pages.get("/")
    def index():
        with closing(sqlite3.connect(path)) as db:
            protected = db.execute("SELECT 1 FROM defense WHERE id=1").fetchone() is not None
        return render_template("releases.html", descriptions=DESCRIPTIONS, protected=protected)

    @pages.get("/SHA256SUMS")
    def manifest():
        lines = "".join(f"{digest}  {name}\n" for name, digest in MANIFEST.items())
        return Response(lines, mimetype="text/plain",
                        headers={"Content-Disposition": 'attachment; filename="SHA256SUMS"'})

    @pages.get("/releases/<name>")
    def detail(name):
        healthy = entry(name) is not None
        return card(name, healthy=healthy), 200 if healthy else 409

    @pages.post("/releases/<name>/verify")
    def verify_digest(name):
        if entry(name) is None:
            return card(name, healthy=False), 409
        digest = request.form.get("digest", "").strip().lower()
        if not re.fullmatch("[0-9a-f]{64}", digest):
            return card(name, healthy=True, message="Введите 64 шестнадцатеричных символа."), 400
        message = ("Контрольная сумма совпадает с манифестом." if digest == MANIFEST[name]
                   else "Контрольная сумма отличается от манифеста.")
        return card(name, healthy=True, message=message)

    @pages.get("/downloads/<name>")
    def download(name):
        body = entry(name)
        if body is None:
            return card(name, healthy=False), 409
        return Response(body, mimetype="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    return pages


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Восстановить известные публичные файлы из эталона образа.")
    parser.add_argument("operation", choices=["restore"])
    parser.add_argument("--database", type=Path, default=Path("/data/notes.sqlite3"))
    args = parser.parse_args()
    try:
        count = restore_archive(args.database)
    except (sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Восстановление не выполнено: {error}\n")
    print(f"Восстановлено файлов: {count}")
