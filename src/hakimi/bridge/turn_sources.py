"""Reply-source identities and authorship of a turn payload.

Decides which QQ messages a turn answers, who wrote them, and whether a newer
turn is a follow-up or a same-author merge of an older one.
"""

import re

from hakimi.bridge.turn_schema import _AUDIT_WAKE_MODES


def _reply_sources(payload):
    """QQ input identities, distinct from the outgoing optional quotation."""
    if (not isinstance(payload.get('wake_mode'), str) or payload['wake_mode'] not in _AUDIT_WAKE_MODES
            or payload.get('internal_review') or payload.get('is_proactive') or payload.get('cold_topic_request')
            or str(payload.get('trigger_id', '')).startswith('operator-')):
        return set()
    window = payload.get('listening_window')
    window = window if isinstance(window, dict) else {}
    ids = (payload.get('pending_explicit_question_ids') or window.get('selected_message_ids')
           or [payload.get('reply_target_message_id')])
    session = payload.get('session_key')
    if not isinstance(ids, (list, tuple)):
        return set()
    return {f'{session}/{mid}' for mid in ids if session and re.fullmatch(r'-?\d{1,20}', str(mid))}


def _followup_author(payload, sources):
    """Resolve every source to one QQ author, rejecting missing or conflicting rows."""
    session = payload.get('session_key', '')
    if not isinstance(session, str) or not re.fullmatch(r'(?:group|private):[1-9][0-9]{0,19}', session):
        return None
    authors = set()
    found = set()
    rows = payload.get('recent_context_messages', [])
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict) or row.get('session_key', session) != session:
            continue
        source = f"{session}/{row.get('message_id')}"
        if source in sources:
            found.add(source)
            authors.add(str(row.get('user_id', '')))
    if found != sources or len(authors) != 1:
        return None
    author = next(iter(authors))
    if not re.fullmatch(r'[1-9][0-9]{0,19}', author):
        return None
    if session.startswith('private:') and session != f'private:{author}':
        return None
    return author


def _is_followup(old, new, old_sources, sources):
    session = old.get('session_key')
    if (not session or session != new.get('session_key')
            or old.get('wake_mode') != '即时唤醒(被@/私聊)'
            or new.get('wake_mode') != old.get('wake_mode')
            or not old_sources or not old_sources < sources
            or sources - old_sources != {f"{session}/{new.get('reply_target_message_id')}"}):
        return False
    author = _followup_author(old, old_sources)
    return author is not None and author == _followup_author(new, sources)


def undispatched(state):
    """True while a turn's request has not reached the main conversation model."""
    if not isinstance(state, dict) or state.get('reply_id') or state.get('reply_intent'):
        return False
    return (state.get('status') == 'queued'
            or (state.get('status') in ('primary_active', 'fallback_active') and bool(state.get('dispatch_pending'))))


def author_of(payload):
    """The single QQ author of a turn's reply sources, or None."""
    if not isinstance(payload, dict):
        return None
    sources = _reply_sources(payload)
    return _followup_author(payload, sources) if sources else None


def _same_author_merge(old, new, old_sources, sources):
    """Before dispatch, any newer directed message from the same author may join the turn."""
    session = old.get('session_key')
    if (not session or session != new.get('session_key')
            or old.get('internal_review') or old.get('is_proactive') or old.get('cold_topic_request')
            or not str(new.get('wake_mode', '')).startswith('即时唤醒')
            or not old_sources or not old_sources < sources):
        return False
    author = _followup_author(old, old_sources)
    return author is not None and author == _followup_author(new, sources)
