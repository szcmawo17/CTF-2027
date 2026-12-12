from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Case, Count, Q, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .competition_forms import CompetitionSetupForm
from .models import Competition
from .services import (
    finish_competition, open_registration, require_organizer, save_competition_setup,
    setup_editable, start_competition,
)


@login_required
@require_GET
def manage_competitions(request):
    require_organizer(request.user)
    competitions = Competition.objects.annotate(
        team_count=Count("participations", filter=Q(participations__is_active=True)),
    ).order_by(Case(When(status="running", then=0), When(status="registration", then=1),
                    When(status="draft", then=2), default=3), "-pk")
    status = request.GET.get("status", "")
    if status in dict(Competition.STATUS_CHOICES):
        competitions = competitions.filter(status=status)
    else:
        status = ""
    return render(request, "competitions/manage.html", {
        "page": Paginator(competitions, 20).get_page(request.GET.get("page")),
        "statuses": Competition.STATUS_CHOICES, "selected_status": status,
    })


@login_required
@require_http_methods(["GET", "POST"])
def competition_setup(request, competition_id=None):
    require_organizer(request.user)
    competition = None
    if competition_id is None:
        if not request.user.has_perm("competitions.add_competition"):
            raise PermissionDenied
    else:
        competition = get_object_or_404(Competition, pk=competition_id)
        if not setup_editable(competition):
            messages.error(request, "Настройки этого соревнования закрыты.")
            return redirect("organizer_overview", competition_id=competition_id)

    form = CompetitionSetupForm(request.POST if request.method == "POST" else None, instance=competition)
    if request.method == "POST" and form.is_valid():
        try:
            saved = save_competition_setup(request.user, competition_id=competition_id, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, "Настройки сохранены." if competition else "Черновик соревнования создан.")
            return redirect("organizer_overview", competition_id=saved.pk)
    return render(request, "competitions/setup.html", {"form": form, "competition": competition})


@login_required
@require_POST
def competition_transition(request, competition_id, operation):
    require_organizer(request.user)
    competition = get_object_or_404(Competition, pk=competition_id)
    try:
        if operation == "register":
            open_registration(competition, request.user)
            message = "Регистрация открыта. Капитаны могут заявить свои команды."
        elif operation == "start":
            started = start_competition(competition, request.user, for_rounds=True)
            message = "Расписание запущено." if started.automatic else "Соревнование запущено. Можно открыть первый раунд."
        elif operation in ("pause", "resume", "end"):
            from .scheduler import control_series
            control_series(competition, request.user, operation)
            message = "Расписание обновлено."
        elif operation == "stop-instances":
            from .managed_instances import request_stop
            request_stop(competition, request.user)
            message = "Остановка передана планировщику."
        elif operation == "finish":
            finish_competition(competition, request.user)
            message = "Соревнование завершено. Итоговый рейтинг опубликован."
        else:
            raise Http404
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, message)
    return redirect("organizer_overview", competition_id=competition_id)
