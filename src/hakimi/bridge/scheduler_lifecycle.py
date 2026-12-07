"""ConversationScheduler mixin: turn lifecycle feedback and the post-reply listening window."""

from collections import deque

from hakimi.bridge.scheduler_features import actor, features


class SchedulerLifecycleMixin:
    """Offered/sent/outcome bookkeeping, pending consumption and listening-window state."""

    def consume(self, session, through=None):
        state = self.group(session)
        if through is None:
            state.pending.clear()
        else:
            state.pending = deque((row for row in state.pending if row[0] > through), maxlen=64)
        state.pending_since = state.pending[0][0] if state.pending else 0
        state.window_messages = [] if through is None else [row for row in state.window_messages if row.get("received_at", 0) > through]

    def offered_turn(self, session, now, trigger_id="", messages=None, wake_mode="", memory_nodes=(), reply_author="", conversation_lane=""):
        state = self.group(session)
        calls, replies, skips, global_calls = self._pressures(state, now)
        state.calls, state.replies, state.skips, state.at = calls+1, replies, skips, now
        state.offered = set(sorted(set().union(*(row[3] for row in state.pending)))[:128])
        if trigger_id:
            if messages is None:
                topic = set().union(*(row[3] for row in list(state.pending)[-4:]))
                users = {actor(row[1]) for row in list(state.pending)[-4:]}
            else:
                human = [row for row in messages if row.get("user_id") != "SELF"][-4:]
                topic = set().union(*(features(str(row.get("text", ""))[:1500]) for row in human))
                users = {actor(row.get("user_id", "")) for row in human}
            self.offer_sources[trigger_id] = {"session": session, "features": sorted(topic)[:128], "participants": sorted(users), "wake_mode": wake_mode, "conversation_lane": conversation_lane}
            if messages is not None:
                self.offer_sources[trigger_id]['context_message_ids'] = [str(row['message_id']) for row in messages
                    if row.get('user_id') != 'SELF' and row.get('message_id')][-12:]
                self.offer_sources[trigger_id]['message_ids']=[str(row.get('message_id','')) for row in human][-4:]
                self.offer_sources[trigger_id]['message_authors'] = {str(row.get('message_id', '')): actor(row.get('user_id', ''))
                    for row in messages if row.get('user_id') != 'SELF'}
            if memory_nodes:
                self.offer_sources[trigger_id]['memory_nodes']=list(memory_nodes)[:6]
            while len(self.offer_sources) > 32:
                self.offer_sources.popitem(last=False)
        if messages:
            state.context_high_water = max([state.context_high_water, *[float(row.get("received_at", 0)) for row in messages if row.get("user_id") != "SELF"]])
        if wake_mode != "被@后监听窗口" or not state.first_reply_author:
            state.first_reply_author = actor(reply_author) if reply_author else ""
        state.last_offer = now
        self.global_calls, self.global_at = global_calls+1, now
        if wake_mode.startswith("即时唤醒"):
            self.stop_listening(session, save=False)
        elif wake_mode == "被@后监听窗口":
            state.listen_due = state.listen_cutoff = state.listen_next_check = 0
            state.listen_review_started = False
            state.listen_delivery_pending = False
        state.window_collecting = True
        self.save()

    def reject_window_batch(self, session, through, now):
        """A rejected batch is consumed once; fresh input may use the next slot."""
        state = self.group(session)
        self.consume(session, through=through)
        state.context_high_water = max(state.context_high_water, through)
        state.listen_started = max(state.listen_started, through)
        state.listen_cutoff = 0
        state.listen_review_started = False
        if now >= state.listen_due:
            self.consume(session, through=state.listen_due)
            self.stop_listening(session, save=False)
        self.save()

    def stop_listening(self, session, save=True):
        state = self.group(session)
        if self.on_window_closed is not None and (state.listen_round or state.listen_reply or state.listen_delivery_pending):
            self.on_window_closed(session, state.listen_delivery_pending)
        state.listen_round = state.listen_started = state.listen_due = state.listen_cutoff = state.listen_next_check = 0
        state.listen_review_started = False
        state.listen_reply = ""
        state.listen_source_ids = []
        state.listen_trigger_id = ""
        state.listen_delivery_pending = False
        state.window_collecting = False
        if save:self.save()

    def delivery_finished(self, session, now):
        state = self.group(session)
        if state.listen_delivery_pending:
            state.listen_delivery_pending = False
            if state.listen_round:
                state.last_reply = now
                state.listen_due = now+45
        elif state.listen_round and not state.listen_due:
            self.stop_listening(session, save=False)
        self.save()

    def observe_reply(self, session, now):
        """Extend the cutoff on each confirmed QQ bubble, including the last."""
        state = self.group(session)
        if state.listen_round:
            state.last_reply = now
            state.listen_due = now+45
            self.save()

    def listening_context(self, session, now):
        state = self.group(session)
        cutoff = state.listen_cutoff or state.listen_due or now
        return {"round": int(state.listen_round), "wait_seconds": round(max(0, cutoff-state.last_reply), 2),
                "started_at": state.listen_started, "collected_until": cutoff,
                "new_message_ids": [row[2] for row in state.pending if state.listen_started < row[0] <= cutoff],
                "previous_reply_excerpt": state.listen_reply,
                "casual_length_scale": round(max(.45, 1/(1+.25*state.listen_round)), 2)}

    def sent_reply(self, session, text, now, message_id=None, trigger_id="", cfg=None):
        state = self.group(session)
        calls, replies, skips, _ = self._pressures(state, now)
        state.calls, state.replies, state.skips, state.at = calls, replies+1, skips, now
        window = self._setting({}, "dialogue_window_seconds", 240, 30, 900)
        state.turns = self.dialogue_turns(state, now, (cfg or {}).get("conversation_scheduler", {}))+1
        state.turn_at = now
        state.last_reply, state.anchor = now, features(text)
        source = self.offer_sources.pop(trigger_id, {})
        state.source = set(source.get("features", [])) if source.get("session") == session else set()
        state.memory_source = set(source.get('memory_nodes',[])) if source.get('session')==session else set()
        state.reply_users = set(source.get("participants", [])) if source.get("session") == session else set()
        mode = source.get("wake_mode", "")
        state.reply_lane = source.get("conversation_lane", "")
        settings = (cfg or {}).get("conversation_scheduler", {})
        if session.startswith("group:") and state.turns >= self.max_turns(settings) and state.cooldown_until <= now:
            state.cooldown_until = now + self._setting(settings, "continuation_cooldown_seconds", 240, 30, 3600)
        if session.startswith("group:") and state.cooldown_until <= now:
            state.listen_round = state.listen_round+1 if mode == "被@后监听窗口" else 1
            state.listen_started, state.listen_due = state.context_high_water, 0
            state.listen_cutoff = state.listen_next_check = 0
            state.listen_review_started = False
            state.listen_delivery_pending = True
            state.window_collecting = True
            state.listen_reply = text[:600]
            state.listen_source_ids = list(source.get("context_message_ids", source.get("message_ids", [])))
            state.listen_trigger_id = trigger_id
        else:
            self.stop_listening(session, save=False)
        if message_id is not None:
            state.own_ids.append(str(message_id))
        self.save()

    def outcome(self, snapshot, now):
        trigger = snapshot.get("trigger_id", "")
        if snapshot.get("status") != "completed" or not trigger or trigger == self.last_outcome or trigger in self.completed_outcomes:
            return
        self.last_outcome = trigger
        self.completed_outcomes.append(trigger)
        session = snapshot.get("payload", {}).get("session_key", "")
        source = self.offer_sources.get(trigger, {})
        if source.get("wake_mode") == "被@后监听窗口" and snapshot.get("outcome") != "replied":
            self.stop_listening(session, save=False)
            self.offer_sources.pop(trigger, None)
        if session in self.groups and snapshot.get("outcome") == "no_reply":
            state = self.group(session)
            state.window_collecting = False
            state.window_messages.clear()
            calls, replies, skips, _ = self._pressures(state, now)
            state.calls, state.replies, state.skips, state.at = calls, replies, skips+1, now
        self.save()
