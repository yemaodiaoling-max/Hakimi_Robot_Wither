"""TurnCoordinator mixin: rolling group and per-user reply quotas kept in the checkpoint."""

import json
import os

from hakimi.chat.group_reply_quota import GROUP_REPLY_HISTORY, is_group_session
from hakimi.chat import user_reply_quota


class TurnQuotaMixin:
    """Quota history upgrade, pruning, limits and recording."""

    def _ensure_group_history(self, state):
        """Upgrade an old checkpoint once, then keep the durable history pruned."""
        now = self.clock()
        if GROUP_REPLY_HISTORY not in state:
            state[GROUP_REPLY_HISTORY] = self.group_quota.initialize(
                self._read_turn_events_bounded(), state.get("pending_turn_events", []), now)
            self._save(state)
            return
        history = state.get(GROUP_REPLY_HISTORY)
        if not isinstance(history, (list, dict)):
            state[GROUP_REPLY_HISTORY] = self.group_quota.initialize(
                self._read_turn_events_bounded(), state.get("pending_turn_events", []), now)
            self._save(state)
            return
        pruned = self.group_quota.prune(history, now)
        if pruned != history:
            state[GROUP_REPLY_HISTORY] = pruned
            self._save(state)

    def _ensure_user_history(self, state):
        now = self.clock()
        history = state.get(user_reply_quota.HISTORY_KEY)
        if not isinstance(history, list) or any(isinstance(row, dict) and row.get('scope') != 'group' for row in history):
            # Upgrade using bounded existing outbox metadata, never chat contents.
            history = user_reply_quota.prune(history, now)
            private_turns = set()
            try:
                with self.outbox_path.open('rb') as stream:
                    stream.seek(0, os.SEEK_END)
                    start = max(0, stream.tell() - 4*1024*1024)
                    stream.seek(start)
                    raw = stream.read()
                if start:
                    raw = raw.partition(b'\n')[2]
                for line in raw.splitlines():
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            continue
                        interaction = row.get('interaction')
                        user = row.get('reply_user_id') or (interaction.get('user_id') if isinstance(interaction, dict) else None)
                        trigger = row.get('trigger_id')
                        if not isinstance(user, str) or not isinstance(trigger, str):
                            continue
                        if user_reply_quota.is_private_session(row.get('session_key')):
                            private_turns.add((user, trigger))
                            continue
                        history.append({'user_id': user, 'trigger_id': trigger,
                                        'completed_at': row.get('created_at')})
                    except (ValueError, UnicodeError):
                        continue
            except FileNotFoundError:
                pass
            history = [row for row in history if (row.get('user_id'), row.get('trigger_id')) not in private_turns]
        history = user_reply_quota.prune(history, now)
        if history != state.get(user_reply_quota.HISTORY_KEY):
            state[user_reply_quota.HISTORY_KEY] = history
            self._save(state)

    def _user_reply_wait(self, state, payload=None, reply_to=None):
        payload = state.get('payload', {}) if payload is None else payload
        if user_reply_quota.is_private_session(payload.get('session_key')):
            return 0
        user = user_reply_quota.recipient(payload, reply_to)
        anchors = {str(mid) for mid in payload.get('pending_explicit_question_ids', ())}
        if user and anchors:
            from hakimi.core.runtime_io import read_json_cached
            owner = read_json_cached(self.state_dir / 'feeding.json', {}, readonly=True).get('owner_user_id')
            if user == owner and any(str(row.get('message_id')) in anchors and
                                    str(row.get('user_id')) == owner
                                    for row in payload.get('recent_context_messages', ())):
                return 0
        return user_reply_quota.retry_after(state.get(user_reply_quota.HISTORY_KEY, []), user, self.clock())

    def _group_reply_limited(self, state, now=None):
        payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
        if isinstance(payload.get("internal_review"), dict):
            return False
        session = payload.get("session_key")
        if not is_group_session(session):
            return False
        return self.group_quota.at_limit(state.get(GROUP_REPLY_HISTORY, []), session, now)

    def _queued_group_reply_limited(self, state, now=None):
        return state.get("status") == "queued" and self._group_reply_limited(state, now)

    def _record_group_reply(self, state):
        """Add only a committed, non-review Gemini group reply; trigger-idempotent."""
        payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
        if state.get("provider") != "gemini" or state.get("outcome") != "replied":
            return
        if isinstance(payload.get("internal_review"), dict):
            return
        session = payload.get("session_key")
        if not is_group_session(session):
            return
        now = self.clock()
        state[GROUP_REPLY_HISTORY] = self.group_quota.record(
            state.get(GROUP_REPLY_HISTORY, []), session, state.get("trigger_id"),
            state.get("reply_committed_at", state.get("completed_at")), now=now)
