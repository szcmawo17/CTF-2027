import sqlite3
from contextlib import contextmanager
from itertools import islice
from string import ascii_lowercase, ascii_uppercase

from flask import Blueprint, jsonify, render_template, request

from training_service.storage import public_reader


SPECIFICATIONS = {
    "Atlas": ("Карты", "Печатный атлас с указателем маршрутов.", "A5", 240),
    "Engineer's notebook": ("Канцелярия", "Полевой блокнот в клетку на 96 страниц.", "A6", 110),
    "Pocket compass": ("Навигация", "Магнитный компас в складном корпусе.", "55 × 50 мм", 48),
}
ASCII_LOWER = str.maketrans(ascii_uppercase, ascii_lowercase)
PUBLIC_COLUMNS = {
    "products": {"name"},
    "product_specs": {"name", "category", "description", "format", "grams"},
}


def initialize_catalog(db):
    # Older instances already have a name-only products table.
    db.execute("CREATE TABLE IF NOT EXISTS products (name TEXT PRIMARY KEY)")
    db.executemany("INSERT OR IGNORE INTO products(name) VALUES (?)", [(name,) for name in SPECIFICATIONS])
    db.execute("""
        CREATE TABLE IF NOT EXISTS product_specs (
            name TEXT PRIMARY KEY, category TEXT NOT NULL, description TEXT NOT NULL,
            format TEXT NOT NULL, grams INTEGER NOT NULL CHECK(typeof(grams) = 'integer' AND grams > 0)
        )
    """)
    db.executemany("INSERT OR IGNORE INTO product_specs(name, category, description, format, grams) VALUES (?, ?, ?, ?, ?)",
                   [(name, *spec) for name, spec in SPECIFICATIONS.items()])


def _authorize_catalog(action, first, second, database, source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and database == "main" and second in PUBLIC_COLUMNS.get(first, ()):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and second in ("instr", "lower"):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and first == "query_only" and second is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def catalog_reader(path):
    with public_reader(path) as (db, protected):
        if protected:
            db.set_authorizer(_authorize_catalog)
        yield db, protected


def search_catalog(path, query):
    with catalog_reader(path) as (db, protected):
        if protected:
            rows = db.execute("SELECT name FROM products WHERE instr(lower(name), lower(?)) > 0 "
                              "ORDER BY name LIMIT 30", (query,))
            return [name for name, in rows], protected
        # Preserve SQLite's ASCII case folding and treat punctuation literally.
        rows = db.execute("SELECT name FROM products ORDER BY name")
        term = query.translate(ASCII_LOWER)
        matches = (name for name, in rows if term in name.translate(ASCII_LOWER))
        return list(islice(matches, 30)), protected


def _number(value, maximum):
    if not value.isascii() or not value.isdecimal() or len(value) > len(str(maximum)):
        raise ValueError
    number = int(value)
    if not 1 <= number <= maximum:
        raise ValueError
    return number


def storefront(database):
    pages = Blueprint("storefront", __name__)

    def search_request():
        query = request.args.get("q", "")
        if len(request.args.getlist("q")) > 1 or len(query) > 80 or (query and not query.isprintable()):
            raise ValueError
        return query

    def products(names):
        rows = []
        with catalog_reader(database) as (db, _):
            for name in names:
                row = db.execute("""
                    SELECT s.category, s.description, s.format, s.grams FROM products p
                    LEFT JOIN product_specs s ON s.name = p.name WHERE p.name = ?
                """, (name,)).fetchone()
                if row is None:
                    return []
                rows.append((name, row if row[0] is not None else None))
        return rows

    @pages.get("/catalog")
    def catalog_api():
        try:
            query = search_request()
        except ValueError:
            return jsonify(error="invalid"), 400
        names, _ = search_catalog(database, query)
        return jsonify(products=names)

    @pages.get("/")
    def index():
        try:
            query = search_request()
        except ValueError:
            return render_template("catalog.html", title="Каталог", error="Введите один запрос до 80 печатных символов.", query=""), 400
        names, protected = search_catalog(database, query)
        return render_template("catalog.html", title="Каталог", query=query, names=names, protected=protected)

    @pages.get("/product")
    def product():
        names = request.args.getlist("name")
        if len(names) != 1 or not 1 <= len(names[0]) <= 80:
            return render_template("catalog.html", title="Товар", error="Укажите одно название товара."), 400
        rows = products(names)
        if not rows:
            return render_template("catalog.html", title="Товар", error="Товар не найден."), 404
        return render_template("catalog.html", title=names[0], rows=rows)

    @pages.get("/compare")
    def compare():
        names = request.args.getlist("name")
        title = "Сравнение товаров"
        if (not 2 <= len(names) <= 3 or len(set(names)) != len(names)
                or any(not 1 <= len(name) <= 80 for name in names)):
            return render_template("catalog.html", title=title, error="Выберите от двух до трёх разных товаров."), 400
        rows = products(names)
        if not rows:
            return render_template("catalog.html", title=title, error="Один из товаров не найден."), 404
        quantities = request.args.getlist("qty") or ["1"] * len(rows)
        limit = request.args.get("limit", "")
        try:
            if len(quantities) != len(rows) or len(request.args.getlist("limit")) > 1:
                raise ValueError
            counts = [_number(value, 99) for value in quantities]
            capacity = _number(limit, 50000) if limit else None
        except ValueError:
            return render_template("catalog.html", title=title, rows=rows, counts=[1] * len(rows),
                                   error="Укажите количество от 1 до 99 для каждого товара и предел веса до 50000 г."), 400
        grams = sum(spec[3] * count for (_, spec), count in zip(rows, counts)) if all(spec for _, spec in rows) else None
        return render_template("catalog.html", title=title, rows=rows, grams=grams, counts=counts,
                               capacity=capacity, balance=capacity - grams if capacity and grams is not None else None)

    return pages
