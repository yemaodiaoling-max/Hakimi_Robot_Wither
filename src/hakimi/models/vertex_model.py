"""Resolve retired Flash model preferences before selecting an inference model."""
HYDROGEN = 'gemini-4-hydrogen'
QQ_REPLY_WAIT_FACTOR = 1.5
HYDROGEN_LOW = 'gemini-4-hydrogen-low'
_RETIRED_FLASH = 'gemini-3.8-flash'


def retired_flash(model):
    if not isinstance(model, str):
        return False
    name = model.strip().rsplit('/', 1)[-1].lower()
    return name == _RETIRED_FLASH or name.startswith(_RETIRED_FLASH + '-')


def native_model(model):
    return HYDROGEN_LOW if retired_flash(model) else model


def vertex_model(model):
    return HYDROGEN if retired_flash(model) or model == 'gemini-3.5-flash-lite' else model
