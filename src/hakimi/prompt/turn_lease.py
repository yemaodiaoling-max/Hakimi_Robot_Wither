"""The active tool lease: ``activate_context`` writes it for the turn being prompted.

``prompt_context`` re-exports ``activate_context``.
"""
import json
import time
import uuid

from hakimi import paths
from hakimi.chat.image_permissions import allowed_images_for_session
from hakimi.chat.turn_lanes import active_context_path
from hakimi.prompt.group_profiles import SESSION_RE

BASE_DIR = paths.base()


def activate_context(data, base=BASE_DIR, now=None, claim=None):
    now = time.time() if now is None else now
    session = str(data.get("session_key", ""))
    if not SESSION_RE.fullmatch(session):
        raise ValueError("invalid session_key")
    record = {"session_key": session, "trigger_id": uuid.uuid4().hex,
              "issued_at": now, "expires_at": now + 600,
              "wake_mode": str(data.get("wake_mode", ""))[:80],
              "is_proactive": data.get("wake_mode") == "冷场主动抛话题",
              "allowed_image_paths": allowed_images_for_session(session, base, now)}
    from hakimi.memory.smart_memory import visible_users
    record["visible_users"] = visible_users(data)
    if isinstance(data.get("internal_review"), dict):
        review = data["internal_review"]
        candidates = [item for item in review.get("candidates", []) if isinstance(item, dict)]
        target_ids = {str(item.get("person_id", "")) for item in candidates}
        evidence_users = {str(item.get("user_id", "")) for candidate in candidates
                          for item in candidate.get("evidence", []) if isinstance(item, dict)}
        # The lease is only a bounded tool credential.  Keep review_id and the
        # per-candidate isolation IDs here; the full evidence text remains in
        # the original payload and prompt, so the 8192-byte lease limit stays.
        lease_review = {
            "review_id": str(review.get("review_id", "")),
            "candidates": [{
                "person_id": str(candidate.get("person_id", "")),
                "evidence_memory_ids": [str(value) for value in
                                        candidate.get("evidence_memory_ids", [])
                                        if isinstance(value, (str, int))],
            } for candidate in candidates],
        }
        record.update(internal_review=lease_review, allowed_image_paths=[],
                      visible_users={key: value for key, value in record["visible_users"].items()
                                     if key in target_ids | evidence_users},
                      review_id=str(review.get("review_id", "")),
                      is_proactive=False)
    if claim:
        record.update(trigger_id=claim["trigger_id"], owner_token=claim["token"],
                      provider=claim["provider"], expires_at=min(now + 600, claim["deadline"]))
    target = active_context_path(base)
    target.parent.mkdir(exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return record
