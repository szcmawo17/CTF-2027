"""Short-lived memos with an owner key and an optional revocable reader key."""
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing

from flask import Blueprint, jsonify, render_template, request


# A character may use 12 bytes in JSON (an escaped surrogate pair).
MEMO_REQUEST_LIMIT = 8192


def key_digest(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def memos(path):
    pages = Blueprint("memos", __name__)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS private_memos "
                   "(digest TEXT PRIMARY KEY, body TEXT NOT NULL, expires INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS memo_readers "
                   "(memo TEXT PRIMARY KEY REFERENCES private_memos(digest) ON DELETE CASCADE, "
                   "reader TEXT UNIQUE NOT NULL)")

    @pages.context_processor
    def sharing_policy():
        with closing(sqlite3.connect(path, timeout=2)) as db:
            return {"owner_only": db.execute("SELECT 1 FROM defense WHERE id=1").fetchone() is not None}

    def reply(status=200, **values):
        if request.is_json:
            return jsonify(values), status
        return render_template("memos.html", **values), status

    @pages.after_request
    def private(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @pages.get("/memos")
    def home():
        return render_template("memos.html")

    @pages.post("/memos/<action>")
    def edit(action):
        request.max_content_length = MEMO_REQUEST_LIMIT
        if not request.is_json and request.headers.get("Origin") != request.host_url.rstrip("/"):
            return reply(403, error="Отправьте форму со страницы блокнота.")
        data = request.get_json(silent=True) if request.is_json else request.form
        if not hasattr(data, "get"):
            return reply(400, error="Неверный формат.")
        now = int(time.time())
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM private_memos WHERE expires <= ?", (now,))
            if action in ("save", "update"):
                body = data.get("body")
                if not isinstance(body, str) or not 1 <= len(body.strip()) <= 500 or len(body) > 500:
                    return reply(400, error="Введите до 500 символов.")
            if action == "save":
                if db.execute("SELECT COUNT(*) FROM private_memos").fetchone()[0] >= 128:
                    return reply(429, error="Блокнот заполнен.")
                key = secrets.token_hex(32)
                db.execute("INSERT INTO private_memos VALUES (?, ?, ?)", (key_digest(key), body, now + 1800))
                return reply(key=key)
            key = data.get("key")
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
                return reply(404, error="Запись не найдена.")
            digest = key_digest(key)
            row = db.execute("SELECT body FROM private_memos WHERE digest=?", (digest,)).fetchone()
            if action == "read" and row is None:
                row = db.execute("SELECT body FROM private_memos JOIN memo_readers ON memo=digest "
                                 "WHERE reader=? AND NOT EXISTS (SELECT 1 FROM defense WHERE id=1)",
                                 (digest,)).fetchone()
            if row is None:
                return reply(404, error="Запись не найдена.")
            if action == "read":
                return reply(body=row[0])
            if action == "update":
                db.execute("UPDATE private_memos SET body=? WHERE digest=?", (body, digest))
                return reply(updated=True)
            if action == "delete":
                db.execute("DELETE FROM private_memos WHERE digest=?", (digest,))
                return reply(deleted=True)
            if action == "share":
                if db.execute("SELECT 1 FROM defense WHERE id=1").fetchone():
                    return reply(403, error="Капитан включил доступ только для владельцев.")
                reader_key = secrets.token_hex(32)
                db.execute("INSERT INTO memo_readers(memo,reader) VALUES (?,?) "
                           "ON CONFLICT(memo) DO UPDATE SET reader=excluded.reader",
                           (digest, key_digest(reader_key)))
                return reply(reader_key=reader_key)
            if action == "revoke":
                db.execute("DELETE FROM memo_readers WHERE memo=?", (digest,))
                return reply(revoked=True)
            return reply(404, error="Операция не найдена.")

    return pages
