import codecs
import csv
import io

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .game_services import finish_round, submit_flag
from .models import Competition, CompetitionParticipation, Team, TeamService
from .services import finish_competition
from .test_game_engine import GameFixtures
from .test_real_checker import HTTPFixtures


def csv_rows(response):
    with io.StringIO(response.content.decode("utf-8-sig"), newline="") as stream:
        return list(csv.reader(stream))


class CompetitionReportTests(GameFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.report_url = reverse("organizer_report", args=[self.competition.pk])
        self.csv_url = reverse("organizer_scores_csv", args=[self.competition.pk])

    def test_both_formats_require_an_organizer_and_only_allow_get(self):
        self.charlie.is_staff = True
        self.charlie.save()
        self.bob.user_permissions.add(Permission.objects.get(codename="change_competition"))
        for url in (self.report_url, self.csv_url):
            self.client.logout()
            self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")
            for user in (self.alice, self.bob, self.charlie):
                self.client.force_login(user)
                self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.organizer)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.post(url).status_code, 405)

    def test_empty_report_and_header_only_export_exclude_other_competitions(self):
        finish_round(self.open(), self.organizer)
        other = Competition.objects.create(name="Новое соревнование")
        self.client.force_login(self.organizer)
        report = self.client.get(reverse("organizer_report", args=[other.pk]))
        self.assertContains(report, other.name)
        self.assertContains(report, "Предварительные результаты")
        self.assertContains(report, "ещё нет записей о проверках")
        self.assertEqual(report.context["rows"], [])
        self.assertEqual(report.context["finished_rounds"], 0)
        self.assertEqual(report.context["check_summary"], [])
        rows = csv_rows(self.client.get(reverse("organizer_scores_csv", args=[other.pk])))
        self.assertEqual(rows, [["Команда", "Attack", "Defense", "Availability", "Total", "Статус результатов"]])

    def test_report_and_export_use_game_totals_and_final_status_only_after_finish(self):
        game_round = self.open()
        submit_flag(self.competition, self.alice, self.value_for(self.blue_p))
        self.client.force_login(self.organizer)
        overview = self.client.get(reverse("organizer_overview", args=[self.competition.pk]))
        self.assertContains(overview, f'href="{self.report_url}"')
        report = self.client.get(self.report_url)
        self.assertContains(report, f'href="{self.csv_url}"')
        self.assertEqual(report.context["rows"][0]["total"], 10)
        self.assertEqual(report.context["check_summary"][1], ("Сохранность", [0, 0, 0, 0, 2]))
        finish_round(game_round, self.organizer)
        self.assertContains(self.client.get(self.report_url), "Предварительные результаты")
        self.assertEqual(csv_rows(self.client.get(self.csv_url))[1:],
                         [["Red", "10", "10", "1", "21", "Предварительные"],
                          ["Blue", "0", "0", "1", "1", "Предварительные"]])
        finish_competition(self.competition, self.organizer)
        report = self.client.get(self.report_url)
        self.assertContains(report, "Итоговые результаты")
        self.assertEqual(report.context["finished_rounds"], 1)
        self.assertTrue(report.context["generated_at"])
        self.assertEqual([row["total"] for row in report.context["rows"]], [21, 1])
        self.assertEqual(report.context["check_summary"], [(label, [2, 0, 0, 0, 0])
                         for label in ("Установка", "Сохранность", "Доступность")])
        download = self.client.get(self.csv_url)
        self.assertEqual(download["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(download["Content-Disposition"], f'attachment; filename="competition-{self.competition.pk}-results.csv"')
        self.assertTrue(download.content.startswith(codecs.BOM_UTF8))
        self.assertEqual(csv_rows(download)[1:], [["Red", "10", "10", "1", "21", "Итоговые"],
                                                   ["Blue", "0", "0", "1", "1", "Итоговые"]])

    def test_csv_quotes_text_and_forces_formula_like_names_to_text(self):
        self.client.force_login(self.organizer)
        for name in ('Команда "Ёж", первая\nстрока', '=1+2', '  +A1', '-1', '@name',
                     '\tname', '\r\nname', '\ufeff=1', '＝1'):
            with self.subTest(name=name):
                self.red.name = name
                self.red.save(update_fields=["name"])
                rows = csv_rows(self.client.get(self.csv_url))
                expected = name if name.startswith("Команда") else "'" + name
                self.assertEqual(rows[1], [expected, "0", "0", "0", "0", "Предварительные"])
                self.assertEqual(len(rows), 3)

    def test_read_query_counts_do_not_grow_with_additional_teams_and_instances(self):
        self.client.force_login(self.organizer)
        competition = Competition.objects.create(name="Проверка выборок")
        competition.services.add(self.service)

        def add_instance(name):
            team = Team.objects.create(name=name)
            participation = CompetitionParticipation.objects.create(competition=competition, team=team)
            TeamService.objects.create(participation=participation, service=self.service)

        def page_queries():
            counts = []
            for route in ("organizer_overview", "organizer_report", "organizer_scores_csv"):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(reverse(route, args=[competition.pk]))
                self.assertEqual(response.status_code, 200)
                counts.append(len(queries))
            return counts

        add_instance("Первая")
        baseline = page_queries()
        for number in range(10):
            add_instance(f"Команда {number}")
        self.assertEqual(page_queries(), baseline)


class ReportPrivacyTests(HTTPFixtures, TestCase):
    def test_gets_do_not_write_or_disclose_checker_material(self):
        game_round = self.open_http()
        flag = game_round.flags.first()
        endpoint = flag.team_service.checker_endpoint
        private_values = [flag.digest, flag.material.ciphertext, endpoint.token_ciphertext,
                          str(endpoint.instance_id), endpoint.container_id]
        self.client.force_login(self.organizer)
        for route in ("organizer_overview", "organizer_report", "organizer_scores_csv"):
            with self.subTest(route=route), CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse(route, args=[self.competition.pk]))
            self.assertEqual(response.status_code, 200)
            for value in private_values:
                self.assertFalse(value.encode() in response.content, "A private checker field appeared in the response")
            writes = [query for query in queries if query["sql"].lstrip().upper().startswith(
                ("INSERT ", "UPDATE ", "DELETE ", "REPLACE "),
            )]
            self.assertFalse(writes, "Reading the report must not change any table")
