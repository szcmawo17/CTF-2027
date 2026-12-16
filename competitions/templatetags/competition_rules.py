from django import template

from competitions.investigations import SCENARIOS
from competitions.organizer import INSTANCE_STATES

register = template.Library()


@register.filter
def scenario_title(key):
    return SCENARIOS[key].title if key in SCENARIOS else "Классическая сдача"


@register.filter
def practice(runtime):
    return next((case for case in SCENARIOS.values() if case.runtime == runtime), None)


@register.filter
def instance_status(value):
    return INSTANCE_STATES.get(value, value)
