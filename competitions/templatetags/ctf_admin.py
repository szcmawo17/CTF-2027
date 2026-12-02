from django import template

register = template.Library()


SECTIONS = (
    ("Соревнования и команды", {
        "Competition": "Соревнования", "Team": "Команды", "TeamMembership": "Составы команд",
        "TeamInvitation": "Приглашения", "CompetitionParticipation": "Регистрации команд",
        "PlayerParticipation": "Участники соревнований",
    }),
    ("Сервисы и раунды", {
        "Service": "Учебные сервисы", "TeamService": "Экземпляры сервисов", "Round": "Раунды",
        "CheckerJob": "Очередь заданий", "CheckerRun": "Результаты проверок",
    }),
    ("Игровая история", {
        "ScoreEvent": "Начисления очков", "Capture": "Захваты",
        "CompetitionLaunchAttempt": "История запусков", "CompetitionRecoveryAction": "Ручные решения",
    }),
)


@register.filter
def competition_sections(apps):
    """Reorder the entries already authorized by AdminSite, keeping their action URLs."""
    sections = []
    for app in apps:
        if app["app_label"] != "competitions":
            sections.append(app)
            continue
        available = {model["object_name"]: model for model in app["models"]}
        for heading, names in SECTIONS:
            models = []
            for name, label in names.items():
                if name in available:
                    models.append({**available.pop(name), "name": label})
            if models:
                sections.append({**app, "name": heading, "models": models})
        if available:
            sections.append({**app, "models": list(available.values())})
    return sections
