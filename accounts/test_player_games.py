from django.test import TestCase
from django.urls import reverse

from competitions.game_services import finish_round
from competitions.services import finish_competition
from competitions.test_game_engine import GameFixtures


class PlayerGamesTests(GameFixtures, TestCase):
    def test_player_can_follow_game_and_final_score_from_profile(self):
        self.client.force_login(self.alice)
        game_round = self.open()
        profile = self.client.get(reverse("profile"))
        game = reverse("game_detail", args=[self.competition.pk])
        self.assertContains(profile, "Раунд 1")
        self.assertContains(profile, f'href="{game}"')
        self.assertContains(self.client.get(game), "Сервисы вашей команды")
        finish_round(game_round, self.organizer)
        finish_competition(self.competition, self.organizer)
        self.assertContains(self.client.get(reverse("profile")), "Итоговый рейтинг")
        self.client.force_login(self.organizer)
        self.assertContains(self.client.get(reverse("profile")), "У вас пока нет соревнований")
