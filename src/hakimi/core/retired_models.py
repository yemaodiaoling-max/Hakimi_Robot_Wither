"""Recognise retired model names; dependency-free so the gateway and model routing share it."""
_RETIRED_FLASH = 'gemini-3.8-flash'


def retired_flash(model):
    if not isinstance(model, str):
        return False
    name = model.strip().rsplit('/', 1)[-1].lower()
    return name == _RETIRED_FLASH or name.startswith(_RETIRED_FLASH + '-')
