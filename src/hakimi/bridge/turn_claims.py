"""TurnCoordinator mixin: primary (Gemini) and fallback (dsh) ownership claims."""

import sqlite3
import uuid

from hakimi.chat.group_reply_quota import GROUP_HOURLY_LIMIT_REASON, is_group_session
from hakimi.chat import user_reply_quota
from hakimi.models.provider_health import ProviderHealth, availability


class TurnClaimsMixin:
    """Claim deadlines, grace refresh and fallback takeover decisions."""

    def _refresh_queued_grace(self, state, policy):
        ready_at = self._safe_epoch(state.get("ready_at"))
        deadline = state["primary_grace_deadline"]
        expires_at = state["expires_at"]
        if ready_at is None:
            # Older queued records have no publication time. Recover it from
            # their saved grace only when that deadline was not clipped by TTL.
            prior_grace = self._safe_epoch((state.get("primary_policy") or {}).get("grace_seconds"))
            if prior_grace is None or deadline >= expires_at:
                return
            ready_at = deadline - prior_grace
        if state["created_at"] <= ready_at <= self.clock():
            state["ready_at"] = ready_at
            state["primary_grace_deadline"] = min(ready_at + policy["grace_seconds"], expires_at)

    def _claim_result(self, state):
        return {"payload": state["payload"], "token": state["owner_token"], "trigger_id": state["trigger_id"],
                "provider": state["provider"], "deadline": state["deadline"],
                "expires_at": self._original_expiry(state), "takeover_reason": state.get("takeover_reason")}

    def claim_primary(self, trigger_id=None):
        hint = self._poll_hint()
        if hint['status'] != 'queued' and not self._needs_recovery(hint):
            return None
        health = availability(self.base_dir,self.clock)
        if health.get("mode")=="dsh":return None
        with self._locked():
            state = self._load_ready()
            if state["status"] != "queued" or (trigger_id is not None and trigger_id != state["trigger_id"]):
                return None
            now = self.clock()
            health = availability(self.base_dir,self.clock)
            if health.get("mode")=="dsh":return None
            if self._user_reply_wait(state):
                self._finish(state, 'no_reply')
                return None
            if self._group_reply_limited(state, now):return None
            policy = state.get("primary_policy") or self._primary_timing()
            if health.get("mode")=="gemini" or policy.get("availability_epoch")!=health["epoch"]:
                policy = self._primary_timing()
            payload = state.get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("internal_review"), dict):
                # Internal reflection is Gemini-only and never has a fallback
                # request, so its hard deadline must not reserve fallback time.
                hard_deadline = min(now + 180, state["expires_at"])
            else:
                # Preserve the normal fallback reserve. When a late group turn
                # has less than two such windows left, split the remainder from
                # the actual claim so waiting for a social batch cannot use it up.
                expires_at = state["expires_at"]
                remaining = expires_at - now
                if (is_group_session((payload or {}).get("session_key"))
                        and now - state["created_at"] >= policy["grace_seconds"]
                        and remaining < 2 * self.fallback_timeout_seconds):
                    primary_until = now + remaining / 2
                else:
                    primary_until = max(now + 1, expires_at - self.fallback_timeout_seconds)
                hard_deadline = min(now + policy["hard_seconds"], primary_until, expires_at)
            state.pop("takeover_suspected_at", None)
            state.pop("model_dispatched_at", None)
            # Context and prompt preparation still happen before the model
            # request; mark_dispatched closes the same-author merge window.
            state.update(status="primary_active", provider="gemini", owner_token=uuid.uuid4().hex,
                         dispatch_pending=True,
                         claimed_at=now, deadline=hard_deadline, primary_policy=policy,
                         primary_last_progress_at=now,
                         primary_idle_deadline=min(now + policy["idle_seconds"], hard_deadline))
            self._save(state)
            return self._claim_result(state)

    def allow_vertex_reply_wait(self, token):
        """Widen an active Vertex reply once, preserving expiry and fallback time."""
        from hakimi.models.vertex_model import QQ_REPLY_WAIT_FACTOR
        with self._locked():
            state = self._load_ready()
            if not self._matches(state, token, 'gemini'):
                return False
            if state.get('vertex_reply_wait') or state.get('carbon_wait_until'):
                return True
            now = self.clock()
            policy = state['primary_policy']
            policy['idle_seconds'] *= QQ_REPLY_WAIT_FACTOR
            limit = min(state['claimed_at'] + policy['hard_seconds'] * QQ_REPLY_WAIT_FACTOR,
                        state['expires_at'] - self.fallback_timeout_seconds)
            state['deadline'] = max(state['deadline'], limit)
            state['primary_idle_deadline'] = min(state['deadline'], now + policy['idle_seconds'])
            state['vertex_reply_wait'] = QQ_REPLY_WAIT_FACTOR
            self._save(state)
            return True

    def claim_fallback(self, *, private_only=False):
        hint = self._poll_hint()
        if private_only and not user_reply_quota.is_private_session((hint.get('payload') or {}).get('session_key')):
            return None
        # Internal memory reflection is Gemini-only.  A failed/expired review
        # must expire silently; DSH must never turn it into a QQ reply.
        if isinstance(hint.get("payload"), dict) and hint["payload"].get("internal_review"):
            return None
        now = self.clock()
        if hint.get('status') == 'queued' and self._user_reply_wait(hint):
            with self._locked():
                state = self._load_ready()
                if state.get('status') == 'queued' and self._user_reply_wait(state):
                    self._finish(state, 'no_reply')
            return None
        quota_hint = self._queued_group_reply_limited(hint, now)
        health = availability(self.base_dir,self.clock)
        # A group that already used its rolling Gemini replies may switch this
        # queued turn to dsh even under the operator's forced-Gemini mode.
        if health.get("mode")=="gemini" and not quota_hint and not self._needs_recovery(hint):
            return None
        if hint["status"] in {"queued","primary_active"}:
            if hint.get("primary_policy",{}).get("availability_epoch") != health["epoch"]:
                with self._locked():
                    current = self._load_ready()
                    if current["status"] in {"queued","primary_active"}:
                        policy = self._primary_timing()
                        if current["status"] == "queued":
                            self._refresh_queued_grace(current, policy)
                        else:
                            policy['idle_seconds'] *= current.get('vertex_reply_wait', 1)
                            current["primary_idle_deadline"] = min(current.get("primary_last_progress_at",current["claimed_at"])+policy["idle_seconds"],current["deadline"])
                        current["primary_policy"] = policy
                        current.pop("takeover_suspected_at",None)
                        self._save(current)
                    hint = current
        now = self.clock()
        immediate = health.get("mode")=="dsh"
        quota_hint = self._queued_group_reply_limited(hint, now)
        due = (quota_hint
               or (immediate and hint['status'] in {'queued','primary_active'})
               or (hint['status'] == 'queued' and now >= hint.get('primary_grace_deadline', 0))
               or (hint['status'] == 'primary_active' and (hint.get('failure') or now >= min(
                   self._primary_wait_deadline(hint), hint.get('deadline', 0)))))
        if not due and not self._needs_recovery(hint):
            return None
        with self._locked():
            state = self._load_ready()
            if private_only and not user_reply_quota.is_private_session((state.get('payload') or {}).get('session_key')):
                return None
            if isinstance(state.get("payload"), dict) and state["payload"].get("internal_review"):
                return None
            now = self.clock()
            if state.get("reply_id"):
                if state.get("failure") or now >= self._primary_wait_deadline(state):
                    self._finish(state, "replied")
                return None
            if state.get('status') == 'queued' and self._user_reply_wait(state):
                self._finish(state, 'no_reply')
                return None
            # A queued group at its rolling Gemini ceiling is the only reason
            # allowed to bypass forced-Gemini mode.  An active owner is never
            # stolen by this quota path.
            quota_limited = self._queued_group_reply_limited(state, now)
            # Mode changes affect the next owner; an active dsh reply is never stolen.
            health = availability(self.base_dir,self.clock)
            if health.get("mode")=="gemini" and not quota_limited:
                return None
            if quota_limited:
                reason = GROUP_HOURLY_LIMIT_REASON
            elif state["status"] in {"queued","primary_active"} and health.get("mode")=="dsh":
                reason = "operator_mode_dsh"
            elif state["status"] == "primary_active" and state.get("failure"):
                reason = "reported:" + state["failure"]["reason"]
            elif state["status"] == "queued" and now >= state["primary_grace_deadline"]:
                reason = "primary_grace_expired"
            elif state["status"] == "primary_active" and now >= state["deadline"]:
                reason = "primary_hard_timeout" if state.get("primary_policy") else "primary_timeout"
            elif (state["status"] == "primary_active"
                  and now >= self._primary_wait_deadline(state)):
                reason = "primary_stalled"
            else:
                return None
            # A missing claim or stale activity is suspicion, not proof of quota
            # exhaustion. Give the real owner another chance to claim/progress.
            if reason in {"primary_grace_expired", "primary_stalled"}:
                confirmation = state.get("primary_policy", {}).get("confirmation_seconds", self.confirmation_seconds)
                if "takeover_suspected_at" not in state:
                    state["takeover_suspected_at"] = now
                    self._save(state)
                    return None
                if now < state["takeover_suspected_at"] + confirmation:
                    return None
            state.pop("failure", None)
            previous_primary_token = state.get("owner_token") if state.get("provider")=="gemini" else None
            state.pop('selected_mention', None)
            state.pop('model_dispatched_at', None)
            state.update(status="fallback_active", provider="dsh", owner_token=uuid.uuid4().hex,
                         dispatch_pending=True,
                         claimed_at=now, takeover_reason=reason,
                         deadline=min(now + self.fallback_timeout_seconds, state["expires_at"]))
            self._save(state)
            if reason != GROUP_HOURLY_LIMIT_REASON:
                try:
                    ProviderHealth(self.base_dir,self.clock).takeover(state["trigger_id"],previous_primary_token,state["payload"].get("session_key"))
                except (OSError,sqlite3.Error):
                    pass
            return self._claim_result(state)

    @staticmethod
    def _primary_wait_deadline(state):
        tool = state.get('primary_tool') or {}
        return min(state.get('deadline', 0), max(state.get('primary_idle_deadline', state.get('deadline', 0)), tool.get('deadline', 0), state.get('carbon_wait_until', 0)))
