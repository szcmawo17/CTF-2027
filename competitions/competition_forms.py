from django import forms

from .models import Competition, Service
from .investigations import SCENARIOS


class ServiceChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, service):
        return f"{service.name} — {service.get_runtime_display()}"


class CompetitionSetupForm(forms.ModelForm):
    play_mode = forms.ChoiceField(label="Правила игры", choices=Competition.PLAY_MODES, required=False,
        help_text="Кубок принимает решения заданий. Практика исключает захваты. В классике доступна обычная сдача флагов.")
    case_types = forms.MultipleChoiceField(label="Доступные цели Кубка", required=False,
        choices=[(key, case.title) for key, case in SCENARIOS.items()], widget=forms.CheckboxSelectMultiple,
        help_text="Только для Кубка. Выберите также соответствующие сервисы и автоматическую серию. "
                  "Правила Кубка и практики фиксируются при открытии регистрации.")
    automatic = forms.BooleanField(required=False, label="Автоматическая серия HTTP-раундов")
    starts_at = forms.DateTimeField(required=False, label="Первый раунд не раньше (UTC)",
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
        help_text="Оставьте пустым для старта после развёртывания.")
    round_count = forms.IntegerField(required=False, min_value=1, max_value=1000, label="Раундов в серии")
    round_seconds = forms.IntegerField(required=False, min_value=30, max_value=3600, label="Длительность раунда в секундах")
    stop_after_finish = forms.BooleanField(required=False, label="Остановить контейнеры после автоматической серии")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("play_mode", "case_types", "automatic", "starts_at", "round_count", "round_seconds", "stop_after_finish"):
            self.initial[field] = getattr(self.instance, field)
        if self.instance.status != "draft":
            self.fields["play_mode"].disabled = True

    def clean_play_mode(self):
        return self.cleaned_data["play_mode"] or "classic"

    def clean(self):
        data = super().clean()
        if data.get("automatic") and (not data.get("round_count") or not data.get("round_seconds")):
            raise forms.ValidationError("Задайте число раундов и длительность серии.")
        return data

    services = ServiceChoices(
        label="Сервисы команд", required=False,
        queryset=Service.objects.order_by("name", "pk"),
        widget=forms.CheckboxSelectMultiple,
        help_text="При запуске каждая команда получит по экземпляру каждого выбранного сервиса.",
    )

    class Meta:
        model = Competition
        fields = ("name", "description", "services")
        labels = {"name": "Название соревнования", "description": "Описание для участников"}
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}
