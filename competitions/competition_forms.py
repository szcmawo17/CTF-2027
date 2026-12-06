from django import forms

from .models import Competition, Service


class ServiceChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, service):
        return f"{service.name} — {service.get_runtime_display()}"


class CompetitionSetupForm(forms.ModelForm):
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
