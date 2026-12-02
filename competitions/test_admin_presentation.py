import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.staticfiles import finders
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .game_services import finish_round, open_round
from .models import Competition, CompetitionRecoveryAction, Service, Team, TeamMembership
from .test_game_engine import GameFixtures
from .test_real_checker import HTTPFixtures


def admin_list(model):
    return reverse(f"admin:competitions_{model}_changelist")


class AdministrationTests(GameFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.root_user = get_user_model().objects.create_superuser(username="admin-qa", password=None)
        self.form_url = reverse("admin:competitions_competition_change", args=[self.competition.pk])

    def test_grouped_navigation_uses_the_users_actual_model_permissions(self):
        self.client.force_login(self.root_user)
        page = self.client.get(reverse("admin:index"))
        self.assertContains(page, "CTF Platform Administration")
        for heading in ("Соревнования и команды", "Сервисы и раунды", "Игровая история"):
            self.assertContains(page, heading)
        self.assertContains(page, "Очередь заданий")
        self.assertContains(page, admin_list("teamservice"))
        self.assertContains(page, reverse("admin:auth_user_changelist"))
        self.client.force_login(self.organizer)
        index = self.client.get(reverse("admin:index"))
        self.assertContains(index, admin_list("checkerrun"))
        self.assertNotContains(index, admin_list("teamservice"))
        self.assertNotContains(index, reverse("admin:auth_user_changelist"))
        self.assertEqual(self.client.get(admin_list("teamservice")).status_code, 403)
        self.client.force_login(self.alice)
        for url in (reverse("admin:index"), self.form_url, admin_list("checkerjob")):
            response = self.client.get(url)
            self.assertRedirects(response, reverse("admin:login", query={"next": url}),
                                 fetch_redirect_response=False)

    def test_competition_form_links_follow_the_role_and_keep_standard_controls(self):
        self.client.force_login(self.organizer)
        form = self.client.get(self.form_url)
        self.assertContains(form, "competitions/admin.css")
        self.assertTrue(finders.find("competitions/admin.css"))
        self.assertContains(form, 'id="competition_form"')
        self.assertContains(form, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(form, '<select name="status"')
        self.assertNotContains(form, "Раунды (mock)")
        for name in ("game_detail", "organizer_overview", "game_scoreboard", "admin:competitions_launch_diagnostics"):
            url = reverse(name, args=[self.competition.pk])
            self.assertContains(form, f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 200)
        self.charlie.is_staff = True
        self.charlie.save()
        self.charlie.user_permissions.add(Permission.objects.get(codename="view_competition"))
        self.client.force_login(self.charlie)
        form = self.client.get(self.form_url)
        self.assertContains(form, reverse("game_scoreboard", args=[self.competition.pk]))
        for name in ("game_detail", "organizer_overview", "admin:competitions_launch_diagnostics"):
            self.assertNotContains(form, reverse(name, args=[self.competition.pk]))
        self.assertNotContains(form, 'name="_save"')

    def test_search_filters_counts_and_membership_link(self):
        self.client.force_login(self.root_user)
        Competition.objects.create(name="Unrelated fixture")
        response = self.client.get(admin_list("competition"), {"q": "CTF", "status__exact": "running"})
        self.assertEqual(list(response.context["cl"].result_list), [self.competition])
        response = self.client.get(admin_list("team"), {"q": "Red"})
        team, = response.context["cl"].result_list
        self.assertEqual((team.pk, team.total_members), (self.red.pk, 1))
        url = reverse("admin:competitions_teammembership_changelist", query={"team__id__exact": self.red.pk})
        self.assertContains(response, f'href="{url}"')
        members = self.client.get(url).context["cl"].result_list
        self.assertEqual([membership.user_id for membership in members], [self.alice.pk])
        service, = self.client.get(admin_list("service"), {"q": self.service.name}).context["cl"].result_list
        self.assertEqual(service.total_instances, 2)

    def test_team_service_and_round_filters_work_with_search(self):
        self.client.force_login(self.root_user)
        empty_team = Team.objects.create(name="Red reserves")
        for value, expected in (("empty", empty_team), ("filled", self.red)):
            page = self.client.get(admin_list("team"), {"q": "Red", "roster": value})
            self.assertEqual(list(page.context["cl"].result_list), [expected])
        catalog = Service.objects.create(name="Web catalog", runtime="catalog_http")
        services = self.client.get(admin_list("service"), {"q": "web", "runtime__exact": "catalog_http"})
        self.assertEqual(list(services.context["cl"].result_list), [catalog])
        first = open_round(self.competition, self.organizer, number=1)
        finish_round(first, self.organizer)
        second = open_round(self.competition, self.organizer, number=2)
        rounds = self.client.get(admin_list("round"), {"q": "2", "state__exact": "open"})
        self.assertEqual(list(rounds.context["cl"].result_list), [second])
        self.assertContains(rounds, 'data-state="open">Открыт')
        runs = self.client.get(admin_list("checkerrun"))
        self.assertContains(runs, 'data-state="OK">Успешно (OK)')
        self.assertContains(runs, "Нет результата")

    def test_history_is_read_only_even_for_superuser_and_gets_do_not_write(self):
        self.client.force_login(self.root_user)
        game_round = open_round(self.competition, self.organizer, number=1)
        finish_round(game_round, self.organizer)
        recovery = CompetitionRecoveryAction.objects.create(
            id=uuid.uuid4(), competition=self.competition, initiated_by=self.organizer,
            message="Private operator note", diagnosis={"fixture": "private-snapshot-marker"},
        )
        change = reverse("admin:competitions_competitionrecoveryaction_change", args=[recovery.pk])
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(change)
            scores = self.client.get(admin_list("scoreevent"))
            self.assertEqual(self.client.get(self.form_url).status_code, 200)
            self.assertEqual(self.client.get(admin_list("competitionlaunchattempt")).status_code, 200)
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE ", "REPLACE "))
                             for q in queries.captured_queries))
        self.assertNotContains(page, "private-snapshot-marker")
        self.assertNotContains(page, "Private operator note")
        self.assertContains(scores, reverse("admin:competitions_round_change", args=[game_round.pk]))
        self.assertEqual(self.client.post(change, {"message": "replacement"}).status_code, 403)
        delete = reverse("admin:competitions_competitionrecoveryaction_delete", args=[recovery.pk])
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 403)
        recovery.refresh_from_db()
        self.assertEqual(recovery.message, "Private operator note")

    def test_team_and_checker_lists_have_constant_query_counts_as_rows_increase(self):
        self.client.force_login(self.root_user)
        first = open_round(self.competition, self.organizer, number=1)
        finish_round(first, self.organizer)
        urls = [admin_list("team"), admin_list("checkerrun"), admin_list("scoreevent")]

        def count_queries(url):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200)
            return len(queries)

        for url in urls:
            self.client.get(url)  # Warm Django's content-type cache.
        before = [count_queries(url) for url in urls]
        for i in range(5):
            team = Team.objects.create(name=f"Extra {i}")
            TeamMembership.objects.create(team=team, user=self.charlie)
        second = open_round(self.competition, self.organizer, number=2)
        finish_round(second, self.organizer)
        self.assertEqual([count_queries(url) for url in urls], before)


class CheckerAdministrationTests(HTTPFixtures, TestCase):
    def test_job_filter_and_detail_only_display_operator_metadata(self):
        self.client.force_login(self.organizer)
        game_round = self.open_http()
        flag = game_round.flags.first()
        job = flag.jobs.get()
        args = {"state__exact": "pending", "operation__exact": "put_flag"}
        jobs = self.client.get(admin_list("checkerjob"), args)
        self.assertEqual(jobs.context["cl"].result_count, 2)
        self.assertContains(jobs, 'data-state="pending"')
        self.assertContains(jobs, "Нет результата")
        self.assertNotContains(jobs, 'data-state="OK"')
        detail = self.client.get(reverse("admin:competitions_checkerjob_change", args=[job.pk]))
        for page in (jobs, detail):
            for value in (flag.digest, flag.material.ciphertext, job.endpoint.token_ciphertext, job.container_id):
                self.assertNotContains(page, value)
