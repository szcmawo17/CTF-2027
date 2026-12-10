from contextlib import closing
import sqlite3

from flask import Blueprint, abort, render_template, request


# Public specifications for the products shipped with each Catalog instance.
SPECIFICATIONS = {
    "Atlas": ("Карты", "Печатный атлас с указателем маршрутов.", "A5", 240),
    "Engineer's notebook": ("Канцелярия", "Полевой блокнот в клетку на 96 страниц.", "A6", 110),
    "Pocket compass": ("Навигация", "Магнитный компас в складном корпусе.", "55 × 50 мм", 48),
}


def storefront(database, search):
    pages = Blueprint("storefront", __name__)

    def product_rows(names):
        # A saved link can point to an item removed from this particular instance.
        with closing(sqlite3.connect(database, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            for name in names:
                if not db.execute("SELECT 1 FROM products WHERE name = ?", (name,)).fetchone():
                    abort(404)
        return [(name, SPECIFICATIONS.get(name)) for name in names]

    @pages.get("/")
    def index():
        query = request.args.get("q", "")
        if len(query) > 80:
            return render_template("catalog.html", title="Каталог", error="Введите до 80 символов.", query=query), 400
        return render_template("catalog.html", title="Каталог", query=query, names=search(query))

    @pages.get("/product")
    def product():
        name = request.args.get("name", "")
        return render_template("catalog.html", title=name, rows=product_rows([name]))

    @pages.get("/compare")
    def compare():
        names = list(dict.fromkeys(request.args.getlist("name")))
        if not 2 <= len(names) <= 3:
            return render_template("catalog.html", title="Сравнение товаров",
                                   error="Выберите от двух до трёх разных товаров."), 400
        rows = product_rows(names)
        grams = sum(spec[3] for _, spec in rows) if all(spec for _, spec in rows) else None
        return render_template("catalog.html", title="Сравнение товаров", rows=rows, grams=grams)

    return pages
