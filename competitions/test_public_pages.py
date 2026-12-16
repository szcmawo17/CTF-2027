from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .game_services import finish_round
from .models import Competition, CompetitionParticipation, PlayerParticipation, Team
from .test_game_engine import GameFixtures


class PublicPageTests(GameFixtures, TestCase):
    def test_equal_totals_share_place_and_keep_engine_order(self):
        finish_round(self.open(), self.organizer)
        previous = Team.objects.create(name="Former team")
        CompetitionParticipation.objects.create(team=previous, competition=self.competition, is_active=False)
        page = self.client.get(reverse("game_scoreboard", args=[self.competition.pk]))
        self.assertEqual(
            [(row["rank"], row["team"].pk, row["total"]) for row in page.context["rows"]],
            [(1, self.red.pk, 11), (1, self.blue.pk, 11), (3, previous.pk, 0)],
        )
        self.assertContains(page, 'class="leader"', count=2)
        self.assertContains(page, 'class="rank">3</td>')
        self.assertContains(page, "Предварительный")

    def test_game_links_follow_actual_access_and_team_links_follow_membership(self):
        detail = reverse("competition_detail", args=[self.competition.pk])
        scores = reverse("game_scoreboard", args=[self.competition.pk])
        game_link = f'href="{reverse("game_detail", args=[self.competition.pk])}"'
        self.client.force_login(self.charlie)
        for page in (detail, scores):
            self.assertNotContains(self.client.get(page), game_link)
        self.client.force_login(self.alice)
        for page in (detail, scores):
            self.assertContains(self.client.get(page), game_link)
        response = self.client.get(detail)
        self.assertContains(response, f'href="{reverse("team_detail", args=[self.red.pk])}"')
        self.assertNotContains(response, f'href="{reverse("team_detail", args=[self.blue.pk])}"')

    def test_list_and_roster_queries_are_bounded_with_multiple_competitions_and_players(self):
        other = Competition.objects.create(name="Второй тур", status="registration")
        CompetitionParticipation.objects.create(team=self.red, competition=other)
        member = get_user_model().objects.create_user(username="red-member")
        PlayerParticipation.objects.create(
            competition=self.competition, participation=self.red_p, user=member, role="member",
        )
        with self.assertNumQueries(2):
            page = self.client.get(reverse("competition_list"))
        self.assertContains(page, "Второй тур")
        # Competition, participations, players and the published service list.
        with self.assertNumQueries(4):
            page = self.client.get(reverse("competition_detail", args=[self.competition.pk]))
        self.assertContains(page, self.service.name)
        self.assertContains(page, member.username)
        self.assertContains(page, self.bob.username)

    def test_invalid_form_links_field_to_inline_error_and_keeps_label(self):
        self.client.force_login(self.alice)
        page = self.client.post(reverse("team_create"), {"name": ""})
        self.assertContains(page, 'for="id_name"')
        self.assertContains(page, 'id="id_name_error"')
        self.assertContains(page, 'aria-invalid="true"')
        self.assertContains(page, 'aria-describedby="id_name_error"')
