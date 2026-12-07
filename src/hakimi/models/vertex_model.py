"""Resolve retired Flash model preferences before selecting an inference model."""
from hakimi.core.retired_models import _RETIRED_FLASH, retired_flash  # noqa: F401

HYDROGEN = 'gemini-4-hydrogen'
QQ_REPLY_WAIT_FACTOR = 1.5
HYDROGEN_LOW = 'gemini-4-hydrogen-low'


def native_model(model):
    return HYDROGEN_LOW if retired_flash(model) else model


def vertex_model(model):
    return HYDROGEN if retired_flash(model) or model == 'gemini-3.5-flash-lite' else model
