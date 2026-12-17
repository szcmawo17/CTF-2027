"""Separate own applications from the signed, read-only match publications."""
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import F
from django.http import Http404, HttpResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods

from training_service import arena_protocol

from .checker_http import bounded_call
from .checker_secrets import unseal
from .game_services import player_for
from .game_targets import classic_targets
from .gateway_http import PublicReply, allowed, gateway_child
from .models import Competition, Service


class ServicePage(HTMLParser):
    """Rebuild the small set of markup used by the training templates, never relay arbitrary HTML."""
    tags = set("main header nav section article h1 h2 h3 p a ul li dl dt dd strong code output "
               "form input textarea label button div table thead tbody tr th td".split())
    attributes = set("class role aria-label scope type name value id for required maxlength minlength "
                     "min max autocomplete rows placeholder".split())

    def __init__(self, runtime, base, csrf):
        super().__init__()
        self.runtime, self.base, self.csrf = runtime, base, csrf
        self.parts = []
        self.in_main = False

    def local_link(self, value, method):
        if not value:
            raise ValueError
        link = urlsplit(value)
        if link.scheme or link.netloc or not allowed(self.runtime, method, link.path):
            raise ValueError
        return self.base + link.path[1:] + ("?" + link.query if link.query else "")

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.in_main = True
        if not self.in_main or tag not in self.tags:
            return
        attrs = dict(attrs)
        clean = {key: value or "" for key, value in attrs.items() if key in self.attributes}
        if tag == "a":
            clean["href"] = self.local_link(attrs.get("href", ""), "GET")
        if tag == "form":
            method = (attrs.get("method") or "get").upper()
            clean["method"] = method
            clean["action"] = self.local_link(attrs.get("action", ""), method)
        if tag == "button" and "formaction" in attrs:
            clean["formaction"] = self.local_link(attrs["formaction"], "POST")
        fields = "".join(f' {key}="{escape(value)}"' for key, value in clean.items())
        self.parts.append(f"<{tag}{fields}>")
        if tag == "form" and clean["method"] == "POST":
            self.parts.append(f'<input type="hidden" name="csrfmiddlewaretoken" value="{self.csrf}">')

    def handle_endtag(self, tag):
        if self.in_main and tag in self.tags:
            self.parts.append(f"</{tag}>")
        if tag == "main":
            self.in_main = False

    def handle_data(self, data):
        if self.in_main:
            self.parts.append(escape(data))


class ArenaPage(ServicePage):
    """Only links in the configured game's vocabulary, never team app or checker paths."""
    def local_link(self, value, method):
        match = re.fullmatch(r"/([a-z]+)/(?:\?ref=([a-z0-9-]{1,24}))?", value or "")
        if method != "GET" or not match:
            raise ValueError
        action, ref = match.groups()
        # The catalog form supplies the reference when submitted.
        if not (self.runtime == "catalog_http" and action == "lookup" and ref is None):
            if not arena_protocol.allowed(self.runtime, action, ref or ""):
                raise ValueError
        return self.base + value[1:]


def render_reply(request, competition, service, path, reply, *, target=None):
    if reply.content_type == "text/html":
        if target is None:
            base = reverse("team_app", args=[competition.pk, service.pk])
            parser = ServicePage(service.service.runtime, base, get_token(request))
        else:
            base = reverse("opponent_app", args=[competition.pk, target])
            parser = ArenaPage(service.service.runtime, base, "")
        parser.feed(reply.body.decode("utf-8"))
        parser.close()
        if not parser.parts:
            raise ValueError
        game = reverse("game_detail", args=[competition.pk])
        css = static("team-app/team-service.css")
        page = (f'<!doctype html><html lang="ru"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>{escape(service.service.name)}</title><link rel="stylesheet" href="{css}">'
                f'<nav><a href="{game}">← Вернуться в игру</a></nav>' + "".join(parser.parts) + "</html>")
        response = HttpResponse(page, status=reply.status)
    elif target is not None:
        if path != "download" or reply.status != 200 or reply.content_type != "application/octet-stream":
            raise ValueError
        response = HttpResponse(reply.body, content_type="application/octet-stream")
        response["Content-Disposition"] = 'attachment; filename="round-release.txt"'
    elif reply.content_type == "application/json" and (path.startswith("/notes") or path == "/catalog"):
        response = HttpResponse(reply.body, status=reply.status, content_type="application/json")
    elif reply.status == 200 and ((path == "/SHA256SUMS" and reply.content_type == "text/plain")
                                  or (path.startswith("/downloads/") and reply.content_type == "application/octet-stream")):
        response = HttpResponse(reply.body, content_type="application/octet-stream")
        response["Content-Disposition"] = f'attachment; filename="{path.split("/")[-1]}"'
    else:
        raise ValueError
    response["Content-Security-Policy"] = "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    # no-referrer makes browsers send Origin: null on form POSTs. Django
    # needs the original site for CSRF checks on the team's own forms.
    team_page = target is None and reply.content_type == "text/html"
    response["Referrer-Policy"] = "same-origin" if team_page else "no-referrer"
    return response


