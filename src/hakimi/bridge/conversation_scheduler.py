"""Local, bounded turn-taking model. No network, LLM, or tools are called here.

Mentions, batched participation and related follow-ups share one decision model.
Delays and participation pressure are continuous; transport safety is separate.
Small decaying statistics, hashed topic features and a short own-reply excerpt
survive restart; human messages stay in the existing inbox.

This module keeps intake (observe), the per-session decision and the choice
between sessions. Lexical features are in scheduler_features, value types and
the checkpoint in scheduler_state, scoring in scheduler_scoring and turn/listening
lifecycle updates in scheduler_lifecycle; moved names are re-exported here.
"""
import hashlib
import json
import math
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from pathlib import Path

# Split-out parts of the scheduler. Moved names are re-exported (and some imports
# above are kept unused) so existing `conversation_scheduler.<name>` references still work.
from hakimi.bridge.scheduler_features import (QUESTION, FOLLOWUP, TOPIC_CHANGE,  # noqa: F401 (re-exported)
                                              plain_text, features, similarity, actor, decay)
from hakimi.bridge.scheduler_state import (MAX_SESSIONS, MAX_STATE_BYTES, SESSION,  # noqa: F401 (re-exported)
                                           GroupState, Decision, SchedulerCheckpointMixin)
from hakimi.bridge.scheduler_scoring import SchedulerScoringMixin
from hakimi.bridge.scheduler_lifecycle import SchedulerLifecycleMixin


def enabled(cfg):
    return cfg.get("conversation_scheduler", {}).get("enabled") is True


