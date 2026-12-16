"""Versioned, team-specific CTF cases. No network or service credentials."""
import hashlib
import hmac
from dataclasses import dataclass
from random import Random
from typing import Callable

from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from .models import CheckerJob, Competition, DefenseAction


@dataclass(frozen=True)
class Scenario:
    runtime: str
    title: str
    objective: str
    instructions: str
    defense: str
    checker: str
    question: Callable


def notes(rng):
    # All identifiers here are fictional. No actual memo keys are used.
    readers = list("ABCDE")
    rng.shuffle(readers)
    previous, current, other = readers[:3]
    log = [f"Выдан {previous}", f"выдан {current}"]
    if rng.randrange(2):
        log.extend(["отзыв", f"выдан {other}"])
        current = other
    if rng.randrange(6) == 0:
        log.append("отзыв")
        current = "никто"
    return " → ".join(log), list("ABCDE") + ["никто"], current


def catalog(rng):
    term = rng.choice(("Atlas", "Pocket compass", "Cable", "Map"))
    table = rng.choice(("товары", "характеристики"))
    allowed = f"чтение · {table} · параметр «{term}»"
    choices = [allowed, f"чтение · {table} · склейка «{term}»",
               f"изменение · {table} · параметр «{term}»",
               f"чтение · журнал · параметр «{term}»",
               f"чтение · {table} · параметр «{term}%»",
               f"чтение · {'товары' if table == 'характеристики' else 'характеристики'} · параметр «{term}»"]
    rng.shuffle(choices)
    return f"Нужна таблица «{table}», буквальный запрос «{term}»", choices, allowed


def archive(rng):
    payload = f"release-{rng.getrandbits(48):012x}.txt"
    correct = hashlib.sha256(payload.encode()).hexdigest()[:16]
    choices = [correct] + [hashlib.sha256(f"{payload}-{i}".encode()).hexdigest()[:16] for i in range(5)]
    rng.shuffle(choices)
    return payload, choices, correct


# Adding a runtime never grants access automatically. A new task needs its own
# stable ID. A version already used by an open round must not be redefined.
SCENARIOS = {
    "notes-v1": Scenario(
        "training_http", "Notes · Права читателей", "Установите, кто сохранил доступ к записи после смены прав.",
        "В каждой строке новая заметка. Выдача заменяет прежний ключ читателя, отзыв закрывает чтение "
        "всем читателям. Выберите того, кто может читать в конце журнала. Владельца в списке нет.",
        "В личном блокноте выдайте ключ читателю и проверьте отзыв. Политика капитана закрывает совместное "
        "чтение, сохраняя права владельца.", "Публичная заметка и создание, изменение, чтение и удаление записи.", notes),
    "catalog-v1": Scenario(
        "catalog_http", "Catalog · Минимальные права", "Выберите безопасное обращение к каталогу для каждого заказа.",
        "Разрешено только чтение товаров и характеристик через отдельный параметр. Таблица и значение "
        "должны точно совпадать с заданием. Склейка строк и доступ к журналу запрещены.",
        "Сравните Atlas и Pocket compass до и после защиты. Поиск переходит на параметры, соединение "
        "ограничивает чтение публичными таблицами.", "Поиск, карточка товара и расчёт массы комплекта.", catalog),
    "archive-v1": Scenario(
        "release_http", "Release Archive · Манифест", "Сопоставьте контрольные суммы с содержимым публикаций.",
        "Данные файла — сама строка целиком в UTF-8 без перевода строки. Сверьте первые 16 знаков "
        "SHA-256 с вариантами манифеста. В своих выпусках всегда сравнивайте все 64 знака.",
        "Скачайте файл и манифест, сверьте SHA-256. Капитан фиксирует проверенные публикации. "
        "Несовпадение требует восстановления оператором из эталона до защиты.",
        "Состав манифеста, карточка и байты обоих файлов.", archive),
}


