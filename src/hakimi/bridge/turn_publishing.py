"""TurnCoordinator mixin: admitting a new turn into a lane, or replacing a queued one."""

import json
import math
import uuid

from hakimi.chat.group_reply_quota import GROUP_REPLY_HISTORY
from hakimi.chat import user_reply_quota
from hakimi.bridge.turn_schema import INTERNAL_REVIEW_TTL_SECONDS
from hakimi.bridge.turn_sources import (_reply_sources, _is_followup, undispatched,
                                        author_of, _same_author_merge)


class TurnPublishingMixin:
    """Lane selection, duplicate/answered-source checks and the queued checkpoint."""

    def available_lane(self, payload):
        from hakimi.chat.turn_lanes import ACTIVE, explicit_at
        preferred = payload.get('conversation_lane', '')
        if preferred not in self.lane_ids():return None
        states = {lane: self.for_lane(lane)._poll_hint() for lane in self.lane_ids()}
        if explicit_at(payload):
            return next((lane for lane in self.lane_ids() if states[lane].get('status') not in ACTIVE), None)
        if str(payload.get('wake_mode', '')) in ('被@后监听窗口', '相关话题续聊'):
            # Continuations reuse the lane assigned to their preceding reply.
            if states[preferred].get('status') not in ACTIVE:
                return preferred
            return None
        return '' if not any(state.get('status') in ACTIVE for state in states.values()) else None

    def publish(self, payload, *, replace_trigger_id=None):
        if not isinstance(payload, dict):raise ValueError('turn payload must be an object')
        if replace_trigger_id is not None:
            return self._replace_active(payload, replace_trigger_id)
        lane = self.available_lane(payload)
        if lane is None:return {'accepted': False, 'reason': 'busy', 'status': 'busy'}
        target = self.for_lane(lane)
        result = target._publish_current(dict(payload, conversation_lane=lane))
        if result.get('accepted'):result['conversation_lane'] = lane
        return result

    def _replace_active(self, payload, replace_trigger_id):
        from hakimi.chat.turn_lanes import ACTIVE

        rejected = {'accepted': False, 'reason': 'replacement_unavailable'}
        payload = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        if not isinstance(replace_trigger_id, str) or not replace_trigger_id:
            return rejected
        with self._locked():
            # An interrupted submit still owns the commit. Recover peer intents
            # before deciding whether this turn can give up its sources.
            for lane in self.lane_ids():
                peer = self.for_lane(lane)
                if peer._read().get('reply_intent'):
                    peer._load_ready()
            for lane in self.lane_ids():
                target = self.for_lane(lane)
                state = target._read()
                if state.get('trigger_id') != replace_trigger_id:
                    continue
                if (state['status'] not in ACTIVE or state.get('reply_id') or state.get('reply_intent')
                        or self.clock() >= min(state['expires_at'], target._original_expiry(state),
                                               state.get('deadline', state['expires_at']))):
                    return rejected
                old = state['payload']
                payload['conversation_lane'] = lane
                old_sources, sources = _reply_sources(old), _reply_sources(payload)
                # A dispatched request is only withdrawn for a recognised
                # follow-up; before dispatch the same author's message always merges.
                if not (_is_followup(old, payload, old_sources, sources)
                        or (undispatched(state) and _same_author_merge(old, payload, old_sources, sources))):
                    return rejected
                result = target._publish_locked(payload, state, replacing=True)
                if result.get('accepted'):
                    result.update(conversation_lane=lane, replaced_trigger_id=replace_trigger_id)
                return result
        return rejected

    def _publish_current(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("turn payload must be an object")
        payload = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        with self._locked():
            state = self._load_ready()
            if state["status"] not in {"idle", "completed"}:
                return {"accepted": False, "status": state["status"], "reason": "busy", "trigger_id": state["trigger_id"]}
            return self._publish_locked(payload, state)

    def _publish_locked(self, payload, state, *, replacing=False):
        supplied_id = payload.get("trigger_id")
        trigger_id = str(supplied_id or uuid.uuid4().hex)
        recent = state.get("recent_trigger_ids", [])
        replacement_ids = state.get('replacement_trigger_ids', [])
        sources = _reply_sources(payload)
        siblings = ([self.for_lane(lane) for lane in self.lane_ids() if lane != self.lane_id]
                    if supplied_id or sources else [])
        if supplied_id and (
            trigger_id == state.get('trigger_id') or trigger_id in recent or trigger_id in replacement_ids
            or any(trigger_id in (peer._read() if replacing else peer._poll_hint()).get(
                'replacement_trigger_ids', []) for peer in siblings)
        ):
            return {"accepted": False, "status": state["status"], "reason": "duplicate_trigger", "trigger_id": trigger_id}
        if sources:
            answered = set(state.get('answered_sources', []))
            for peer in siblings:
                prior = peer._read() if replacing else peer._poll_hint()
                if prior.get('reply_intent'):
                    prior = peer._load_ready()
                answered.update(prior.get('answered_sources', []))
                prior_sources = _reply_sources(prior.get('payload', {}))
                if prior.get('reply_id'):
                    answered.update(prior_sources)
                elif (prior.get('status') in ('queued', 'primary_active', 'fallback_active')
                      and (sources & prior_sources if replacing else sources <= prior_sources)):
                    return {'accepted': False, 'reason': 'busy'}
            if not replacing and state.get('reply_id'):
                answered.update(_reply_sources(state.get('payload', {})))
            author = None if replacing else author_of(payload)
            if author:
                # One open turn per author and session: a parallel lane would
                # answer the same request again without seeing the first reply.
                for peer in siblings:
                    prior = peer._poll_hint()
                    old = prior.get('payload') if isinstance(prior.get('payload'), dict) else {}
                    if (prior.get('status') in ('queued', 'primary_active', 'fallback_active')
                            and not prior.get('reply_id')
                            and old.get('session_key') == payload.get('session_key')
                            and author_of(old) == author):
                        return {'accepted': False, 'reason': 'author_busy'}
            if replacing and sources & answered:
                return {'accepted': False, 'reason': 'source_already_answered'}
            if sources <= answered:
                from hakimi.chat.message_lifecycle import record
                record(self.base_dir, payload, 'cancelled', reason='source_already_answered')
                return {'accepted': False, 'reason': 'source_already_answered'}
        now = self.clock()
        created_at = payload.get("created_at", now)
        if (not isinstance(created_at, (int, float)) or isinstance(created_at, bool)
                or not math.isfinite(created_at)):
            raise ValueError("created_at must be a finite epoch timestamp")
        created_at = min(created_at, now)
        internal_review = isinstance(payload.get("internal_review"), dict)
        ttl_seconds = min(self.ttl_seconds, INTERNAL_REVIEW_TTL_SECONDS) if internal_review else self.ttl_seconds
        expires_at = created_at + ttl_seconds
        if replacing:
            expires_at = min(expires_at, self._original_expiry(state), state['expires_at'])
            if now >= state.get('deadline', expires_at):
                return {'accepted': False, 'reason': 'replacement_unavailable'}
        if now >= expires_at:
            return {"accepted": False, "status": "expired", "reason": "expired", "trigger_id": trigger_id}
        wait = self._user_reply_wait(state, payload)
        if wait:
            from hakimi.chat.message_lifecycle import record
            record(self.base_dir,payload,'cancelled',reason='user_reply_limit',retry_after=wait)
            return {'accepted': False, 'status': state['status'],
                    'reason': user_reply_quota.LIMIT_REASON, 'retry_after': wait,
                    'trigger_id': trigger_id}
        payload.update(trigger_id=trigger_id, created_at=created_at)
        policy = self._primary_timing()
        if replacing:
            now = self.clock()
            if now >= min(expires_at, state.get('deadline', expires_at)):
                return {'accepted': False, 'reason': 'replacement_unavailable'}
            superseded = dict(state, outcome='superseded', completed_at=now)
            self._queue_turn_event(superseded)
            pending_events = superseded.get('pending_turn_events', [])
            replacement_ids = (replacement_ids + [trigger_id])[-1000:]
        else:
            pending_events = state.get("pending_turn_events", [])
        group_history = self.group_quota.prune(
            state.get(GROUP_REPLY_HISTORY, []), now)
        state = {"version": 1, "status": "queued", "trigger_id": trigger_id, "payload": payload,
                 "created_at": created_at, "ready_at": now, "expires_at": expires_at,
                 "original_expires_at": expires_at,
                 "primary_grace_deadline": min(now + policy["grace_seconds"], expires_at),
                 "primary_policy": policy,
                 "recent_trigger_ids": (recent + [trigger_id])[-1000:],
                 "replacement_trigger_ids": replacement_ids,
                 "answered_sources": state.get('answered_sources', []),
                 "pending_turn_events": pending_events,
                 GROUP_REPLY_HISTORY: group_history,
                 user_reply_quota.HISTORY_KEY: state.get(user_reply_quota.HISTORY_KEY, [])}
        if replacing:
            # Store cancellation, new owner admission, and trigger ID in one
            # checkpoint. Shared bookkeeping cannot consume an ID if this fails.
            self._save(state, share=False)
            self._flush_turn_events(state, share=False)
        else:
            self._save(state)
        from hakimi.chat.message_lifecycle import record
        record(self.base_dir,payload,'published',trigger_id=trigger_id)
        return {"accepted": True, "status": "queued", "trigger_id": trigger_id}

    def _original_expiry(self, state):
        original = self._safe_epoch(state.get("original_expires_at"))
        if original is not None:
            return original
        # The configured TTL recovers old Carbon rows whose rolling lease
        # already grew. Keep any shorter deadline already saved on the row.
        return min(state["expires_at"], state["created_at"] + self.ttl_seconds)
