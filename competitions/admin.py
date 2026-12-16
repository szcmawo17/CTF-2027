from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_http_methods

from .models import (
    Competition, CompetitionParticipation, PlayerParticipation, Team,
    TeamInvitation, TeamMembership, Service, TeamService,
    CompetitionLaunchAttempt, CompetitionRecoveryAction,
    Round, CheckerRun, Capture, ScoreEvent, CheckerJob,
)
from .mutation import mutation_transaction
from .services import open_registration, start_competition, finish_competition
from .team_services import add_team_member, validate_member_add
from .infrastructure import stop_team_service, restart_team_service
from .services import is_organizer, require_organizer
from .launch_recovery import diagnose_launch, request_manual_review, MANUAL_INSTRUCTION


admin.site.site_header = "CTF Platform Administration"
admin.site.site_title = "CTF Platform Administration"
admin.site.index_title = "Управление платформой"


def status_badge(code, label):
    return format_html('<span class="ctf-status" data-state="{}">{}</span>', code, label)


def checker_result(code):
    labels = {
        "OK": "Успешно", "DOWN": "Сервис недоступен",
        "MUMBLE": "Некорректный ответ", "ERROR": "Ошибка проверки",
    }
    return status_badge(code, f"{labels[code]} ({code})") if code in labels else "Нет результата"


@admin.display(description="Диагностика")
def diagnostics_link(obj):
    url = reverse("admin:competitions_launch_diagnostics", args=[obj.competition_id])
    return format_html('<a href="{}">История запуска</a>', url)


def run_transition(request, queryset, operation):
    for competition in queryset:
        try:
            result = operation(competition, request.user)
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        else:
            messages.success(request, f"{result.name}: {result.get_status_display()}")


@admin.action(description="Открыть регистрацию", permissions=["change"])
def open_registrations(modeladmin, request, queryset):
    run_transition(request, queryset, open_registration)


@admin.action(description="Запустить соревнование", permissions=["change"])
def start_competitions(modeladmin, request, queryset):
    run_transition(request, queryset, start_competition)


@admin.action(description="Завершить соревнование (без остановки контейнеров)", permissions=["change"])
def finish_competitions(modeladmin, request, queryset):
    run_transition(request, queryset, finish_competition)


class SerializedAdmin(admin.ModelAdmin):
    list_per_page = 40

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST":
            try:
                with mutation_transaction():
                    return super().changeform_view(request, object_id, form_url, extra_context)
            except ValidationError as error:
                # Catch after rollback, including SQLite's busy-writer error.
                messages.error(request, " ".join(error.messages))
                return HttpResponseRedirect(request.path)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Competition)
