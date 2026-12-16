from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .game_services import audit_scores, open_round, player_for, scoreboard, submit_flag
from .investigations import SCENARIOS, materials, targets, verify_case
from .models import Capture, CheckerEndpoint, Competition, DefenseAction, PlayerParticipation, ScoreEvent, TeamService
from .services import open_registration, save_competition_setup
from .test_real_checker import HTTPFixtures


class InvestigationTests(HTTPFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.game = self.competition
        self.game.refresh_from_db()
        self.game.automatic = True
        self.game.play_mode = "investigation"
        self.game.case_types = ["notes-v1"]
        self.game.save()
        TeamService.objects.update(status="running")
        self.red_player = player_for(self.game, self.alice)
        self.blue_player = player_for(self.game, self.bob)
        self.client.force_login(self.alice)
        self.detail = reverse("game_detail", args=[self.game.pk])
        self.submit = reverse("game_submit_flag", args=[self.game.pk])

    def start(self, number=1):
        return open_round(self.game, self.organizer, number=number, backend="http", scheduled=True)

    def close(self, current):
        current.started_at = timezone.now() - timedelta(seconds=40)
        current.expires_at = timezone.now() - timedelta(seconds=1)
        current.save()
        self.drain()

    def case(self):
        return targets(self.game, self.red_player).get()

    def test_isolation_across_players_competitions_instances_and_rounds(self):
        current = self.start()
        self.assertFalse(targets(self.game, self.red_player).exists())
        self.drain()
        job = self.case()
        url = reverse("investigation", args=[self.game.pk, job.flag_id])
        self.assertContains(self.client.get(self.detail), url)
        case = self.client.get(url)
        self.assertContains(case, "Права читателей")
        self.assertEqual(len(case.context["rows"]), 5)
        for hidden in (job.flag.digest, job.container_id, job.endpoint.token_ciphertext, str(job.instance_id)):
            self.assertNotContains(case, hidden)
        self.assertIn("no-store", case["Cache-Control"])
        peer = Client()
        self.assertEqual(peer.get(url).status_code, 302)
        for user, status in ((self.bob, 404), (self.charlie, 403), (self.organizer, 403)):
            peer.force_login(user)
            self.assertEqual(peer.get(url).status_code, status)
        self.assertEqual(self.client.post(url).status_code, 405)
        other = Competition.objects.create(name="Other", status="running")
        self.assertEqual(self.client.get(reverse("investigation", args=[other.pk, job.flag_id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("team_app", args=[self.game.pk, job.flag.team_service_id])).status_code, 404)
        self.assertEqual(self.client.get(url + "checker/health").status_code, 404)
        self.assertEqual(self.client.get(url).context["rows"], case.context["rows"])
        self.assertNotEqual(case.context["rows"], materials(job, self.blue_player))
        CheckerEndpoint.objects.filter(pk=job.endpoint_id).update(port=60000)
        self.assertEqual(self.client.get(url).status_code, 404)
        CheckerEndpoint.objects.filter(pk=job.endpoint_id).update(port=job.port)
        self.close(current)
        self.start(2)
        self.drain()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotEqual(case.context["rows"], materials(self.case(), self.red_player))
        PlayerParticipation.objects.filter(pk=self.red_player.pk).update(competition=other)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_only_verified_case_can_score_once_and_availability_survives(self):
        current = self.start()
        raw = self.plaintext(self.blue_p)
        self.drain()
        job = self.case()
        own = targets(self.game, self.blue_player).get()
        self.assertFalse(submit_flag(self.game, self.alice, raw).accepted)
        self.assertFalse(submit_flag(self.game, self.alice, raw, target=str(job.flag_id)).accepted)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.alice)
        post = {"flag": "test proof", "target": str(job.flag_id)}
        self.assertEqual(csrf.post(self.submit, post).status_code, 403)
        # Stub just the answer comparison. The end-to-end drill uses manual input.
        with patch("competitions.game_services.verify_case", return_value=True) as verification:
            self.assertFalse(submit_flag(self.game, self.alice, "x", target=str(own.flag_id)).accepted)
            csrf.get(reverse("investigation", args=[self.game.pk, job.flag_id]))
            from django.conf import settings
            post["csrfmiddlewaretoken"] = csrf.cookies[settings.CSRF_COOKIE_NAME].value
            self.assertEqual(csrf.post(self.submit, post).status_code, 302)
            self.assertEqual(csrf.post(self.submit, post).status_code, 302)
            self.assertEqual(verification.call_count, 1)
        self.assertEqual(Capture.objects.get().submitted_by, self.red_player)
        self.assertEqual(ScoreEvent.objects.get().points, 10)
        self.assertFalse(targets(self.game, self.red_player).exists())
        self.assertContains(self.client.get(self.detail), "Атака +10")
        self.assertContains(self.client.get(self.detail), "+10 очков атаки")
        self.client.force_login(self.bob)
        page = self.client.get(self.detail)
        self.assertNotContains(page, "+10 очков атаки")
        self.assertContains(page, "Бонус защиты")
        self.assertEqual(page.context["place"], 2)
        self.close(current)
        self.assertEqual([row["total"] for row in scoreboard(self.game)], [21, 1])
        self.assertTrue(audit_scores(self.game)["ok"])

    def test_deadline_and_inactive_membership_are_enforced_at_submission(self):
        current = self.start()
        self.drain()
        job = self.case()
        url = reverse("investigation", args=[self.game.pk, job.flag_id])
        with patch("competitions.game_services.verify_case", return_value=True) as verify:
            with patch("competitions.game_services.timezone.now", return_value=current.expires_at):
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertFalse(submit_flag(self.game, self.alice, "answer", target=str(job.flag_id)).accepted)
            self.blue_p.is_active = False
            self.blue_p.save()
            self.assertEqual(self.client.get(url).status_code, 404)
            verify.assert_not_called()
        self.assertFalse(Capture.objects.exists())

    def test_defense_only_changes_the_next_round(self):
        current = self.start()
        self.drain()
        job = self.case()
        before = materials(job, self.red_player)
        DefenseAction.objects.create(endpoint=job.endpoint, instance_id=job.instance_id,
            captain=self.blue_player, state="confirmed", finished_at=timezone.now())
        self.assertEqual(materials(self.case(), self.red_player), before)
        self.close(current)
        self.start(2)
        self.drain()
        self.assertEqual(len(materials(self.case(), self.red_player)), 7)
        self.assertFalse(targets(self.game, self.blue_player).get().flag.reinforced)

    def test_fixed_example_verifies_format_without_exposing_answer_to_template(self):
        self.start()
        self.drain()
        job = self.case()
        for key in SCENARIOS:
            job.flag.case_type = key
            rows = materials(job, self.red_player)
            for row in rows:
                self.assertEqual(set(row), {"prompt", "variants"})
                self.assertEqual(len(set(code for _, code in row["variants"])), 6)
            self.assertFalse(verify_case(job, self.red_player, "CTF{…}"))
        with patch("competitions.investigations._rows", return_value=[({}, "abcd"), ({}, "ff00")]):
            self.assertTrue(verify_case(job, self.red_player, "CTF{abcd-ff00}"))
            self.assertFalse(verify_case(job, self.red_player, "CTF{ff00-abcd}"))

    def test_practice_rejects_even_a_valid_service_value(self):
        self.game.play_mode, self.game.case_types = "practice", []
        self.game.save()
        self.start()
        raw = self.plaintext(self.blue_p)
        self.drain()
        self.assertFalse(submit_flag(self.game, self.alice, raw).accepted)
        self.assertNotContains(self.client.get(self.detail), self.submit)
        self.assertFalse(Capture.objects.exists())

    def test_organizer_rules_require_matching_services_and_lock_on_publication(self):
        from .admin import ServiceAdmin
        from .models import Service
        from django.contrib import admin

        draft = Competition.objects.create(name="Investigation")
        fields = dict(competition_id=draft.pk, name=draft.name, description="rules", services=[self.service],
                      automatic=True, play_mode="investigation")
        for keys in ([], ["unknown"], ["catalog-v1"], ["notes-v1", "notes-v1"]):
            with self.assertRaises(ValidationError):
                save_competition_setup(self.organizer, case_types=keys, **fields)
        fields["case_types"] = ["notes-v1"]
        save_competition_setup(self.organizer, **fields)
        open_registration(draft, self.organizer)
        page = Client().get(reverse("competition_detail", args=[draft.pk]))
        self.assertContains(page, "Кубок расследований")
        self.assertContains(page, "Права читателей")
        with self.assertRaises(ValidationError):
            save_competition_setup(self.organizer, **fields)

        fresh = Service.objects.create(name="Private notes", runtime="training_http")
        model_admin = ServiceAdmin(Service, admin.site)
        self.assertNotIn("runtime", model_admin.get_readonly_fields(None, fresh))
        practice = Competition.objects.create(name="Practice", play_mode="practice")
        with self.assertRaises(ValidationError):
            open_registration(practice, self.organizer)
        practice.services.add(fresh)
        open_registration(practice, self.organizer)
        self.assertIn("runtime", model_admin.get_readonly_fields(None, fresh))
        with self.assertRaises(ValidationError):
            open_round(self.game, self.organizer, number=1, backend="mock", scheduled=True)
