from django.http import HttpResponseForbidden


class LoopbackOnly:
    """The local profile has no trusted forwarding proxies."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.META.get("REMOTE_ADDR") not in ("127.0.0.1", "::1"):
            return HttpResponseForbidden("Требуется локальное подключение.")
        return self.get_response(request)


class ParticipantEntry:
    """Only for the separate HTTPS WSGI profile, behind LoopbackOnly."""
    routes = frozenset({
        "login", "logout", "signup", "profile", "password_change",
        "team_create", "team_detail", "team_invite", "team_leave", "team_remove_member",
        "team_transfer_captain", "team_invitation_accept", "team_invitation_decline", "team_invitation_cancel",
        "competition_list", "competition_detail", "competition_register_team", "competition_withdraw_team",
        "game_detail", "game_scoreboard", "game_apply_defense", "game_submit_flag", "investigation",
        "team_app", "team_operation",
    })

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.conf import settings
        if (not request.is_secure() or request.get_host().lower() != settings.PRIVATE_HOST
                or any(k == "HTTP_FORWARDED" or k.startswith("HTTP_X_FORWARDED_") for k in request.META)):
            return HttpResponseForbidden("Требуется защищённый вход для участников.")
        return self.get_response(request)

    def process_view(self, request, view, args, kwargs):
        match = request.resolver_match
        if (match.namespace or (request.path_info != "/" and match.url_name not in self.routes)
                or (request.user.is_staff and match.url_name != "logout")):
            return HttpResponseForbidden("Доступно только через локальный вход оператора.")