class ConversationScheduler(SchedulerScoringMixin, SchedulerLifecycleMixin, SchedulerCheckpointMixin):
    def __init__(self):
        self.groups = OrderedDict()
        self.global_calls = 0.0
        self.global_at = 0.0
        self.last_outcome = ""
        self.completed_outcomes = deque(maxlen=128)
        self.offer_sources = OrderedDict()
        self.path = None
        self.healthy = True
        self.audit_seen = {}
        self.on_window_closed = None

    def group(self, session):
        if not SESSION.fullmatch(session):
            raise ValueError("invalid scheduler session")
        if session not in self.groups:
            if len(self.groups) >= MAX_SESSIONS:
                # Do not evict an accumulating group just because another is noisy.
                cold = next((key for key, state in self.groups.items() if not state.pending), None)
                if cold is None:
                    raise ValueError("scheduler session capacity")
                self.groups.pop(cold)
            self.groups[session] = GroupState()
        self.groups.move_to_end(session)
        return self.groups[session]

    def observe(self, session, text, user_id, message_id, at, *, mentioned=False, image=False, reply_to=None, addressed_other=False, memory_nodes=()):
        state = self.group(session)
        if any(row[2] == str(message_id) for row in state.pending):
            return
        if not state.pending:
            state.pending_since = at
        plain = plain_text(text)
        is_topic_change = bool(TOPIC_CHANGE.search(plain))
        is_pure_ack = bool(re.fullmatch(r"\s*(?:好的|好哒|收到|谢谢|谢谢你|嗯+|哈哈+|喵|ok|lol)[！!。 .]*", plain))
        followup = (bool(FOLLOWUP.search(plain)) or bool(re.search(r"(?:吗|嘛|吧|么|捏)[?？!！]*\Z", plain))) and not is_topic_change
        state.pending.append((at, str(user_id), str(message_id), features(text),
                              bool(QUESTION.search(plain)), bool(mentioned), bool(image), str(reply_to or ""),
                              bool(addressed_other), bool(followup), bool(is_topic_change), bool(is_pure_ack), tuple(memory_nodes)[:6]))
        state.human_times.append((at, str(user_id)))

    def decide(self, session, cfg, now):
        state = self.group(session)
        profile = cfg.get("bot_profile", {})
        kind, gid = session.split(":", 1)
        if ((kind == "group" and (gid in {str(v) for v in profile.get("ignored_groups", [])}
                or (profile.get("active_groups") and gid not in {str(v) for v in profile["active_groups"]})))
                or (kind == "private" and not profile.get("allow_private_chat", True))):
            return Decision("silent", False, 0, 30)
        from hakimi.chat.bot_registry import labels
        bots=labels(self.path.parent.parent) if self.path else {}
        cooled={uid for uid,row in bots.items() if row['status']=='confirmed' and row['cooldown']>now}
        pending = [row for row in state.pending if 0 <= now-row[0] <= 600 and str(row[1]) not in cooled]
        if kind == "private":
            if pending:
                return Decision("mention", True, 5, 0, basis="explicit_mention")
            return Decision("silent", False, 0, 30)
        if any(row[5] for row in pending) and cfg.get("lurker_schedule", {}).get("instant_wake_on_at_or_private", True):
            delay = self._setting(
                cfg.get("conversation_scheduler", {}), "mention_buffer_seconds", 1, 0, 1)
            first = min(row[0] for row in pending if row[5])
            wait = max(0, first+delay-now)
            return Decision("mention", not wait, 5, wait,
                            basis="collecting_mention" if wait else "explicit_mention")
        if (not self.healthy or not cfg.get("lurker_schedule", {}).get("enable_random_window_peek", True)
                or not cfg.get("participation_policy", {}).get("enabled", True)):
            return Decision("silent", False, 0, 30)
        if state.cooldown_until > now:
            return Decision("silent", False, 0, state.cooldown_until-now, basis="dialogue_cooldown")
        if state.listen_round:
            if state.listen_delivery_pending or not state.listen_due:
                return Decision("listening", False, 0, 5, basis="awaiting_reply_delivery")
            # Eligibility for one NEW batch, not permission to call the reply model.
            # Once frozen, new arrivals cannot slide the cutoff or restart DSH.
            if state.listen_cutoff:
                return Decision("listening", True, 0, 0, basis="awaiting_refinement")
            if now >= state.listen_due and state.listen_next_check > state.listen_due:
                self.consume(session, through=state.listen_due)
                self.stop_listening(session)
                return Decision("silent", False, 0, 30, basis="window_finished")
            arrivals = [(row[0], not row[11] and bool(row[3] or row[4] or row[6] or row[9]))
                        for row in pending if state.listen_started < row[0] <= state.listen_due]
            for row in state.window_messages:
                at = float(row.get('received_at', 0))
                if (str(row.get('user_id')) in cooled or row.get('user_id') == 'SELF'
                        or not state.listen_started < at <= state.listen_due):continue
                text = plain_text(row.get('text', ''))
                ack = bool(re.fullmatch(r"\s*(?:好的|好哒|收到|谢谢|谢谢你|嗯+|哈哈+|喵|ok|lol)[！!。 .]*", text))
                arrivals.append((at, bool(row.get('image_paths') or text and not ack)))
            if not any(meaningful for _, meaningful in arrivals):
                if now >= state.listen_due:
                    self.consume(session, through=state.listen_due)
                    self.stop_listening(session)
                    return Decision("silent", False, 0, 30, basis="empty_window")
                return Decision("listening", False, 0, state.listen_due-now, basis="collecting_window")
            latest = max(at for at, _ in arrivals)
            # Quiet allows an early first batch; continuous traffic gets a 15s check.
            # Later batches need fresh input and are spaced from the last DSH start.
            collect_until = min(state.listen_due, state.listen_next_check or
                                min(state.last_reply+15, max(state.last_reply+6, latest+3)))
            if now < collect_until:
                return Decision("listening", False, 0, collect_until-now, basis="collecting_window")
            state.listen_cutoff = min(now, state.listen_due)
            self.save()
            return Decision("listening", True, 0, 0, basis="ready_for_refinement")
        return self._score_rows(session, cfg, now, pending)

    def score_window_messages(self, session, cfg, now, messages, *, reviewed_message_ids=()):
        """Recheck only model-selected window inputs; background supplies no value."""
        state = self.group(session)
        if state.cooldown_until > now:
            return Decision("listening", False, 0, state.cooldown_until-now, basis="dialogue_cooldown")
        converter = ConversationScheduler()
        for item in messages:
            at = float(item.get("received_at", 0))
            if (item.get("user_id") == "SELF" or not state.listen_started < at <= (state.listen_cutoff or state.listen_due)):
                continue
            targets = item.get("direct_targets", ())
            if not isinstance(targets, (list, tuple, set)):
                targets = ()
            converter.observe(session, item.get("text", ""), item.get("user_id", ""),
                              item.get("message_id", ""), at,
                              image=bool(item.get("image_paths") or item.get("image")),
                              reply_to=item.get("reply_to_message_id", item.get("reply_to")),
                              addressed_other=bool(item.get("addressed_other") or
                                  (targets and
                                   str(cfg.get("bot_profile", {}).get("self_qq", "")) not in
                                   {str(value) for value in targets})))
        rows = list(converter.group(session).pending)
        reviewed_ids = set(reviewed_message_ids)
        decision = self._score_rows(session, cfg, now, rows, listening=True,
                                    reviewed=any(str(row[2]) in reviewed_ids for row in rows))
        if decision.mode == 'silent':
            decision = replace(decision, basis='review_outside_window' if messages and not rows else 'review_not_actionable')
        return decision

    def choose(self, cfg, now, *, exclude=()):
        candidates = []
        collecting = False
        for session in list(self.groups):
            if session in exclude:
                continue
            decision = self.decide(session, cfg, now)
            collecting |= decision.mode == "mention" and not decision.ready
            if decision.ready:
                state = self.groups[session]
                fairness = min(.4, max(0, now-state.last_offer)/9000) if state.last_offer else .4
                priority = 2 if decision.mode == "mention" else 1 if decision.mode == "listening" else 0
                candidates.append((priority, decision.score+fairness, -state.last_offer, session, decision))
        if collecting:
            candidates = [row for row in candidates if row[0] == 2]
        return max(candidates, default=(None, None, None, None, None))[-2:]

    def audit_decision(self, session, decision, now, phase="receipt", *, selection_counts=None):
        """Bounded diagnostic metadata, never chat bodies, user IDs or tokens."""
        if self.path is None:
            return
        state = self.group(session)
        if not state.pending:
            return
        message_id = state.pending[-1][2][:30]
        signature = (message_id, decision.mode, decision.ready, decision.basis, phase, int(decision.wait/15))
        previous = self.audit_seen.get(session, (None, 0))
        if (signature == previous[0] and now-previous[1] < 60
                or now-previous[1] < 10 and phase != "refined_selection" and not (decision.ready and phase == "selection")):
            return
        self.audit_seen[session] = (signature, now)
        gate = "busy" if phase == "busy" else ("ready" if decision.ready else (
            "no_actionable_input" if decision.mode == "silent" else "waiting_window" if decision.basis == "collecting_window" else "waiting_batch" if decision.score >= .45 else "insufficient_value"))
        row = {"version": 1, "at": now, "session_key": session, "last_message_id": message_id,
               **decision.metadata(), "phase": phase, "gate": gate, "wait_seconds": round(decision.wait, 2)}
        if selection_counts is not None:
            row['selection_counts'] = selection_counts
        try:
            path = self.path.parent / "conversation_decisions.jsonl"
            if path.is_symlink() or path.resolve() != path.absolute():
                return
            if path.exists() and path.stat().st_size > 512*1024:
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size-256*1024))
                    kept = stream.read(256*1024).partition(b"\n")[2]
                temporary = path.with_suffix(".rotate.tmp")
                if temporary.is_symlink():
                    return
                temporary.write_bytes(b"\n".join(kept.splitlines()[-1000:])+b"\n")
                from hakimi.core.runtime_io import atomic_replace
                atomic_replace(temporary,path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=True, separators=(",", ":"))+"\n")
        except (OSError, ValueError):
            pass  # Diagnostics cannot block or retry a conversation turn.