class CompetitionAdmin(SerializedAdmin):
    list_display = ("name", "competition_status", "launch_status")
    list_filter = ("status", "launch_state")
    search_fields = ("name",)
    ordering = ("name", "pk")
    actions = [open_registrations, start_competitions, finish_competitions]

    def get_readonly_fields(self, request, obj=None):
        fields = ("status", "launch_state", "roster_frozen_at", "roster_verified", "current_launch_attempt")
        if obj and (obj.roster_frozen_at or obj.status in ("running", "finished")
                    or (obj.status == "registration" and obj.play_mode != "classic")):
            fields += ("services",)
        return fields

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        if is_organizer(request.user):
            return (*columns, "game_tools")
        return columns

    @admin.display(description="Статус", ordering="status")
    def competition_status(self, obj):
        return status_badge(obj.status, obj.get_status_display())

    @admin.display(description="Запуск", ordering="launch_state")
    def launch_status(self, obj):
        return status_badge(obj.launch_state, obj.get_launch_state_display())

    def get_urls(self):
        return [path(
            "<int:competition_id>/launch-diagnostics/",
            self.admin_site.admin_view(self.launch_diagnostics),
            name="competitions_launch_diagnostics",
        )] + super().get_urls()

    @admin.display(description="Страницы соревнования")
    def game_tools(self, obj):
        return format_html(
            '<div class="ctf-links"><a href="{}">Обзор организатора</a><a href="{}">Игровой экран</a></div>',
            reverse("organizer_overview", args=[obj.pk]), reverse("game_detail", args=[obj.pk]),
        )

    @method_decorator(require_http_methods(["GET", "POST"]))
    def launch_diagnostics(self, request, competition_id):
        require_organizer(request.user)
        competition = get_object_or_404(Competition, pk=competition_id)
        report, token = None, None
        if request.method == "POST":
            try:
                if request.POST.get("operation") == "diagnose":
                    report, token = diagnose_launch(competition, request.user)
                elif request.POST.get("operation") == "manual_review":
                    request_manual_review(competition, request.user, request.POST.get("diagnosis_token", ""))
                    messages.success(request, "Ручное вмешательство зафиксировано. Повторный запуск остаётся заблокирован.")
                    return redirect("admin:competitions_launch_diagnostics", competition_id=competition.pk)
                else:
                    raise ValidationError("Неизвестное действие.")
            except ValidationError as error:
                messages.error(request, " ".join(error.messages))
        competition.refresh_from_db()
        return TemplateResponse(request, "admin/competitions/launch_diagnostics.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "История запуска и диагностика", "competition": competition,
            "attempts": competition.launch_attempts.select_related("initiated_by"),
            "recovery_actions": competition.recovery_actions.select_related("initiated_by"),
            "report": report, "diagnosis_token": token, "instruction": MANUAL_INSTRUCTION,
            "can_request_review": (
                report is not None and report["database_unchanged"]
                and competition.status == "registration"
                and competition.launch_state in ("deploying", "failed", "review")
                and not competition.recovery_actions.filter(
                    attempt_id=competition.current_launch_attempt_id
                ).exists()
            ),
        })


class TeamRosterFilter(admin.SimpleListFilter):
    title = "состав команды"
    parameter_name = "roster"

    def lookups(self, request, model_admin):
        return (("filled", "Есть участники"), ("empty", "Без участников"))

    def queryset(self, request, queryset):
        if self.value() == "filled":
            return queryset.filter(total_members__gt=0)
        if self.value() == "empty":
            return queryset.filter(total_members=0)
        return queryset


@admin.register(Team)
class TeamAdmin(SerializedAdmin):
    list_display = ("name", "member_count")
    list_filter = (TeamRosterFilter,)
    search_fields = ("name",)
    ordering = ("name", "pk")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(total_members=Count("memberships"))

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        if self.admin_site.get_model_admin(TeamMembership).has_view_permission(request):
            return (*columns, "memberships_link")
        return columns

    @admin.display(description="Участников", ordering="total_members")
    def member_count(self, obj):
        return obj.total_members

    @admin.display(description="Состав команды")
    def memberships_link(self, obj):
        url = reverse("admin:competitions_teammembership_changelist", query={"team__id__exact": obj.pk})
        return format_html('<a href="{}">Открыть состав</a>', url)


@admin.register(Service)
class ServiceAdmin(SerializedAdmin):
    list_display = ("name", "runtime", "instance_count")
    list_filter = ("runtime",)
    search_fields = ("name",)
    ordering = ("name", "pk")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(total_instances=Count("team_services"))

    @admin.display(description="Экземпляров", ordering="total_instances")
    def instance_count(self, obj):
        return obj.total_instances

    def get_readonly_fields(self, request, obj=None):
        # A published task already relies on this runtime before deployment.
        if obj and (obj.team_services.exists() or obj.competitions.filter(
                status="registration", play_mode__in=("investigation", "practice")).exists()):
            return ("runtime",)
        return ()


class MembershipAdminForm(forms.ModelForm):
    class Meta:
        model = TeamMembership
        fields = ("team", "user", "role")

    def clean(self):
        data = super().clean()
        if all(data.get(field) for field in ("team", "user", "role")):
            validate_member_add(data["team"], data["user"], data["role"])
        return data


