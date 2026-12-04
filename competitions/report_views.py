import csv
import unicodedata

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from .game_services import scoreboard
from .models import Competition
from .organizer import competition_report, results_status
from .services import require_organizer


@login_required
@require_GET
@transaction.atomic
def organizer_report(request, competition_id):
    require_organizer(request.user)
    competition = get_object_or_404(Competition, pk=competition_id)
    return render(request, "competitions/report.html", competition_report(competition))


def spreadsheet_team_name(name):
    """Keep normal names intact; force formula-like cells to spreadsheet text."""
    for character in unicodedata.normalize("NFKC", name):
        if character == " ":
            continue
        if character in "=+-@" or not character.isprintable():
            return "'" + name
        break
    return name


@login_required
@require_GET
@transaction.atomic
def organizer_scores_csv(request, competition_id):
    require_organizer(request.user)
    competition = get_object_or_404(Competition, pk=competition_id)
    status = results_status(competition)
    response = HttpResponse(content_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="competition-{competition.pk}-results.csv"',
    })
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(("Команда", "Attack", "Defense", "Availability", "Total", "Статус результатов"))
    for row in scoreboard(competition):
        writer.writerow((spreadsheet_team_name(row["team"].name), row["attack"], row["defense"],
                         row["availability"], row["total"], status))
    return response
