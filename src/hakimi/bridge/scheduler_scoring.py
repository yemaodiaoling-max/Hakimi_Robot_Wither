"""ConversationScheduler mixin: relevance, pressure and readiness scoring of pending rows."""

import math

from hakimi.bridge.scheduler_features import actor, decay, similarity
from hakimi.bridge.scheduler_state import Decision


class SchedulerScoringMixin:
    """Scores a session's pending rows into a Decision; dialogue turn budget."""

    def _pressures(self, state, now):
        return (decay(state.calls, now-state.at, 300), decay(state.replies, now-state.at, 240),
                decay(state.skips, now-state.at, 600), decay(self.global_calls, now-self.global_at, 600))

    def _relation(self, row, state):
        if len(row) > 8 and row[8]:
            return 0.0, "addressed_other"
        if row[7] in state.own_ids:
            return .98, "explicit_reference"
        if not state.last_reply:
            return 0.0, "none"
        gap = max(0, row[0]-state.last_reply)
        lexical = max(similarity(row[3], state.anchor), similarity(row[3], state.source)) * math.exp(-gap/300)
        contextual = 0.0
        basis = "lexical" if lexical else "none"
        # Context cues estimate an omitted subject. They need an actual prior
        # sent reply and conversational proximity; messages during generation
        # cannot implicitly be replying to an answer they have not yet seen.
        if row[0] >= state.last_reply:
            audience = 1.0 if actor(row[1]) in state.reply_users else .45
            people = {uid for at, uid in state.human_times if state.last_reply <= at <= row[0]}
            continuity = 1/(1+max(0, len(people)-1)/3)
            cue = len(row) > 9 and row[9]
            is_topic_change = len(row) > 10 and row[10]
            if row[6] and not row[3] and audience == 1:
                contextual = .38*continuity*math.exp(-gap/80)
                basis = "image_followup" if contextual > lexical else basis
            elif audience == 1.0 and not is_topic_change:
                # Same user speaking again in warm window without changing topic:
                # Intrinsically valid human follow-up turn, no whitelist needed!
                base_strength = 0.78 if cue else 0.65
                contextual = base_strength * continuity * math.exp(-gap / (150 if cue else 90))
                basis = "contextual_followup" if contextual > lexical else basis
            elif cue:
                contextual = .78*audience*continuity*math.exp(-gap/180)
                basis = "contextual_followup" if contextual > lexical else basis
        memory=0.0
        if len(row)>12 and not row[10] and state.memory_source:
            shared=set(row[12]) & state.memory_source
            documents=sum(node.startswith('d') for node in shared)
            entities=sum(node.startswith('e') for node in shared)
            memory=(.58 if documents else .32 if entities>=2 else .12 if entities else 0)*math.exp(-gap/300)
        if memory>max(lexical,contextual):
            return memory,'memory_bridge'
        return max(lexical, contextual), basis

    def _score_rows(self, session, cfg, now, pending, *, listening=False, reviewed=False):
        state = self.group(session)
        profile = cfg.get("bot_profile", {})
        kind, gid = session.split(":", 1)
        if not pending:
            return Decision("silent", False, 0, 30)

        # The last few *new* messages determine whether the conversation is still
        # related; old relevant messages cannot justify joining a changed topic.
        actionable = [row for row in pending if row[3] or row[6] or row[7] in state.own_ids
                      or (len(row)>9 and row[9])
                      or (state.last_reply and actor(row[1]) in state.reply_users and row[0] >= state.last_reply
                          and not (len(row)>11 and row[11]) and not (len(row)>10 and row[10]))]
        if not actionable:
            return Decision("silent", False, 0, 30)
        # Plain acknowledgements do not push a still-pending question out of
        # scope. A substantive new topic still overrides an older related one.
        tail = actionable[-12:] if listening else actionable[-4:]
        decay_per_message = .8 if listening else .2
        relations = [(value*decay_per_message**index, basis) for index, row in enumerate(reversed(tail))
                     for value, basis in [self._relation(row, state)]]
        relevant, basis = max(relations, default=(0.0, "none"))
        if listening and reviewed:
            relevant = .65 + .35*relevant  # DSH already established the conversational connection.
        reference = tail[-1][7] in state.own_ids
        topic = set().union(*(row[3] for row in tail))
        meaningful = len(actionable)
        if not meaningful and not reference:
            return Decision("silent", False, 0, 30)
        recent = [(at, uid) for at, uid in state.human_times if 0 <= now-at <= 180]
        flow = sum(math.exp(-(now-at)/60) for at, _ in recent)
        activity = flow / (flow + 5)
        question = float(any(row[4] and not (len(row)>8 and row[8]) for row in tail))
        repetition = similarity(topic, state.offered)
        novelty = 1 - repetition
        calls, replies, skips, global_calls = self._pressures(state, now)
        settings = cfg.get("conversation_scheduler", {})
        turns = self.dialogue_turns(state, now, settings)
        continuing = listening or relevant >= .22
        if continuing:
            # Her own recent replies are what *created* this conversation, so they
            # must not be counted as "too chatty" the way unsolicited batches are.
            # Back-off for a dialogue comes from (a) skips, (b) a per-dialogue turn
            # budget, not from raw reply count. Listening windows stay fixed at 45s.
            pressure = .65*skips + .12*global_calls + .22*max(0, turns-1)
            if listening and reviewed:
                pressure *= .35
            if turns >= self.max_turns(settings):
                return Decision("continuation", False, 0, 30, relevant, 0.0, pressure, basis)
        else:
            # Busy groups must not exhaust a quiet group's first chance to join.
            shared = .23*global_calls/(1+global_calls/4)
            shared *= .25+.75*min(1, calls+replies)
            pressure = (.40*calls + .75*replies + .65*skips + shared) * (1-.85*relevant)
        study = gid in {str(v) for v in cfg.get("participation_policy", {}).get("study_groups", [])}
        low = gid in {str(v) for v in profile.get("low_frequency_groups", [])} or gid not in {str(v) for v in profile.get("random_peek_groups", [])}
        sensitivity = settings.get("busy_group_sensitivity", {}).get(gid, 1.0)
        sensitivity = float(sensitivity) if type(sensitivity) in (float, int) and math.isfinite(sensitivity) else 1.0
        sensitivity = max(.5, min(3, sensitivity))
        other_share = sum(bool(len(row)>8 and row[8]) for row in tail)/len(tail)
        intrusion = .35 + activity*sensitivity*(1-.75*relevant) + pressure + (.24 if low and not study else 0) + .9*other_share
        opportunity = .55 + .6*question + .5*novelty + .28*math.log1p(meaningful) + 1.35*relevant
        social = {}
        if self.path is not None:
            from hakimi.social.social_behavior import behavior_for
            social = behavior_for(self.path.parent.parent, tail[-1][1], session, now=now, config=cfg)
            opportunity *= social['initiative_multiplier']
            closeness = social.get('closeness')
            if type(closeness) in (int, float) and math.isfinite(closeness):
                intrusion *= 1 + .8*(1-max(0, min(100, closeness))/100)**2
        score = opportunity-intrusion
        if self.path is not None:
            from hakimi.social.social_behavior import group_initiative_score
            score = group_initiative_score(session, score, social)
        # More busy human conversation lengthens unsolicited batching; clear
        # continuation accelerates it. Repeated calls/replies slow it smoothly.
        target = (45 + 125*activity*sensitivity + 75*pressure) / (1 + 4*relevant + .65*question + .35*math.log1p(meaningful))
        if study:
            target *= .85
        if continuing:
            # Warm, related follow-ups should reach the model before ordinary
            # chatter buries them. Scores/turn budgets still decide eligibility.
            warmth = math.exp(-max(0, now-state.last_reply)/180)
            target *= (1 + .5*max(0, turns-1)) / (1 + 6*relevant*warmth)
        target = max(8, min(360, target))  # bounded freshness/transport envelope
        age = now-state.pending_since
        wait = max(0, target-age)
        # Insufficient value does not become permission simply by waiting.
        if listening:
            wait = 0  # The fixed collection window already supplied the wait.
        ready = score >= .45 and wait <= 0
        if score < .45:
            wait = 30.0
        return Decision("listening" if listening else "continuation" if relevant >= .22 else "batch", ready, score, wait,
                        relevant, activity, pressure, basis)

    @staticmethod
    def _setting(settings, name, default, low, high):
        value = settings.get(name, default)
        if type(value) not in (int, float) or not math.isfinite(value):
            return default
        return max(low, min(high, value))

    def dialogue_turns(self, state, now, settings=None):
        """How many of her replies belong to the dialogue that is still 'warm'."""
        window = self._setting(settings or {}, "dialogue_window_seconds", 240, 30, 900)
        return int(state.turns) if state.listen_round or (state.turn_at and 0 <= now-state.turn_at <= window) else 0

    def max_turns(self, settings=None):
        return int(self._setting(settings or {}, "continuation_max_turns", 4, 1, 12))