@admin.register(TeamMembership)
class TeamMembershipAdmin(SerializedAdmin):
    form = MembershipAdminForm
    list_display = ("team", "user", "role")
    list_filter = ("role",)
    search_fields = ("team__name", "user__username")
    list_select_related = ("team", "user")

    def has_change_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change:
            raise PermissionDenied("Используйте действия капитана для изменения состава.")
        saved = add_team_member(obj.team, obj.user, obj.role, request.user)
        obj.pk = saved.pk
        obj._state = saved._state


class ReadOnlyAdmin(admin.ModelAdmin):
    list_per_page = 40

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrganizerHistoryAdmin(ReadOnlyAdmin):
    def has_view_permission(self, request, obj=None):
        return is_organizer(request.user)


@admin.register(Round)
class RoundAdmin(OrganizerHistoryAdmin):
    list_display = ("competition", "number", "round_state", "started_at", "expires_at", "finished_at", "checker_backend")
    list_select_related = ("competition",)
    search_fields = ("competition__name", "=number")
    list_filter = ("state", "checker_backend")
    ordering = ("-started_at", "-pk")

    @admin.display(description="Состояние", ordering="state")
    def round_state(self, obj):
        return status_badge(obj.state, obj.get_state_display())


@admin.register(CheckerJob)
class CheckerJobAdmin(OrganizerHistoryAdmin):
    list_display = ("operation", "flag__round__competition", "flag__round__number", "job_state",
                    "job_result", "attempts", "created_at", "finished_at")
    fields = ("id", "operation", "state", "attempts", "created_at", "deadline", "started_at", "finished_at", "result", "error_code")
    list_select_related = ("flag__round__competition",)
    list_filter = ("state", "operation", "result")
    search_fields = ("flag__round__competition__name", "flag__team_service__participation__team__name")
    ordering = ("-created_at", "pk")

    @admin.display(description="Задание", ordering="state")
    def job_state(self, obj):
        labels = {"pending": "Ожидает", "running": "В работе", "done": "Обработано", "expired": "Истекло"}
        return status_badge(obj.state, labels[obj.state])

    @admin.display(description="Результат", ordering="result")
    def job_result(self, obj):
        return checker_result(obj.result)


@admin.register(CheckerRun)
class CheckerRunAdmin(OrganizerHistoryAdmin):
    list_display = ("flag__round__competition", "flag__round__number", "flag__team_service__participation__team",
                    "flag__team_service__service", "installation", "retention", "availability", "checked_at")
    list_select_related = ("flag__round__competition", "flag__team_service__participation__team", "flag__team_service__service")
    list_filter = ("put_status", "get_status", "service_status")
    search_fields = ("flag__round__competition__name", "flag__team_service__participation__team__name", "flag__team_service__service__name")
    empty_value_display = "Не проверено"
    ordering = ("-pk",)

    @admin.display(description="Установка", ordering="put_status")
    def installation(self, obj):
        return checker_result(obj.put_status)

    @admin.display(description="Сохранность", ordering="get_status")
    def retention(self, obj):
        return checker_result(obj.get_status)

    @admin.display(description="Доступность", ordering="service_status")
    def availability(self, obj):
        return checker_result(obj.service_status)


@admin.register(Capture)
class CaptureAdmin(OrganizerHistoryAdmin):
    list_display = ("id", "attacker", "submitted_by", "created_at")
    list_select_related = ("attacker__team", "attacker__competition", "submitted_by__user",
                           "submitted_by__participation__team", "submitted_by__participation__competition")


