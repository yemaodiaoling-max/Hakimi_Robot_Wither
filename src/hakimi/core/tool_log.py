"""Bounded tool-call diagnostics in ``<base>/state/tool_calls.jsonl``: no prompts, arguments, tokens or output."""
import json
from pathlib import Path
import re
import time

_CODE = re.compile(r'[A-Za-z0-9_.:-]{1,80}')
_KEY = re.compile(r'[A-Za-z0-9_]{1,40}')
# Diagnostic strings are identifiers, codes, model names or profile paths; no spaces, so no prose.
_VALUE = re.compile(r'[A-Za-z0-9_.:/@+=-]{0,120}')
DIAGNOSTICS_LIMIT = 1024


def log_tool_call(base,name,status,**fields):
    """Tiny bounded diagnostics: no prompts, arguments, tokens or tool output."""
    try:
        path=Path(base)/'state/tool_calls.jsonl';path.parent.mkdir(exist_ok=True)
        if path.exists() and path.stat().st_size>1024*1024:
            with path.open('rb') as stream:
                stream.seek(-262144,2);tail=stream.read().partition(b'\n')[2]
            path.write_bytes(tail)
        with path.open('a',encoding='utf-8') as stream:
            stream.write(json.dumps(dict(at=time.time(),tool=name,status=status,**fields))+'\n')
    except OSError:pass


def short_code(value):
    """A short identifier (error code, tool, lane) as is; anything else, such as prose, becomes ``other``."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else 'other'


def _scalar(value):
    if isinstance(value, bool) or isinstance(value, int) and -2**53 < value < 2**53:
        return value
    if isinstance(value, str):
        return value if _VALUE.fullmatch(value) else 'other'
    return None


def clean_diagnostics(value, limit=DIAGNOSTICS_LIMIT):
    """Out-of-band ``_diagnostics`` from a tool, reduced to small metadata for the log.

    Keeps identifier keys with int/bool/short identifier-string values or short lists
    of them; drops everything else and stops adding keys once ``limit`` bytes are used.
    """
    if not isinstance(value, dict):
        return None
    result, size = {}, 2
    for key, item in value.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            continue
        if isinstance(item, (list, tuple)):
            item = [x for x in map(_scalar, item[:8]) if x is not None]
        else:
            item = _scalar(item)
            if item is None:
                continue
        cost = len(json.dumps({key: item})) - 1
        if size + cost > limit:
            continue
        result[key] = item
        size += cost
    return result or None
