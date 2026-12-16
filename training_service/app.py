"""Team services with separate public content and authenticated checker storage."""
import hashlib
import hmac
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from training_service import arena
from training_service.defense_protocol import proof
from training_service.storage import public_reader

def create_app(*, database, token, instance_id, runtime="training_http"):
    if runtime not in ("training_http", "catalog_http", "release_http"):
        raise ValueError("Unknown training runtime")
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("A dedicated checker token is required")
    instance = str(uuid.UUID(str(instance_id)))
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, value TEXT NOT NULL, expires_at REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS defense (id INTEGER PRIMARY KEY CHECK(id = 1))")
        arena.initialize(db)
        if runtime == "training_http":
            db.execute("CREATE TABLE IF NOT EXISTS public_notes (id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO public_notes VALUES (0, ?, ?)", ("Field notes", "Welcome to Notes"))
        if runtime == "catalog_http":
            from training_service.storefront import initialize_catalog, search_catalog, storefront
            initialize_catalog(db)
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=2048, DEBUG=False)
    app.register_blueprint(arena.arena(path, token, instance, runtime))

    @app.before_request
    def authenticate():
        if runtime == "catalog_http" and request.path.startswith("/notes"):
            return jsonify(error="missing"), 404
        if request.path.startswith("/checker/") and request.path != "/checker/challenge":
            provided = request.headers.get("Authorization", "")
            if not hmac.compare_digest(provided.encode(), ("Bearer " + token).encode()):
                return jsonify(error="unauthorized"), 403

    def data():
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    @contextmanager
    def connect():
        db = sqlite3.connect(path, timeout=2)
        try:
            with db:
                # Short grace period for get_flag after the attack deadline.
                db.execute("DELETE FROM notes WHERE expires_at < ?", (time.time() - 120,))
                db.execute("DELETE FROM arena_records WHERE expires_at < ?", (time.time() - 120,))
                yield db
        finally:
            db.close()

    @app.post("/checker/challenge")
    def challenge():
        nonce = data().get("nonce", "")
        if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{64}", nonce):
            return jsonify(error="invalid"), 400
        proof = hmac.new(token.encode(), (instance + ":" + nonce).encode(), hashlib.sha256).hexdigest()
        return jsonify(instance=instance, proof=proof)

    @app.post("/checker/put")
    def put():
        body = data()
        record_id, value, expiry = body.get("id"), body.get("value"), body.get("expires_at")
        if (type(record_id) is not int or not 0 < record_id < 2**63
                or not isinstance(value, str) or not re.fullmatch(r"CTF\{[0-9a-f]{64}\}", value)
                or type(expiry) not in (int, float) or not time.time() < expiry <= time.time() + 3600):
            return jsonify(error="invalid"), 400
        classic = body.get("classic", False)
        if type(classic) is not bool:
            return jsonify(error="invalid"), 400
        with connect() as db:
            ordinary = db.execute("SELECT value, expires_at FROM notes WHERE id=?", (record_id,)).fetchone()
            game = arena.stored(db, runtime, record_id)
            old, other = (game, ordinary) if classic else (ordinary, game)
            if other or (old and old != (value, expiry)):
                return jsonify(error="conflict"), 409
            if classic:
                if not old:
                    arena.install(db, runtime, record_id, value, expiry)
                return jsonify(stored=True, classic=True)
            db.execute("INSERT OR IGNORE INTO notes VALUES (?, ?, ?)", (record_id, value, expiry))
        return jsonify(stored=True)

    @app.post("/checker/get")
    def get():
        body = data()
        record_id = body.get("id")
        if type(record_id) is not int or not 0 < record_id < 2**63:
            return jsonify(error="invalid"), 400
        with connect() as db:
            if body.get("classic") is True:
                row = arena.stored(db, runtime, record_id)
            else:
                row = db.execute("SELECT value FROM notes WHERE id=?", (record_id,)).fetchone()
        return (jsonify(value=row[0]), 200) if row else (jsonify(error="missing"), 404)

    @app.post("/checker/health")
    def health():
        with connect() as db:
            db.execute("SELECT count(*) FROM notes").fetchone()
            if runtime == "catalog_http" and not search_catalog(path, "Atlas")[0]:
                return jsonify(healthy=False)
        return jsonify(healthy=True)

    @app.post("/defense/apply")
    def apply_defense():
        body = data()
        nonce, signature = body.get("nonce"), body.get("proof")
        if (not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{64}", nonce)
                or not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature)
                or not hmac.compare_digest(proof(token, "apply", instance, runtime, nonce), signature)):
            return jsonify(error="unauthorized"), 403
        with connect() as db:
            if runtime == "training_http":
                db.execute("DELETE FROM memo_readers")
            if runtime == "release_http":
                from training_service.releases import seal_archive
                if not seal_archive(db):
                    return jsonify(error="manifest mismatch"), 409
            arena.protect(db, runtime)
            db.execute("INSERT OR IGNORE INTO defense VALUES (1)")
        # The transaction has committed before the confirmation is signed.
        return jsonify(proof=proof(token, "confirmed", instance, runtime, nonce))

    if runtime == "training_http":
        from training_service.memos import MEMO_REQUEST_LIMIT, memos
        app.config["MEMO_REQUEST_LIMIT"] = MEMO_REQUEST_LIMIT
        app.register_blueprint(memos(path))

        def public_page(record_id=None):
            with public_reader(path) as (db, _):
                if record_id is None:
                    return db.execute("SELECT id, title FROM public_notes ORDER BY id LIMIT 256").fetchall()
                if record_id < 2**63:
                    return db.execute("SELECT title, body FROM public_notes WHERE id=?", (record_id,)).fetchone()

        @app.get("/")
        def notebook():
            return render_template("notes.html", entries=public_page())

        @app.get("/read/<int:record_id>")
        def read_note(record_id):
            row = public_page(record_id)
            return render_template("notes.html", entry=row) if row else (jsonify(error="missing"), 404)

        @app.get("/notes")
        def notes():
            return jsonify(notes=[key for key, title in public_page()])

        @app.get("/notes/<int:record_id>")
        def note(record_id):
            row = public_page(record_id)
            return jsonify(value=row[1]) if row else (jsonify(error="missing"), 404)

    if runtime == "catalog_http":
        app.register_blueprint(storefront(path))
    else:
        @app.get("/catalog")
        def catalog_unavailable():
            return jsonify(error="missing"), 404
    if runtime == "release_http":
        from training_service.releases import releases
        app.register_blueprint(releases(path))
    return app


def main():
    import signal
    from threading import Event
    from waitress import create_server, wasyncore

    app = create_app(database="/data/notes.sqlite3", token=os.environ["CHECKER_TOKEN"],
                     instance_id=os.environ["CHECKER_INSTANCE"], runtime=os.environ.get("TRAINING_RUNTIME", "training_http"))
    request_limit = app.config.get("MEMO_REQUEST_LIMIT", app.config["MAX_CONTENT_LENGTH"])
    # This process is PID 1 in the training image. Handle Docker's SIGTERM
    # explicitly and leave time for in-flight database writes before SIGKILL.
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    sockets = {}
    server = create_server(app, host="0.0.0.0", port=5000, threads=4, map=sockets,
                           max_request_body_size=request_limit, channel_timeout=10)
    try:
        while not stop.is_set():
            wasyncore.loop(timeout=.2, map=sockets, count=1)
    finally:
        server.close()
        server.task_dispatcher.shutdown(timeout=3)
        wasyncore.close_all(map=sockets)


if __name__ == "__main__":
    main()