@sensitive_post_parameters()
@sensitive_variables()
@login_required
@require_http_methods(["GET", "POST"])
@never_cache
def team_app(request, competition_id, service_id, operation=""):
    if max(competition_id, service_id) >= 2**63:
        raise Http404
    competition = get_object_or_404(Competition, pk=competition_id, status="running", launch_state="idle",
                                    roster_frozen_at__isnull=False)
    player = player_for(competition, request.user)
    service = get_object_or_404(player.participation.services.select_related("service", "checker_endpoint"),
        pk=service_id, service__in=competition.services.all(), service__runtime__in=Service.HTTP_RUNTIMES,
        status="running", host_port__range=(1024, 65535), checker_endpoint__port=F("host_port"),
        checker_endpoint__container_id=F("container_id"))
    path = "/" + operation
    runtime = service.service.runtime
    if not service.container_id or not allowed(runtime, request.method, path):
        raise Http404
    if request.method == "POST":
        keys = {"key", "body"} if runtime == "training_http" else {"digest"}
        params = request.POST.copy()
        params.pop("csrfmiddlewaretoken", None)
        if request.GET or request.FILES:
            raise Http404
    else:
        keys = {"q", "name", "qty", "limit"} if runtime == "catalog_http" else set()
        params = request.GET
    values = [(key, value) for key, entries in params.lists() for value in entries]
    if set(params) - keys or len(values) > 10 or any(len(value) > 500 for _, value in values):
        return HttpResponse("Некорректные поля запроса.", status=400)
    endpoint = service.checker_endpoint
    try:
        token = unseal(endpoint.token_ciphertext, f"endpoint:{endpoint.instance_id}")
        reply = bounded_call(gateway_child, dict(port=endpoint.port, instance=endpoint.instance_id, token=token,
            runtime=runtime, method=request.method, path=path, values=values), 6)
        if isinstance(reply, PublicReply):
            return render_reply(request, competition, service, path, reply)
    except (ValidationError, ValueError, OSError, RuntimeError):
        pass
    return HttpResponse("Экземпляр не ответил или вернул некорректные данные.", status=502)


@sensitive_variables()
@login_required
@require_GET
@never_cache
def opponent_app(request, competition_id, target, action="index"):
    if max(competition_id, target) >= 2**63 or set(request.GET) - {"ref"}:
        raise Http404
    refs = request.GET.getlist("ref")
    if refs and (len(refs) != 1 or not refs[0]):
        raise Http404
    ref = refs[0] if refs else ""
    competition = get_object_or_404(Competition, pk=competition_id, play_mode="classic", automatic=True)
    player = player_for(competition, request.user)
    job = get_object_or_404(classic_targets(competition, player).select_related(
        "endpoint", "flag__team_service__service"), flag_id=target)
    service = job.flag.team_service
    runtime = service.service.runtime
    if not arena_protocol.allowed(runtime, action, ref):
        raise Http404
    try:
        token = unseal(job.endpoint.token_ciphertext, f"endpoint:{job.instance_id}")
        reply = bounded_call(gateway_child, dict(port=job.port, instance=job.instance_id, token=token,
            runtime=runtime, record=job.flag_id, action=action, ref=ref), 6)
        if isinstance(reply, PublicReply):
            # HTTP runs outside the transaction. Recheck the deadline, roster and
            # exact installation before releasing any response to this session.
            competition.refresh_from_db()
            current = player_for(competition, request.user)
            if (current.pk != player.pk or current.participation_id != player.participation_id
                    or not classic_targets(competition, current).filter(
                        pk=job.pk, flag_id=target, instance_id=job.instance_id, port=job.port,
                        container_id=job.container_id, flag__team_service_id=service.pk,
                        flag__team_service__service__runtime=runtime).exists()):
                raise Http404
            return render_reply(request, competition, service, action, reply, target=target)
    except (ValidationError, ValueError, OSError, RuntimeError):
        pass
    return HttpResponse("Игровая публикация временно недоступна.", status=502)
