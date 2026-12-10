"""Short-lived private notes. Possession of a random key authorizes one record."""
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing

from flask import Blueprint, jsonify, render_template, request


def memos(path):
    pages = Blueprint("memos", __name__)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS private_memos "
                   "(digest TEXT PRIMARY KEY, body TEXT NOT NULL, expires INTEGER NOT NULL)")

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
        if not request.is_json and request.headers.get("Origin") != request.host_url.rstrip("/"):
            return reply(403, error="Отправьте форму со страницы блокнота.")
        data = request.get_json(silent=True) if request.is_json else request.form
        if not hasattr(data, "get"):
            return reply(400, error="Неверный формат.")
        now = int(time.time())
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("DELETE FROM private_memos WHERE expires <= ?", (now,))
            if action == "save":
                body = data.get("body")
                if not isinstance(body, str) or not 1 <= len(body.strip()) <= 500 or len(body) > 500:
                    return reply(400, error="Введите до 500 символов.")
                if db.execute("SELECT COUNT(*) FROM private_memos").fetchone()[0] >= 128:
                    return reply(429, error="Блокнот заполнен.")
                key = secrets.token_hex(32)
                digest = hashlib.sha256(key.encode()).hexdigest()
                db.execute("INSERT INTO private_memos VALUES (?, ?, ?)", (digest, body, now + 1800))
                return reply(key=key)
            key = data.get("key")
            if action not in ("read", "delete") or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
                return reply(404, error="Запись не найдена.")
            digest = hashlib.sha256(key.encode()).hexdigest()
            row = db.execute("SELECT body FROM private_memos WHERE digest=?", (digest,)).fetchone()
            if row is None:
                return reply(404, error="Запись не найдена.")
            if action == "delete":
                db.execute("DELETE FROM private_memos WHERE digest=?", (digest,))
                return reply(deleted=True)
            return reply(body=row[0])

    return pages
