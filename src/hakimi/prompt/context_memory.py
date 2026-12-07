"""Memory sections of the turn context: recalled notes, memory opportunity, real-dialogue examples.

``prompt_context`` re-exports every name here.
"""
import hashlib
import re
import sqlite3
from pathlib import Path

from hakimi import paths
from hakimi.core.jsonio import tail_jsonl

BASE_DIR = paths.base()


def select_examples(profile, messages, base=BASE_DIR, limit=2):
    latest = " ".join(str(m.get("text", "")) for m in messages[-3:]).lower()
    seed = hashlib.sha256(latest.encode()).hexdigest()
    examples = tail_jsonl(paths.persona("style_examples.jsonl", base), count=120, max_bytes=262144)
    ranked = []
    for item in examples:
        if item.get("provenance") != "real_human_dialogue" or not isinstance(item.get("source"), dict):
            continue
        if item.get("profile") not in (profile, "quiet_default"):
            continue
        tags = item.get("tags", [])
        score = 2 * (item.get("profile") == profile) + (len(str(item.get("reply", ""))) <= 80)
        score += sum(3 for tag in tags if isinstance(tag, str) and len(tag) > 1 and tag.lower() in latest)
        rank = hashlib.sha256((seed + str(item.get("id", ""))).encode()).hexdigest()
        ranked.append((score, rank, item))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [{k: item[k] for k in ("id", "provenance", "source", "context", "decision", "reply") if k in item}
            for _, _, item in ranked[:limit]]


def legacy_memory(session, messages, target, base, now):
    memories = tail_jsonl(base / "state" / "session_memory.jsonl", count=600, max_bytes=262144)
    runtime_notes, shared_lore = [], []
    from hakimi.memory.smart_memory import alive, shared_records; from hakimi.memory.text import valid_source

    for item in memories:
        created = item.get("created_at", 0)
        note = item.get("note", "")
        if (not alive(item, now)
                or not isinstance(note, str) or not note.strip()):
            continue
        kind = item.get("kind", "preference")
        if kind == "preference" and item.get("session_key") == session:
            runtime_notes.append(note[:150])
        elif kind == "lore":
            source = item.get("source", "")
            if not valid_source(source):
                continue
            rendered = "考据笔记（待复核，不能当原始证据）：" + note[:150] + "\n出处：" + source
            if item.get("session_key") == session:
                runtime_notes.append(rendered)
            elif str(item.get("session_key", "")).startswith("group:"):
                shared_lore.append((item, "跨群"+rendered))
    # Keep complete sources: newest records have priority, older over-budget
    # entries are omitted as a whole. Static preferences retain their 300 cap.
    memory_notes = shared_records(session, messages, target, memories,
        tail_jsonl(base/"state/chat_history.jsonl", count=1536, max_bytes=262144), now, shared_lore)
    runtime_budget = 600-sum(map(len, memory_notes))
    for note in reversed(runtime_notes[-4:]):
        if len(note) <= runtime_budget:
            memory_notes.append(note)
            runtime_budget -= len(note)
    memory_notes.reverse()
    return memory_notes


def memory_opportunity(session, messages, target, base, now):
    """At most one short, conditional reminder; never copies group chat or calls a model."""
    text = str(target.get("text", "") or "")[:600]
    if not text and messages:
        text = str(messages[-1].get("text", "") or "")[:600]
    if len(text.strip()) < 6:
        return None
    from hakimi.memory.memory_lifecycle import social_signal, social_opportunity
    reason = social_signal(text)
    social = None
    try:
        # Accumulated new direct interaction / novelty / recent repair-promise
        # can trigger even when the current sentence has no narrow keyword.
        social = social_opportunity(session, messages, target, base, now, reason=reason)
    except (OSError, sqlite3.Error, ValueError):
        social = None
    # Ordinary discussion/repair cues are optional social opportunities, not
    # an explicit command to save a durable memory when cooldown rejects them.
    explicit_save = bool(re.search(r"记住|记一下|别忘了|以后叫我|称呼我|更正|纠正|更新一下|约定|承诺|答应", text))
    if not social and not explicit_save:
        return None
    reason = str((social or {}).get("reason") or reason or "新的公开互动")
    users = {str(row.get("user_id", "")) for row in messages}
    users.add(str(target.get("user_id", "")))
    related = []
    try:
        from hakimi.memory.memory_store import store
        related = store(str(Path(base).resolve())).related_manual_ids(session, text, users, now=now, limit=3)
    except (OSError, sqlite3.Error):
        pass
    result = {
        "reason": reason,
        "related_ids": related,
        "guidance": "这是你的熟人小本子，想留下的印象和感受可以随手记。",
    }
    if social:
        result["social"] = social
    else:
        result["guidance"] = "想记下这次称呼、更正或约定时，可以用memory.remember保存自己的笔记。"
    return result
