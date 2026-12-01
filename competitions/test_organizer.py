from django.contrib.auth.models import Permission
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .game_services import finish_round
from .checker_http import HTTPResult
from .checker_jobs import claim_job, record_result
from .models import Competition
from .test_game_engine import GameFixtures
from .test_real_checker import HTTPFixtures


class OrganizerOverviewTests(GameFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.overview = reverse("organizer_overview", args=[self.competition.pk])
        self.detail = reverse("competition_detail", args=[self.competition.pk])
        self.game = reverse("game_detail", args=[self.competition.pk])

    def test_only_active_staff_with_change_permission_can_read_overview(self):
        self.assertRedirects(self.client.get(self.overview), reverse("login") + "?next=" + self.overview)
        self.assertNotContains(self.client.get(self.detail), self.overview)
        self.charlie.is_staff = True
        self.charlie.save()
        self.bob.user_permissions.add(Permission.objects.get(codename="change_competition"))
        for user in (self.alice, self.bob, self.charlie):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.overview).status_code, 403)
                self.assertNotContains(self.client.get(self.detail), self.overview)
        self.client.force_login(self.alice)
        self.assertNotContains(self.client.get(self.game), self.overview)
        self.organizer.is_active = False
        self.organizer.save()
        self.client.force_login(self.organizer)
        self.assertEqual(self.client.get(self.overview).status_code, 302)

    def test_navigation_and_empty_open_finished_round(self):
        self.client.force_login(self.organizer)
        self.assertContains(self.client.get(self.detail), self.overview)
        self.assertContains(self.client.get(self.game), self.overview)
        page = self.client.get(self.overview)
        self.assertContains(page, "Раунды ещё не открывались")
        for url in (self.game, self.detail, reverse("game_scoreboard", args=[self.competition.pk]),
                    reverse("admin:competitions_competition_change", args=[self.competition.pk]),
                    reverse("admin:competitions_launch_diagnostics", args=[self.competition.pk])):
            self.assertContains(page, f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(self.overview).status_code, 405)
        game_round = self.open()
        page = self.client.get(self.overview)
        self.assertContains(page, "Открыт раунд 1")
        self.assertEqual(page.context["team_count"], 2)
        self.assertEqual(page.context["service_count"], 1)
        self.assertEqual(len(page.context["service_rows"]), 2)
        self.assertEqual(page.context["game_round"].state, "open")
        finish_round(game_round, self.organizer)
        page = self.client.get(self.overview)
        self.assertContains(page, "Завершён раунд 1")
        self.assertContains(page, "Доступность +1")
        other = Competition.objects.create(name="Второе соревнование")
        other_page = self.client.get(reverse("organizer_overview", args=[other.pk]))
        self.assertNotContains(other_page, "Доступность +1")
        self.assertEqual(other_page.context["team_count"], 0)
        self.assertEqual(other_page.context["service_rows"], [])


class OrganizerQueueTests(HTTPFixtures, TransactionTestCase):
    def test_checking_round_reports_the_actual_queue_and_scoped_results(self):
        self.client.force_login(self.organizer)
        url = reverse("organizer_overview", args=[self.competition.pk])
        game_round = self.open_http()
        self.assertEqual(self.client.get(url).context["queue"]["pending"], 2)
        self.drain()
        finish_round(game_round, self.organizer)
        claim = claim_job()
        page = self.client.get(url)
        self.assertContains(page, "Проверки выполняются")
        self.assertEqual(page.context["queue"], {"pending": 3, "running": 1, "done": 2, "expired": 0})
        self.assertEqual(len(page.context["jobs"]), 6)
        record_result(claim, HTTPResult("DOWN", "unreachable"))
        self.drain()
        page = self.client.get(url)
        self.assertEqual(page.context["game_round"].state, "finished")
        self.assertEqual(page.context["queue"]["done"], 6)
        self.assertContains(page, "DOWN")
        for flag in game_round.flags.all():
            self.assertNotContains(page, flag.digest)