def validate_rules(mode, types, services, automatic):
    if mode not in dict(Competition.PLAY_MODES):
        raise ValidationError("Неизвестный режим соревнования.")
    if mode == "practice" and not services:
        raise ValidationError("Для практики выберите хотя бы один сервис команды.")
    if mode != "investigation":
        if types:
            raise ValidationError("Выберите Кубок расследований, чтобы включить задания соперников.")
        return
    if not automatic or not types:
        raise ValidationError("Для Кубка нужны автоматические HTTP-раунды и хотя бы одно задание.")
    runtimes = {service.runtime for service in services}
    if any(key not in SCENARIOS or SCENARIOS[key].runtime not in runtimes for key in types):
        raise ValidationError("Для каждого задания выберите соответствующий учебный сервис.")
    if len({SCENARIOS[key].runtime for key in types}) != len(types):
        raise ValidationError("Для одного типа сервиса можно выбрать только один сценарий.")


def round_cases(game, started):
    if game.play_mode != "investigation":
        return {}, set()
    validate_rules(game.play_mode, game.case_types, game.services.all(), game.automatic)
    mapping = {SCENARIOS[key].runtime: key for key in game.case_types}
    defended = DefenseAction.objects.filter(
        endpoint__team_service__participation__competition=game, instance_id=F("endpoint__instance_id"),
        state="confirmed", finished_at__lte=started,
    ).values_list("endpoint__team_service_id", flat=True)
    return mapping, set(defended)


def targets(game, player, now=None):
    """The committed PUT is the registration for an instance in this round."""
    now = now or timezone.now()
    if (game.play_mode != "investigation" or not game.automatic or not game.roster_verified
            or not game.roster_frozen_at or game.status != "running" or game.launch_state != "idle"
            or player.competition_id != game.pk):
        return CheckerJob.objects.none()
    allowed = Q(pk__in=[])
    for key in game.case_types:
        if key in SCENARIOS:
            allowed |= Q(flag__case_type=key, flag__team_service__service__runtime=SCENARIOS[key].runtime)
    return CheckerJob.objects.filter(
        allowed, operation="put_flag", state="done", result="OK", flag__state="installed",
        flag__checker_run__put_status="OK", flag__round__competition=game, flag__round__state="open",
        flag__round__checker_backend="http", flag__round__started_at__lte=now, flag__round__expires_at__gt=now,
        flag__team_service__participation__competition=game, flag__team_service__participation__is_active=True,
        flag__team_service__service__in=game.services.all(), flag__team_service__status="running",
        endpoint__team_service_id=F("flag__team_service_id"), instance_id=F("endpoint__instance_id"),
        port=F("endpoint__port"), container_id=F("endpoint__container_id"),
        flag__team_service__host_port=F("port"), flag__team_service__container_id=F("container_id"),
    ).exclude(container_id="").exclude(flag__team_service__participation_id=player.participation_id).exclude(
        flag__captures__attacker_id=player.participation_id
    ).select_related("flag__team_service__participation__team", "flag__team_service__service", "flag__round")


@sensitive_variables()
def _rows(job, participation_id):
    flag = job.flag
    spec = SCENARIOS[flag.case_type]
    seed = salted_hmac("ctf.investigation.v1",
                       f"{job.pk}/{job.instance_id}/{flag.pk}/{flag.round_id}/{participation_id}/{flag.case_type}",
                       algorithm="sha256").digest()
    rng = Random(seed)  # Only for reproducible synthetic materials, never for service flags.
    for index in range(7 if flag.reinforced else 5):
        prompt, options, correct = spec.question(rng)
        codes = rng.sample(range(65536), len(options))
        variants = [(option, f"{code:04x}") for option, code in zip(options, codes)]
        yield {"prompt": prompt, "variants": variants}, variants[options.index(correct)][1]


def materials(job, player):
    return [row for row, _ in _rows(job, player.participation_id)]


@sensitive_variables()
def verify_case(job, player, value):
    if not isinstance(value, str) or not value.isascii() or len(value) > 69:
        return False
    parts = (code for _, code in _rows(job, player.participation_id))
    return hmac.compare_digest(value, "CTF{" + "-".join(parts) + "}")
