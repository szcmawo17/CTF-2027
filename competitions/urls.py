from django.urls import path

from . import game_views, gateway, organizer_views, report_views, views


urlpatterns = [
    path("<int:competition_id>/game/opponents/<int:target>/", gateway.opponent_app, name="opponent_app"),
    path("<int:competition_id>/game/opponents/<int:target>/<slug:action>/", gateway.opponent_app,
         name="opponent_operation"),
    path("<int:competition_id>/apps/<int:service_id>/", gateway.team_app, name="team_app"),
    path("<int:competition_id>/apps/<int:service_id>/<path:operation>", gateway.team_app, name="team_operation"),
    path("manage/", organizer_views.manage_competitions, name="manage_competitions"),
    path("manage/new/", organizer_views.competition_setup, name="competition_create"),
    path("<int:competition_id>/organizer/setup/", organizer_views.competition_setup, name="competition_setup"),
    path("<int:competition_id>/organizer/actions/<slug:operation>/", organizer_views.competition_transition,
         name="competition_transition"),
    path("<int:competition_id>/organizer/", game_views.organizer_overview, name="organizer_overview"),
    path("<int:competition_id>/organizer/report/", report_views.organizer_report, name="organizer_report"),
    path("<int:competition_id>/organizer/results.csv", report_views.organizer_scores_csv, name="organizer_scores_csv"),
    path("<int:competition_id>/game/defense/<int:service_id>/", game_views.game_apply_defense, name="game_apply_defense"),
    path("<int:competition_id>/game/", game_views.game_detail, name="game_detail"),
    path("<int:competition_id>/game/cases/<int:target>/", game_views.investigation, name="investigation"),
    path("<int:competition_id>/scores/", game_views.game_scoreboard, name="game_scoreboard"),
    path("<int:competition_id>/game/open/", game_views.game_open_round, name="game_open_round"),
    path("<int:competition_id>/game/finish/<int:round_id>/", game_views.game_finish_round, name="game_finish_round"),
    path("<int:competition_id>/game/submit/", game_views.game_submit_flag, name="game_submit_flag"),
    path("", views.competition_list, name="competition_list"),
    path("<int:competition_id>/", views.competition_detail, name="competition_detail"),
    path(
        "<int:competition_id>/register/<int:team_id>/",
        views.competition_register_team,
        name="competition_register_team",
    ),
    path(
        "<int:competition_id>/withdraw/<int:team_id>/",
        views.competition_withdraw_team,
        name="competition_withdraw_team",
    ),
]
