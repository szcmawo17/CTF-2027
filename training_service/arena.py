"""Synthetic, intentionally published match content. No access to personal or checker records."""
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing

from flask import Blueprint, Response, render_template, request

from training_service.arena_protocol import ACTIONS, authentic_request, sign_reply


# The exercise models a bad default in each application's publication policy.
# A classic record lives here instead of the checker's opaque notes store.
POLICIES = {
    "training_http": ("shared", "owners"),
    "catalog_http": ("listed", "internal"),
    "release_http": ("preview", "withdrawn"),
}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS arena_records (
        id INTEGER PRIMARY KEY, runtime TEXT NOT NULL, ref TEXT NOT NULL,
        policy TEXT NOT NULL, first_half TEXT NOT NULL, second_half TEXT NOT NULL,
        checksum TEXT NOT NULL, expires_at REAL NOT NULL
    )""")


def attachment(ref, second):
    return f"Build {ref}\nChannel: preview\nStamp 2/2: {second}\n".encode("ascii")


def install(db, runtime, record, value, expiry):
    """The enclosing PUT transaction serializes issuance and defense."""
    prefix = {"training_http": "shift", "catalog_http": "lot", "release_http": "rc"}[runtime]
    ref = f"{prefix}-{secrets.token_hex(4)}"
    protected = db.execute("SELECT 1 FROM defense WHERE id=1").fetchone() is not None
    first, second = value[4:36], value[36:-1]
    checksum = hashlib.sha256(attachment(ref, second)).hexdigest() if runtime == "release_http" else ""
    db.execute("INSERT INTO arena_records VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (record, runtime, ref, POLICIES[runtime][protected], first, second, checksum, expiry))


def stored(db, runtime, record):
    """Checker-only verification reads the underlying data regardless of visibility."""
    row = db.execute("SELECT first_half, second_half, expires_at FROM arena_records WHERE id=? AND runtime=?",
                     (record, runtime)).fetchone()
    if row:
        return "CTF{" + row[0] + row[1] + "}", row[2]


def protect(db, runtime):
    db.execute("UPDATE arena_records SET policy=? WHERE runtime=?", (POLICIES[runtime][1], runtime))


def page(action, status=200, **values):
    return Response(render_template("arena.html", action=action, **values), status, mimetype="text/html")


def notes(row, action):
    if action in ("index", "shared"):
        return page(action, ref=row["ref"], visible=row["visible"])
    return page(action, ref=row["ref"], stamp=row["stamp"])


def catalog(row, action):
    if action == "index":
        return page(action, ref=row["ref"])
    if action == "lookup":
        return page(action, ref=row["ref"], found=row["visible"] and row["matches"])
    return page(action, ref=row["ref"], stamp=row["stamp"])


def archive(row, action):
    ref = row["ref"]
    if action == "index":
        return page(action, ref=ref, visible=row["visible"])
    if action == "manifest":
        return page(action, ref=ref, stamp=row["stamp"], checksum=row["checksum"])
    data = attachment(ref, row["stamp"])
    if hashlib.sha256(data).hexdigest() != row["checksum"]:
        return page("damaged", 409)
    return Response(data, mimetype="application/octet-stream")


HANDLERS = {"training_http": notes, "catalog_http": catalog, "release_http": archive}


def read_publication(path, runtime, record, action, ref):
    # One snapshot. A guest query can project at most the field belonging to
    # the current operation, and only for an explicitly visible match record.
    part = ACTIONS[runtime][action]
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        row = db.execute("""
            WITH publication AS (
                SELECT *, ref = ? AS matches,
                       policy = ? AND NOT EXISTS (SELECT 1 FROM defense WHERE id=1) AS visible
                FROM arena_records WHERE id=? AND runtime=? AND expires_at>?
            )
            SELECT ref, matches, visible,
                   CASE WHEN visible AND matches AND ? IN ('manifest', 'download') THEN checksum END AS checksum,
                   CASE WHEN visible AND matches THEN
                       CASE ? WHEN 1 THEN first_half WHEN 2 THEN second_half END
                   END AS stamp
            FROM publication
        """, (ref, POLICIES[runtime][0], record, runtime, time.time(), action, part)).fetchone()
    if not row or (part and not row["matches"]):
        return page("missing", 404)
    if part and not row["visible"]:
        return page("protected", 403)
    return HANDLERS[runtime](row, action)


def arena(path, token, instance, runtime):
    routes = Blueprint("arena", __name__)

    @routes.context_processor
    def context():
        return {"runtime": runtime}

    @routes.post("/arena/<action>")
    def read(action):
        message = request.get_json(silent=True)
        if request.args or not authentic_request(token, instance, runtime, action, message):
            return "", 403
        response = read_publication(path, runtime, message["record"], action, message["ref"])
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Game-Proof"] = sign_reply(
            token, instance, runtime, action, message, response.status_code, response.get_data())
        return response

    return routes
