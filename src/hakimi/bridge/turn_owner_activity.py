"""TurnCoordinator mixin: token-checked updates from the worker that owns a turn."""

import json
import re


class TurnOwnerActivityMixin:
    """Owner matching, dispatch marking, progress/tool leases, mentions and failures."""

    @staticmethod
    def _provider(provider):
        if not isinstance(provider, str):
            return None
        return {"primary": "gemini", "fallback": "dsh"}.get(provider, provider)

    def _matches(self, state, token, provider=None, enforce_deadline=True):
        if state["status"] not in {"primary_active", "fallback_active"}:
            return False
        if not token or token != state.get("owner_token"):
            return False
        if provider is not None and self._provider(provider) != state.get("provider"):
            return False
        if state.get("failure"):
            return False
        return not enforce_deadline or self.clock() < state["deadline"]

    def mark_dispatched(self, token):
        """Close the merge window just before the first main-model request is sent.

        Returns False when the owner no longer holds the turn (for example a
        newer message from the same author replaced it); the caller must not
        send anything then.
        """
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token):
                return False
            if state.pop('dispatch_pending', None):
                state['model_dispatched_at'] = self.clock()
                self._save(state)
            return True

    def check_token(self, token, provider=None):
        with self._locked():
            return self._matches(self._load_ready(), token, provider)

    def drawing_deadline(self, token, provider, seconds):
        """Let an admitted fallback draw finish within the original turn lifetime."""
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, provider) or state.get('reply_id'):
                return None
            if state['status'] == 'fallback_active':
                until = min(self.clock() + seconds, state['expires_at'], self._original_expiry(state))
                if until > state['deadline']:
                    state['deadline'] = until
                    self._save(state)
            return state['deadline']

    def select_mention(self, token, provider, uid):
        """Keep the tool's resolved recipient across model rounds and CLI processes."""
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, provider):
                return {'accepted': False, 'reason': 'stale_owner'}
            if state.get('reply_id'):
                return {'accepted': False, 'reason': 'already_replied'}
            if not state['payload'].get('session_key', '').startswith('group:'):
                return {'accepted': False, 'reason': 'group_mention_only'}
            if uid is None:
                state.pop('selected_mention', None)
            elif isinstance(uid, str) and re.fullmatch(r'[1-9][0-9]{0,19}', uid):
                state['selected_mention'] = {'owner': token, 'uid': uid}
            else:
                return {'accepted': False, 'reason': 'invalid_mention_target'}
            self._save(state)
            return {'accepted': True}

    def tool_activity(self, token, name=None, timeout=None):
        """Start/end a real synchronous tool call; never a periodic heartbeat."""
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, 'gemini'):
                return False
            now = self.clock()
            if name is None:
                state.pop('primary_tool', None)
            else:
                until = state['deadline'] if timeout is None else min(state['deadline'], now + self._positive(timeout))
                state['primary_tool'] = {'name': str(name)[:80], 'started_at': now, 'deadline': until}
            state['primary_last_progress_at'] = now
            state['primary_idle_deadline'] = min(now + state['primary_policy']['idle_seconds'], state['deadline'])
            state.pop('takeover_suspected_at', None)
            self._save(state)
            return True

    def renew_carbon_wait(self, token, end, *, rolling=False, hard_expires_at=None):
        from hakimi.chat.turn_lanes import active_context_path
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, 'gemini'):
                return False
            now = self.clock()
            state.setdefault('original_expires_at', self._original_expiry(state))
            cap = state.get('carbon_hard_expires_at')
            if hard_expires_at is not None:
                limit = self._safe_epoch(hard_expires_at)
                if limit is None:
                    return False
                limit = min(limit, state['original_expires_at'], state['expires_at'])
                cap = limit if cap is None else min(limit, cap)
                state['carbon_hard_expires_at'] = cap
                state['expires_at'] = cap
                state['deadline'] = min(state['deadline'], cap)
                if now >= cap:
                    self._finish(state, 'expired')
                    return False
            if end is not None and now >= end:
                if hard_expires_at is not None:
                    self._save(state)
                return False
            until = end if rolling and end is not None else now + 120
            if end is not None:
                until = min(until, end)
            if cap is not None:
                until = min(until, cap)
            else:
                state['expires_at'] = max(state['expires_at'], until + self.fallback_timeout_seconds)
            state['carbon_wait_until'] = until
            state['deadline'] = until
            self._save(state)
            path = active_context_path(self.base_dir)
            if path.exists():
                context = json.loads(path.read_text())
                if context.get('owner_token') == token:
                    context.update(issued_at=now, expires_at=min(until, now + 600))
                    temp = path.with_suffix('.carbon.tmp')
                    temp.write_text(json.dumps(context, ensure_ascii=False))
                    temp.replace(path)
            return True

    def record_progress(self, token, *, wait_seconds=0):
        """Only genuine, token-authorized worker activity may renew the idle timer.

        Never call this from a background keepalive. It cannot renew the hard
        deadline, revive a failed task, or take ownership back from fallback.
        """
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, "gemini"):
                return False
            now = self.clock()
            if wait_seconds or now - state.get("primary_last_progress_at", state["claimed_at"]) >= 10 or state.get("takeover_suspected_at") is not None:
                policy = state.get("primary_policy")
                if policy:
                    state["primary_last_progress_at"] = now
                    state["primary_idle_deadline"] = min(now + max(policy["idle_seconds"], wait_seconds), state["deadline"])
                    state.pop("takeover_suspected_at", None)
                    self._save(state)
            return True

    def report_failure(self, token, reason):
        reason = str(reason).strip()[:160]
        if not reason:
            raise ValueError("a failure reason is required")
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, enforce_deadline=False):
                return False
            if state.get("reply_id"):
                self._finish(state, "replied")
                return True
            payload = state.get("payload") if isinstance(state.get("payload"), dict) else {}
            if payload.get("internal_review"):
                # A failed reflection completes silently and immediately; it is
                # neither a user reply nor evidence that the primary is down.
                self._finish(state, "no_reply")
                return True
            from hakimi.chat.message_lifecycle import record
            record(self.base_dir,payload,'generation_error',trigger_id=state.get('trigger_id'),reason=reason)
            state["failure"] = {"provider": state["provider"], "reason": reason, "at": self.clock()}
            if state["status"] == "fallback_active":
                self._finish(state, "fallback_failed")
            else:
                self._save(state)
            return True
