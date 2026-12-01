"""Loopback-only Django UI for the disposable instructor fixture."""
import secrets
import threading
import webbrowser
from contextlib import contextmanager
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

from django.conf import settings
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.core.wsgi import get_wsgi_application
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


def show_results(competition, *, open_browser):
    with web_server() as origin:
        game = reverse("game_detail", args=[competition.pk])
        url = origin + reverse("login") + "?" + urlencode({"next": game})
        print("Капитаны для показа (имя пользователя и временный пароль):")
        for player in competition.players.filter(role="captain").select_related("user").order_by("user__username"):
            password = secrets.token_urlsafe(12)
            player.user.set_password(password)
            player.user.save(update_fields=["password"])
            print(f"{player.user.username}  {password}", flush=True)
        print(f"Вход в игру: {url}", flush=True)
        if open_browser:
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                print("Откройте ссылку из терминала в браузере.")
        try:
            input("Оставьте терминал открытым. Чтобы завершить показ, нажмите Enter.\n")
        except (KeyboardInterrupt, EOFError):
            pass
