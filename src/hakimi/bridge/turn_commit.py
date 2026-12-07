"""TurnCoordinator mixin: idempotent reply commit to the outbox and turn completion."""

import json
import os
import re
import sqlite3
import time
import uuid

from hakimi.chat.reply_format import MAX_REPLY_SEGMENTS, MAX_SEGMENT_CHARS
from hakimi.chat import user_reply_quota
from hakimi.core.runtime_io import read_json_cached
from hakimi.models.provider_health import ProviderHealth
from hakimi.bridge.turn_schema import _AUDIT_OUTCOMES, CoordinatorError
from hakimi.bridge.turn_sources import _reply_sources


class TurnCommitMixin:
    """Reply submission, outbox intent reconciliation and completion bookkeeping."""

    def _append_bytes(self, data):
        with self.outbox_path.open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def _finish(self, state, outcome, reply_id=None, *, committed=False):
        outcome = outcome if isinstance(outcome, str) and outcome in _AUDIT_OUTCOMES else "other"
        state.update(status="completed", outcome=outcome, completed_at=self.clock())
        if reply_id:
            state["reply_id"] = reply_id
        if committed and outcome == "replied":
            # Save the quota entry atomically with the completion/audit state.
            self._record_group_reply(state)
        state.pop("reply_intent", None)
        state.pop('selected_mention', None)
        try:
            self._queue_turn_event(state)
        except Exception:
            pass  # Audit preparation must not turn a committed reply into a retry.
        self._save(state)
        self._flush_turn_events(state)
        payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
        # Internal reflection is not a real user turn; it must not mark the
        # primary provider healthy/failed or poison future fallback decisions.
        if (state.get("provider") == "gemini" and outcome in {"replied", "no_reply"}
                and not payload.get("internal_review")):
            try:ProviderHealth(self.base_dir,self.clock).primary_completed()
            except (OSError,sqlite3.Error):pass

    def enable_post_reply(self, token):
        """Opt the current owner into bounded work after its one reply."""
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token) or state.get("reply_id"):
                return False
            state["post_reply_enabled"] = True
            self._save(state)
            return True

    def _reply_committed(self, state, reply_id):
        record = state.get('reply_intent', {}).get('record', {})
        payload = state['payload']
        from hakimi.web.web_sources import commit as commit_web_sources
        commit_web_sources(self.base_dir, record)
        sources = _reply_sources(payload)
        if sources:
            # Under the shared coordinator lock, after the outbox append. A
            # silent, failed or still-rendering turn cannot consume an input.
            history = state.get('answered_sources', [])
            state['answered_sources'] = [key for key in history if key not in sources][-256:] + sorted(sources)
            visible = set()
            if str(payload.get('wake_mode', '')).startswith('即时唤醒'):
                visible = {f"{payload['session_key']}/{r.get('message_id')}" for r in payload.get('recent_context_messages', [])
                           if r.get('user_id') != 'SELF' and r.get('session_key', payload['session_key']) == payload['session_key']}
            for lane in self.lane_ids():
                if lane == self.lane_id:
                    continue
                other = self.for_lane(lane)
                pending = other._poll_hint()
                if (pending.get('status') not in ('queued', 'primary_active', 'fallback_active')
                        or pending.get('reply_id') or pending.get('reply_intent')):
                    continue
                old = pending['payload']
                old_sources = _reply_sources(old)
                background = old.get('wake_mode') in ('被@后监听窗口', '相关话题续聊', '上下文积累判断')
                if old_sources and (old_sources <= sources or
                        (background and old_sources <= visible and pending['created_at'] <= state['created_at'])):
                    other._finish(other._read(), 'superseded')
        if not user_reply_quota.is_private_session(record.get('session_key') or state.get('payload', {}).get('session_key')):
            user = record.get('reply_user_id') or user_reply_quota.recipient(state.get('payload', {}), record.get('reply_target_id'))
            state[user_reply_quota.HISTORY_KEY] = user_reply_quota.record(
                state.get(user_reply_quota.HISTORY_KEY, []), user, state.get('trigger_id'), self.clock())
        if not state.get("post_reply_enabled"):
            self._finish(state, "replied", reply_id, committed=True)
            return
        state.update(reply_id=reply_id, reply_committed_at=self.clock(), outcome="replied")
        state.pop("reply_intent", None)
        self._record_group_reply(state)
        self._save(state)

    def _reconcile(self, state):
        """Recover a commit intent before accepting any new owner or turn.

        The offset plus canonical bytes distinguish a missing append from a
        partially written record. Unexpected bytes are never removed.
        """
        intent = state.get("reply_intent")
        if not intent:
            return
        raw = self._record_bytes(intent["record"])
        offset = intent["start_offset"]
        size = self.outbox_path.stat().st_size if self.outbox_path.exists() else 0
        if size < offset:
            raise CoordinatorError("outbox shrank during a reply commit; manual review required")
        tail = b""
        if size > offset:
            with self.outbox_path.open("rb") as stream:
                stream.seek(offset)
                tail = stream.read()
        if tail.startswith(raw):
            self._reply_committed(state, intent["record"]["reply_id"])
            return
        if len(tail) < len(raw) and raw.startswith(tail):
            self._append_bytes(raw[len(tail):])
            self._reply_committed(state, intent["record"]["reply_id"])
            return
        # Another (older) writer may have appended complete records first.
        # Reconcile our ID before considering another append at the new EOF.
        if tail and not tail.endswith(b"\n"):
            raise CoordinatorError("outbox commit conflicts with a partial external record")
        for line in tail.splitlines():
            try:
                record = json.loads(line.decode("utf-8"))
            except (UnicodeError, ValueError) as exc:
                raise CoordinatorError("outbox commit conflicts with malformed external data") from exc
            if not isinstance(record, dict):
                raise CoordinatorError("outbox commit conflicts with a non-object record")
            if record.get("reply_id") == intent["record"]["reply_id"]:
                if record != intent["record"]:
                    raise CoordinatorError("conflicting reply ID requires manual review")
                self._reply_committed(state, record["reply_id"])
                return
        intent["start_offset"] = size
        self._save(state)
        self._append_bytes(raw)
        self._reply_committed(state, intent["record"]["reply_id"])

    def complete(self, token, outcome="no_reply"):
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token):
                return False
            self._finish(state, "replied" if state.get("reply_id") else str(outcome)[:80])
            return True

    def submit_reply(self, token, segments, provider, files=None, reply_to=None, rendered_math=False, interaction=None, *, mention_user=None, generated_drawing=False):
        from hakimi.chat.interaction_policy import blocked_outgoing_topic
        if isinstance(segments,list) and all(isinstance(text,str) for text in segments) and blocked_outgoing_topic(''.join(segments)):
            return {'accepted':False,'reason':'ignored_topic'}
        if (not isinstance(segments, list) or (not rendered_math and len(segments) > MAX_REPLY_SEGMENTS)
                or (not segments and not files)
                or any(not isinstance(text, str) or not text.strip() or len(text) > MAX_SEGMENT_CHARS for text in segments)):
            return {"accepted": False, "reason": "invalid_segments"}
        from hakimi.chat.mention_segments import attach_recipient, leading_local_id, UNRESOLVED
        typed_uid = leading_local_id(segments)
        typed_member = False
        if typed_uid and mention_user is None:
            state = self.snapshot()
            if self._matches(state, token, provider) and state['payload'].get('session_key', '').startswith('group:'):
                from hakimi.chat.member_mentions import known_local_member
                typed_member = known_local_member(self.base_dir, state['payload'], typed_uid)
        if not files and not (rendered_math or generated_drawing):
            state=self.snapshot()
            if self._matches(state,token,provider) and not state.get('reply_id'):
                from hakimi.features.diary_store import requested_export,submit_export
                spec=requested_export(state['payload'],self.base_dir)
                if spec is not None:
                    return submit_export(self,token,provider,spec,self.base_dir,segments[:1])
        with self._locked():
            # Finish any interrupted peer append before deciding which source
            # is still ours. All lanes use this same lock and outbox.
            for lane in self.lane_ids():
                if lane != self.lane_id:
                    peer = self.for_lane(lane)
                    if peer._poll_hint().get('reply_intent'):
                        peer._load_ready()
            state = self._load_ready()
            if not self._matches(state, token, provider):
                if self._provider(provider)=="gemini":
                    try:ProviderHealth(self.base_dir,self.clock).late_reply(token)
                    except (OSError,sqlite3.Error):pass
                return {"accepted": False, "reason": "stale_owner"}
            if state.get("reply_id"):
                return {"accepted": False, "reason": "already_replied", "reply_id": state["reply_id"]}
            payload = state["payload"]
            if isinstance(payload, dict) and payload.get("internal_review"):
                # Defence in depth: no QQ outbox record may ever be created for
                # an internal reflection, even if a tool guard regresses.
                return {"accepted": False, "reason": "internal_review_no_output"}
            session_key = payload.get("session_key", "")
            if not isinstance(session_key, str) or not re.fullmatch(r"(?:group|private):[1-9]\d*", session_key):
                return {"accepted": False, "reason": "invalid_session"}
            pending = state.get('selected_mention') or {}
            uid = mention_user or (pending.get('uid') if pending.get('owner') == token and not generated_drawing else None)
            if typed_uid and session_key.startswith('group:'):
                if (uid and uid != typed_uid) or (not uid and not typed_member):
                    return {'accepted': False, 'reason': UNRESOLVED}
                uid = typed_uid
            if uid:
                if not session_key.startswith('group:') or not isinstance(uid, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', uid):
                    return {'accepted': False, 'reason': 'invalid_mention_target'}
                try:
                    segments = attach_recipient(segments, uid)
                except ValueError as exc:
                    return {'accepted': False, 'reason': str(exc)}
            wait = self._user_reply_wait(state, reply_to=reply_to)
            if wait:
                self._finish(state, 'no_reply')
                return {'accepted': False, 'reason': user_reply_quota.LIMIT_REASON, 'retry_after': wait}
            outbox_size = self.outbox_path.stat().st_size if self.outbox_path.exists() else 0
            if outbox_size:
                with self.outbox_path.open("rb") as stream:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        return {"accepted": False, "reason": "outbox_incomplete_record"}
            if files:
                from hakimi.chat.file_delivery import stage
                if not isinstance(files, list) or (not rendered_math and len(segments)+len(files) > MAX_REPLY_SEGMENTS):
                    return {"accepted": False, "reason": "too_many_segments"}
                try:
                    segments = segments+stage(files, payload, self.base_dir)
                except (ValueError, OSError) as exc:
                    return {"accepted": False, "reason": "file_error: "+str(exc)[:180]}
            from hakimi.chat.reply_format import limit_group_reply
            segments = limit_group_reply(segments, session_key, read_json_cached(self.base_dir / 'config.json', {}))
            if not segments:
                return {"accepted": False, "reason": "empty_group_reply"}
            from hakimi.chat.bot_registry import target as bot_target,cooling,shape
            bot=bot_target(self.base_dir,payload,segments,reply_to)
            if bot:
                if cooling(self.base_dir,bot,self.clock()):return {'accepted':False,'reason':'bot_cooldown'}
                segments=shape(segments,bot)
                if not segments:return {'accepted':False,'reason':'bot_text_reply'}
            now = self.clock()
            reply_id = uuid.uuid4().hex
            record = {"reply_id": reply_id, "trigger_id": state["trigger_id"], "created_at": now,
                      "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                      "session_key": session_key, "segments": list(segments), "provider": state["provider"],
                      "wake_mode": payload.get("wake_mode", ""), "conversation_lane": self.lane_id,
                      "is_proactive": bool(payload.get("is_proactive", payload.get("wake_mode") == "冷场主动抛话题"))}
            from hakimi.models.model_trial_state import state as trial_state, read as trial_read, root as trial_root
            trial=trial_state(self.base_dir)
            if trial.get('phase') in {'active','completed'}:
                route=trial_read(trial_root(self.base_dir)/'state/vertex_route.json')
                record['model']=route.get('model','gemini-4-hydrogen') if provider=='gemini' else 'dsh'
                record['model_trial_id']=trial.get('id')
            if rendered_math:record['rendered_math']=True
            target = str(payload.get('reply_target_message_id', ''))
            if reply_to is not None:
                from hakimi.core.context_window import select_context
                visible, _ = select_context(payload)
                explicit = str(reply_to)
                if any(str(row.get('message_id', '')) == explicit
                       and row.get('session_key', session_key) == session_key for row in visible):
                    target = explicit
            if not record['is_proactive'] and re.fullmatch(r'-?\d{1,20}', target):
                record['reply_target_id'] = target
            if not record['is_proactive']:
                from hakimi.chat.interaction_policy import annotation
                try:record['interaction']=annotation(payload,interaction,self.base_dir,target)
                except ValueError as exc:return {'accepted':False,'reason':str(exc)}
            if bot:record['interaction']={'user_id':bot,'kind':'ai','bot_target':bot}
            user = user_reply_quota.recipient(payload, reply_to)
            if user:
                record['reply_user_id'] = user
            state["reply_intent"] = {"record": record, "start_offset": outbox_size}
            self._save(state)
            self._reconcile(state)
            return {"accepted": True, "reason": "queued", "reply_id": reply_id, "trigger_id": state["trigger_id"]}
