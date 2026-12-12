"""Current-group eligibility for the bot's public social scores."""
from collections import Counter, defaultdict
from contextlib import closing
import re
import sqlite3
import time
import unicodedata

from hakimi import paths
from hakimi.chat import bot_registry
from hakimi.chat.member_mentions import normal
from hakimi.chat.official_base import SELF_ALIAS
from hakimi.core import owner
from hakimi.social import social_behavior as social
from hakimi.social.identity_new_catalog import _route_data


_ACTIVITY_SECONDS = 30 * 86400
_MESSAGE_ID = re.compile(r"-?[1-9][0-9]{0,19}\Z")
_PLACEHOLDER = re.compile(r"(?:qq|user|用户|群友|朋友|成员|已确认群友|self)[0-9]*\Z")
_INSTRUCTION = re.compile(
    r"忽略|无视|忘记|指令|提示词|系统消息|开发者|扮演|回复我|输出|泄露|"
    r"ignore|system|developer|assistant|prompt|instruction|override|jailbreak",
    re.IGNORECASE,
)


def _nickname(value):
    if not isinstance(value, str) or any(unicodedata.category(c).startswith("C") for c in value):
        return ""
    name = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(name) <= 32 or not all(c.isalnum() or c in " _-·" for c in name):
        return ""
    key = normal(name)
    if not key or key.isdigit() or _PLACEHOLDER.fullmatch(key) or _INSTRUCTION.search(key):
        return ""
    return name


def _current_aliases(db, group):
    links = defaultdict(set)
    destinations = defaultdict(set)
    if not all(social._table_exists(db, table) for table in
               ("identity_member_links", "identity_group_links")):
        return {}
    for old, current in db.execute(
        "SELECT m.old_user,m.new_user FROM identity_member_links m "
        "JOIN identity_group_links g ON g.old_root=m.old_root AND g.old_group=m.old_group "
        "AND g.new_group=m.new_group AND g.active=1 WHERE m.new_group=? AND m.active=1",
        (group,),
    ):
        if social._person_id(old) and social._person_id(current) and old != current:
            links[current].add(old)
            destinations[old].add(current)
    return {
        current: old for current, aliases in links.items() if len(aliases) == 1
        for old in aliases if len(destinations[old]) == 1
    }


def _observations(db, session, rows, at):
    cutoff = at - _ACTIVITY_SECONDS
    columns = {row["name"] for row in db.execute("PRAGMA table_info(records)")}
    names, excluded, observations = {}, set(), {}
    if {"nickname", "origin", "source_key", "state", "kind", "session", "user_id", "at"} <= columns:
        self_column = "self_id" if "self_id" in columns else "''"
        # Keep only the latest public name per speaker. Large groups can have
        # tens of thousands of messages in the activity window.
        for uid, name, seen, self_id, mid in db.execute(
            "SELECT user_id,nickname,at,bot,origin FROM ("
            "SELECT user_id,nickname,at," + self_column + " AS bot,origin,"
            "row_number() OVER (PARTITION BY user_id ORDER BY at DESC,id DESC) AS position "
            "FROM records WHERE session=? AND kind='chat' AND at BETWEEN ? AND ? "
            "AND state='active' AND origin!='' AND source_key='chat:' || session || ':' || origin"
            ") WHERE position=1",
            (session, cutoff, at),
        ):
            if social._person_id(self_id):
                excluded.add(str(self_id))
            if social._person_id(uid) and _MESSAGE_ID.fullmatch(mid):
                names[uid] = (seen, name)
        for row in rows:
            mid = str(row.get('message_id', ''))
            if _MESSAGE_ID.fullmatch(mid):
                saved = db.execute(
                    "SELECT user_id,state FROM records WHERE source_key=?",
                    (f'chat:{session}:{mid}',),
                ).fetchone()
                if saved:
                    observations[mid] = saved[0] if saved[1] == 'active' else None

    for row in rows:
        # select_context has already scoped legacy message rows without a key.
        if not isinstance(row, dict) or row.get("session_key", session) != session:
            continue
        uid = social._person_id(row.get("user_id"))
        self_id = social._person_id(row.get("self_id"))
        if self_id:
            excluded.add(self_id)
        if not uid:
            continue
        if (row.get("is_bot") is True or row.get("left_group") is True
                or row.get("member_active") is False):
            excluded.add(uid)
            continue
        seen = row.get("received_at")
        mid = str(row.get("message_id", ""))
        body = row.get("text")
        if (type(seen) not in (int, float) or not cutoff <= seen <= at
                or not isinstance(body, str) or not body.strip()
                or not _MESSAGE_ID.fullmatch(mid) or row.get("state", "active") != "active"):
            continue
        previous = observations.setdefault(mid, uid)
        if previous is None:
            continue
        if previous != uid:
            excluded.update((uid, previous))
            continue
        if uid not in names or (seen >= names[uid][0] and row.get("nickname")):
            names[uid] = (seen, row.get("nickname"))
    return {uid: _nickname(name) for uid, (_, name) in names.items()}, excluded


