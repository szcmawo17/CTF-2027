"""Loopback-only Django UI for the disposable instructor fixture."""
import os
import secrets
import sys
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

from django.conf import settings
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.core.wsgi import get_wsgi_application
from django.db import connections
from django.urls import reverse
from werkzeug.serving import WSGIRequestHandler, make_server


class DemoRequestHandler(WSGIRequestHandler):
    timeout = 5


@contextmanager
def web_server():
    app = StaticFilesHandler(get_wsgi_application())
    with make_server("127.0.0.1", 0, app, threaded=True, request_handler=DemoRequestHandler) as server:
        # Drain requests before the temporary database is removed.
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def submit_instructor_sample(competition, captain, password, sample):
    """Exercise the regular login and submission forms using a private cookie jar."""
    cookies = CookieJar()
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(cookies))
    def post(url, fields):
        csrf = next(cookie.value for cookie in cookies if cookie.name == settings.CSRF_COOKIE_NAME)
        data = urlencode({**fields, "csrfmiddlewaretoken": csrf}).encode()
        with client.open(url, data=data, timeout=5) as response:
            return response.read().decode()

    with web_server() as origin:
        login = origin + reverse("login")
        with client.open(login, timeout=5):
            pass
        post(login, {"username": captain.username, "password": password})
        submit = origin + reverse("game_submit_flag", args=[competition.pk])
        if "Флаг принят: +10" not in post(submit, {"flag": sample}):
            raise RuntimeError("The scoring sample was not accepted")
        if "Флаг не принят." not in post(submit, {"flag": sample}):
            raise RuntimeError("The duplicate submission was not rejected")


def print_account(user):
    password = secrets.token_urlsafe(12)
    user.set_password(password)
    user.save(update_fields=["password"])
    print(f"{user.username}  {password}", flush=True)


def wait_for_operator(*, live):
    prompt = "Оставьте терминал открытым. Чтобы завершить показ, нажмите Enter."
    try:
        if live and os.name == "nt":
            # A spawned Windows checker can stall on an inherited stdin pipe
            # while the presenter is reading it. Keep the operator's handle
            # private and let children inherit NUL until the read finishes.
            fd = sys.stdin.fileno()
            with os.fdopen(os.dup(fd), "rb") as operator, open(os.devnull, "rb") as null:
                try:
                    os.dup2(null.fileno(), fd)
                    print(prompt, flush=True)
                    operator.readline()
                finally:
                    os.dup2(operator.fileno(), fd)
        else:
            input(prompt + "\n")
    except (KeyboardInterrupt, EOFError):
        pass


def present(competition, *, open_browser, organizer=None, rounds=None, duration=None):
    with web_server() as origin:
        game = reverse("game_detail", args=[competition.pk])
        login = origin + reverse("login")
        destination = game
        if organizer:
            destination = reverse("organizer_overview", args=[competition.pk])
            print("Организатор (имя пользователя и временный пароль):")
            print_account(organizer)
        print("Капитаны для показа (имя пользователя и временный пароль):")
        for player in competition.players.filter(role="captain").select_related("user").order_by("user__username"):
            print_account(player.user)
        if organizer:
            print("1. Войдите как instructor и откройте обзор раунда и журнал проверок.")
            print("2. В приватном окне войдите капитаном и примените защиту своего сервиса.")
            print(f"Вход для капитана: {login}?{urlencode({'next': game})}")
            if rounds is None:
                print("3. Организатор завершает раунд. Обновите обзор после проверок и откройте таблицу очков.")
            else:
                print(f"3. По расписанию пройдут раунды с 1 по {rounds}, по {duration} с. "
                      "После итоговых проверок обновите обзор и откройте таблицу очков.")
        url = login + "?" + urlencode({"next": destination})
        print(f"Вход в игру: {url}", flush=True)
        if open_browser:
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                print("Откройте ссылку из терминала в браузере.")
        wait_for_operator(live=organizer is not None)


def show_results(competition, *, open_browser):
    present(competition, open_browser=open_browser)


def serve_demo_queue(stop, competition, organizer, rounds, duration):
    from .checker_worker import run_one
    from .demo_round import advance_schedule
    scheduled_number = 1 if rounds is not None else None
    try:
        while not stop.is_set():
            if not run_one():
                if scheduled_number is not None and not stop.is_set():
                    scheduled_number = advance_schedule(competition, organizer, scheduled_number, rounds, duration)
                stop.wait(1)
    except Exception:
        print("Worker остановился. Проверьте очередь в обзоре и завершите показ клавишей Enter.", flush=True)
        raise RuntimeError("Demo checker worker stopped") from None
    finally:
        connections.close_all()


def show_live(competition, organizer, *, open_browser, rounds=None, duration=900):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="demo-checker") as pool:
        worker = pool.submit(serve_demo_queue, stop, competition, organizer, rounds, duration)
        try:
            present(competition, open_browser=open_browser, organizer=organizer, rounds=rounds, duration=duration)
        finally:
            stop.set()
            worker.result()
