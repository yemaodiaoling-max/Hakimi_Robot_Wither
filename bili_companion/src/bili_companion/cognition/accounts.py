"""One short, stable name for each relay account: ``acct-`` + 6 hex of sha256(API key).

Several profile files can share one account and logs historically named the same account
three ways (``video-line``, ``claude-line`` or the relay hostname). The fingerprint is
derived from the key the profile actually sends, so two profiles on the same account
always show the same name. The key itself is never returned, stored or logged.
"""
import hashlib
from pathlib import Path
from urllib.parse import urlsplit

PREFIX = 'acct-'


def key_fingerprint(api_key_file):
    """``acct-xxxxxx`` for the key stored in ``api_key_file``, or None when it is unreadable."""
    if not api_key_file:
        return None
    try:
        value = Path(api_key_file).read_bytes().strip()
    except (OSError, TypeError, ValueError):
        return None
    if not value:
        return None
    return PREFIX + hashlib.sha256(value).hexdigest()[:6]


def _field(profile, name):
    if isinstance(profile, dict):
        return profile.get(name)
    return getattr(profile, name, None)


def profile_account(profile):
    """``(fingerprint, base host)`` for a loaded profile (ActivatedProfile or raw dict)."""
    base_url = _field(profile, 'base_url')
    try:
        host = urlsplit(base_url).hostname if isinstance(base_url, str) else None
    except ValueError:
        host = None
    return key_fingerprint(_field(profile, 'api_key_file')), host


def account_for(profile):
    return profile_account(profile)[0]


def tag_engine(engine, *, account=None, profile=None):
    """Record which account/profile an engine's calls go to; returns the engine."""
    if engine is not None:
        engine.account = account
        engine.profile_name = profile
    return engine


def tag_profile_engine(engine, profile, name):
    return tag_engine(engine, account=account_for(profile), profile=name)