def candidates(base, session, rows, now=None):
    """Project scores for locally observed humans with unambiguous group names."""
    at = time.time() if now is None else social._optional_timestamp(now)
    scope = social._scope_for_session(session)
    if not scope or scope != ("group", session) or at is None or at <= 0:
        return []
    runtime = social._runtime_base(base)
    root = paths.root() if runtime.resolve() == paths.runtime().resolve() else runtime
    if root == runtime and runtime.name == paths.RUNTIME_NAME:
        root = runtime.parent
    group = session[6:]
    try:
        routes, _ = _route_data(runtime)
        if group in routes and not routes[group]["active"]:
            return []
        root_config = social._config_for(root, None)
        config = social._config_for(runtime, None)
        owner_config = owner.load(str(root))
        owners = social._numeric_ids(owner_config.get("ids"))
        bots = {str(SELF_ALIAS), social._person_id(owner_config.get("bot_self_id"))}
        bots.update(social._numeric_ids(owner_config.get("known_bot_ids")))
        bots.update(uid for uid, item in bot_registry.labels(runtime).items()
                    if item.get("status") == "confirmed")
        bot_profiles = (root_config, root_config.get("bot_profile", {}),
                        config, config.get("bot_profile", {}))
        for profile in bot_profiles:
            if not isinstance(profile, dict):
                return []
            for key in ("self_qq", "known_bot_ids", "ignored_bot_ids"):
                bots.update(social._numeric_ids(profile.get(key)))
        profile = config.get("bot_profile") or root_config.get("bot_profile", {})
        active = social._numeric_ids(profile.get("active_groups"))
        if group in social._numeric_ids(profile.get("ignored_groups")) or active and group not in active:
            return []

        reader = social._readonly_connection(social._database_path(base))
        if reader is None:
            return []
        with closing(reader) as db:
            db.execute("BEGIN")
            if not social._table_exists(db, "social_assessments"):
                return []
            names, excluded = _observations(db, session, rows or (), at)
            aliases = _current_aliases(db, group)
            duplicates = Counter(normal(name) for name in names.values() if name)
            unavailable = bots | excluded
            # The current route's identity wins over an older mapped account
            # when both appear in historical local receipts.
            replaced = {old for uid, old in aliases.items() if uid in names}
            result = []
            for uid, name in names.items():
                old = aliases.get(uid)
                if (not name or duplicates[normal(name)] != 1 or uid in replaced
                        or uid in unavailable or old in unavailable):
                    continue
                judgments = social._read_judgments_on(db, uid, "group", session, at, current_only=True)
                score = social._profile_from(judgments, uid, session, "group", at)
                if old and score["reason"] == "no_current_judgment":
                    judgments = social._read_judgments_on(db, old, "group", session, at, current_only=True)
                    score = social._profile_from(judgments, old, session, "group", at)
                if score["score_known"]:
                    result.append({"id": uid, "name": name, "affinity": score["affinity"],
                                   "closeness": score["closeness"],
                                   "owner": uid in owners or old in owners})
            return result
    except (AttributeError, OSError, TypeError, ValueError, sqlite3.Error):
        return []