@admin.register(ScoreEvent)
class ScoreEventAdmin(OrganizerHistoryAdmin):
    list_display = ("kind", "participation__competition", "participation__team", "points", "created_at", "round_link")
    list_select_related = ("participation__competition", "participation__team", "flag__round")
    list_filter = ("kind",)
    search_fields = ("participation__competition__name", "participation__team__name")
    ordering = ("-created_at", "-pk")

    @admin.display(description="Раунд", ordering="flag__round__number")
    def round_link(self, obj):
        url = reverse("admin:competitions_round_change", args=[obj.flag.round_id])
        return format_html('<a href="{}">Раунд {}</a>', url, obj.flag.round.number)


@admin.register(CompetitionLaunchAttempt)
class CompetitionLaunchAttemptAdmin(OrganizerHistoryAdmin):
    list_display = ("competition", "started_at", "finished_at", "state", "initiated_by", diagnostics_link)
    list_select_related = ("competition", "initiated_by")
    search_fields = ("competition__name", "initiated_by__username")
    list_filter = ("state", "competition")


@admin.register(CompetitionRecoveryAction)
class CompetitionRecoveryActionAdmin(OrganizerHistoryAdmin):
    list_display = ("competition", "attempt", "initiated_by", "created_at", "action", diagnostics_link)
    fields = ("competition", "attempt", "initiated_by", "created_at", "action")
    list_select_related = ("competition", "attempt", "initiated_by")
    list_filter = ("competition",)


@admin.register(TeamInvitation)
class TeamInvitationAdmin(ReadOnlyAdmin):
    list_display = ("team", "invitee", "invited_by", "status", "created_at")
    list_filter = ("status",)
    list_select_related = ("team", "invitee", "invited_by")


@admin.register(CompetitionParticipation)
class CompetitionParticipationAdmin(ReadOnlyAdmin):
    list_display = ("team", "competition", "is_active")
    list_filter = ("competition", "is_active")
    list_select_related = ("team", "competition")
    search_fields = ("competition__name", "team__name")


@admin.register(PlayerParticipation)
class PlayerParticipationAdmin(ReadOnlyAdmin):
    list_display = ("competition", "participation__team", "user", "role")
    list_select_related = ("competition", "participation__team", "user")
    list_filter = ("competition", "role")
    search_fields = ("competition__name", "participation__team__name", "user__username")


def operate_services(request, queryset, operation):
    if not request.user.is_staff or not request.user.has_perm("competitions.change_teamservice"):
        raise PermissionDenied("Нет права управления инфраструктурой.")
    for team_service in queryset:
        if team_service.participation.competition.launch_state in ("deploying", "failed", "review"):
            messages.error(request, "Операции с сервисами заблокированы: запуск выполняется или требует ручной проверки.")
            continue
        try:
            operation(team_service)
        except Exception:
            messages.error(request, "Операция с сервисом не выполнена. Требуется диагностика.")
        else:
            messages.success(request, f"{team_service}: операция выполнена.")


@admin.action(description="Остановить выбранные сервисы", permissions=["operate"])
def stop_services(modeladmin, request, queryset):
    operate_services(request, queryset, stop_team_service)


@admin.action(description="Запустить выбранные сервисы", permissions=["operate"])
def restart_services(modeladmin, request, queryset):
    operate_services(request, queryset, restart_team_service)


@admin.register(TeamService)
class TeamServiceAdmin(ReadOnlyAdmin):
    list_display = ("participation__team", "participation__competition", "service", "instance_status", "host_port")
    fields = ("participation", "service", "status", "host_port")
    list_select_related = ("participation__competition", "participation__team", "service")
    list_filter = ("status", "service")
    search_fields = ("participation__team__name", "participation__competition__name", "service__name")
    actions = [stop_services, restart_services]

    @admin.display(description="Состояние экземпляра", ordering="status")
    def instance_status(self, obj):
        labels = {"created": "Создан", "running": "Запущен", "stopped": "Остановлен", "missing": "Отсутствует"}
        return status_badge(obj.status, labels.get(obj.status, obj.status))

    def has_operate_permission(self, request):
        return request.user.is_staff and request.user.has_perm("competitions.change_teamservice")
