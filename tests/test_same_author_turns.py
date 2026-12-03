"""One open turn per author: merge before dispatch, hold after, drop re-told replies."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_bridge_followup as bridge_base
from hakimi.bridge.delivery_guard import DeliveryGuard, reply_signature
from hakimi.bridge.turn_coordinator import TurnCoordinator, undispatched


def rows(ids, *, session, user, at=None):
    return [dict(message_id=mid, user_id=user, session_key=session, text=f'Question {mid}',
                 received_at=at if at is not None else 990.0 + int(mid)) for mid in ids]


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1000.0
        self.coordinator = TurnCoordinator(Path(directory.name), clock=lambda: self.now)

    def directed(self, trigger, ids, *, session='group:91', user='12'):
        return dict(trigger_id=trigger, created_at=self.now, session_key=session,
                    wake_mode='即时唤醒(被@/私聊)', reply_target_message_id=ids[-1],
                    pending_explicit_question_ids=ids,
                    recent_context_messages=rows(ids, session=session, user=user))

    def listening(self, trigger, ids, *, session='group:91', user='12'):
        return dict(trigger_id=trigger, created_at=self.now, session_key=session,
                    wake_mode='被@后监听窗口', reply_target_message_id=ids[-1],
                    listening_window={'selected_message_ids': ids},
                    recent_context_messages=rows(ids, session=session, user=user))

    def test_claimed_but_unsent_turn_absorbs_any_message_from_the_same_author(self):
        lane = self.coordinator.for_lane(self.coordinator.publish(self.listening('old', ['1']))['conversation_lane'])
        old = lane.claim_primary('old')['token']
        self.assertTrue(undispatched(lane.snapshot()))
        result = self.coordinator.publish(self.directed('new', ['1', '2']), replace_trigger_id='old')
        self.assertTrue(result['accepted'])
        self.assertFalse(lane.mark_dispatched(old))
        self.assertTrue(lane.was_superseded('old'))
        self.assertEqual(lane.snapshot()['payload']['pending_explicit_question_ids'], ['1', '2'])

    def test_dispatched_turn_is_not_withdrawn_for_an_unrecognised_message(self):
        lane = self.coordinator.for_lane(self.coordinator.publish(self.listening('old', ['1']))['conversation_lane'])
        token = lane.claim_primary('old')['token']
        self.assertTrue(lane.mark_dispatched(token))
        self.assertEqual(lane.snapshot()['model_dispatched_at'], self.now)
        self.assertFalse(undispatched(lane.snapshot()))
        result = self.coordinator.publish(self.directed('new', ['1', '2']), replace_trigger_id='old')
        self.assertEqual(result['reason'], 'replacement_unavailable')
        self.assertTrue(lane.check_token(token))

    def test_other_author_or_proactive_turn_never_merges(self):
        self.coordinator.publish(self.listening('old', ['1']))
        payload = self.directed('new', ['1', '2'])
        payload['recent_context_messages'][-1]['user_id'] = '13'
        self.assertEqual(self.coordinator.publish(payload, replace_trigger_id='old')['reason'],
                         'replacement_unavailable')

    def test_same_author_waits_while_others_still_get_a_lane(self):
        first = self.coordinator.publish(self.directed('a', ['1']))
        lane = self.coordinator.for_lane(first['conversation_lane'])
        token = lane.claim_primary('a')['token']
        lane.mark_dispatched(token)
        self.assertEqual(self.coordinator.publish(self.directed('b', ['2']))['reason'], 'author_busy')
        status = self.coordinator.author_turn('group:91', '12')
        self.assertEqual(status['busy']['trigger_id'], 'a')
        self.assertFalse(status['busy']['undispatched'])
        self.assertTrue(self.coordinator.publish(self.directed('c', ['3'], user='13'))['accepted'])
        self.assertTrue(self.coordinator.publish(self.directed('d', ['4'], session='group:92'))['accepted'])
        self.now += 5
        self.assertTrue(lane.submit_reply(token, ['answer'], 'gemini')['accepted'])
        status = self.coordinator.author_turn('group:91', '12')
        self.assertIsNone(status['busy'])
        self.assertEqual(status['replied_at'], self.now)
        self.assertTrue(self.coordinator.publish(self.directed('b', ['2']))['accepted'])

    def test_fallback_claim_reopens_the_window_until_it_sends(self):
        self.coordinator.publish(self.directed('old', ['1'], session='private:12'))
        primary = self.coordinator.claim_primary('old')
        self.coordinator.mark_dispatched(primary['token'])
        self.coordinator.report_failure(primary['token'], 'model_error')
        fallback = self.coordinator.claim_fallback()
        self.assertTrue(undispatched(self.coordinator.snapshot()))
        self.assertTrue(self.coordinator.mark_dispatched(fallback['token']))
        self.assertFalse(undispatched(self.coordinator.snapshot()))


class NearDuplicateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.now = 1000.0
        self.outbox = self.base / 'state/outbox.jsonl'
        self.outbox.parent.mkdir()
        self.outbox.touch()
        self.guard = DeliveryGuard(self.base / 'state/delivery.json', self.outbox, clock=lambda: self.now)

    def send(self, text, trigger, **extra):
        record = dict(reply_id=trigger + '-r', trigger_id=trigger, session_key='group:7',
                      segments=[text], created_at=self.now, reply_user_id='5')
        record.update(extra)
        with self.outbox.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        message = self.guard.next_message()
        if message is None:
            return self.guard.state['last_event']['status']
        self.guard.begin_attempt()
        self.guard.finish_attempt('success')
        self.now += 20
        return 'delivered'

    def test_second_turn_retelling_the_same_answer_is_dropped(self):
        self.assertEqual(self.send('欧气全点武器池上了，那这波不亏，下次角色池再说吧', 'a'), 'delivered')
        self.assertEqual(self.send('运气全点武器池上了，这波不亏，角色池下次再说', 'b'), 'near_duplicate')

    def test_distinct_short_proactive_or_other_user_replies_still_go_out(self):
        self.assertEqual(self.send('欧气全点武器池上了，那这波不亏，下次角色池再说吧', 'a'), 'delivered')
        self.assertEqual(self.send('第三题先求导，再看端点处的函数值就行', 'b'), 'delivered')
        self.assertEqual(self.send('好的', 'c'), 'delivered')
        self.assertEqual(self.send('欧气全点武器池上了，那这波不亏，下次角色池再说吧!', 'd', is_proactive=True), 'delivered')
        self.assertEqual(self.send('欧气全点武器池上了，那这波不亏，下次角色池再说吧~', 'e', reply_user_id='6'), 'delivered')

    def test_signature_keeps_no_text_and_skips_attachments(self):
        signature = reply_signature(['欧气全点武器池上了'])
        self.assertTrue(all(isinstance(value, int) for value in signature))
        self.assertIsNone(reply_signature(['[CQ:file,name=a.png] 这是你要的图片哦哦哦']))


class BridgeHoldTests(unittest.TestCase):
    def setUp(self):
        # Import-time bridge folders go to a scratch base, whatever an earlier test left in the env.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.enterContext(patch.dict(os.environ, {'HAKIMI_BASE': scratch.name}))
        bridge_base.BridgeFollowupTests.setUp(self)

    module = bridge_base.BridgeFollowupTests.module
    snapshot = bridge_base.BridgeFollowupTests.snapshot
    publish = bridge_base.BridgeFollowupTests.publish
    row = bridge_base.BridgeFollowupTests.row
    enqueue = bridge_base.BridgeFollowupTests.enqueue

    def test_busy_author_is_skipped_without_blocking_other_sessions(self):
        busy = {'busy': {'trigger_id': 'old', 'conversation_lane': '', 'undispatched': False}, 'replied_at': None}
        status = {('group:7', '1'): busy}
        self.coordinator.author_turn = lambda session, author: status.get(
            (session, author), {'busy': None, 'replied_at': None})
        self.coordinator.available_lane = lambda probe: ''
        self.bridge.delivery_in_progress = lambda: False
        held = self.row(1)
        other = self.row(2, uid='9', session='group:8')
        self.bridge.engine.context_windows.update({'group:7': [held], 'group:8': [other]})
        self.enqueue(held)
        self.enqueue(other)
        self.assertEqual([payload['session_key'] for payload, _ in self.published], ['group:8'])
        status[('group:7', '1')] = {'busy': None, 'replied_at': self.now}
        self.bridge.flush_trigger_queue_if_waiting()
        payload, replaces = self.published[-1]
        self.assertEqual((payload['session_key'], replaces), ('group:7', None))
        self.assertTrue(payload['after_own_reply'])

    def test_no_hint_when_the_open_turn_ended_silently(self):
        status = [{'busy': {'trigger_id': 'old', 'conversation_lane': '', 'undispatched': False}, 'replied_at': None}]
        self.coordinator.author_turn = lambda *args: status[0]
        self.coordinator.available_lane = lambda probe: ''
        self.bridge.delivery_in_progress = lambda: False
        held = self.row(1)
        self.bridge.engine.context_windows['group:7'] = [held]
        self.enqueue(held)
        self.assertEqual(self.published, [])
        status[0] = {'busy': None, 'replied_at': None}
        self.bridge.flush_trigger_queue_if_waiting()
        self.assertNotIn('after_own_reply', self.published[-1][0])

    def test_waits_for_delivery_of_the_reply_it_follows(self):
        self.coordinator.author_turn = lambda *args: {'busy': None, 'replied_at': self.bridge.time.time() - 1}
        self.coordinator.available_lane = lambda probe: ''
        pending = [True]
        self.bridge.delivery_in_progress = lambda: pending[0]
        held = self.row(1)
        self.bridge.engine.context_windows['group:7'] = [held]
        self.enqueue(held)
        self.assertEqual(self.published, [])
        pending[0] = False
        self.bridge.flush_trigger_queue_if_waiting()
        self.assertTrue(self.published[-1][0]['after_own_reply'])

    def test_listening_turn_not_yet_sent_absorbs_a_new_mention(self):
        self.enterContext(patch.dict(sys.modules, self.real_modules))
        self.cfg["topic_bias"] = {}
        coordinator = TurnCoordinator(self.bridge.BASE_DIR)
        self.bridge.coordinator_for = lambda *args: coordinator
        old = self.row(1)
        coordinator.publish({'session_key': 'group:7', 'wake_mode': '被@后监听窗口', 'trigger_id': 'old',
                             'reply_target_message_id': '1', 'conversation_lane': '',
                             'listening_window': {'selected_message_ids': ['1']},
                             'recent_context_messages': [old]})
        coordinator.claim_primary('old')
        prior = self.bridge.undispatched_author_turn('group:7', '1', self.cfg)
        self.assertEqual(prior['trigger_id'], 'old')
        self.assertIsNone(self.bridge.undispatched_author_turn('group:7', '9', self.cfg))
        new = self.row(2, self.now + .5)
        self.bridge.engine.context_windows['group:7'] = [old, new]
        self.enqueue(new, prior)
        state = coordinator.snapshot()
        self.assertNotEqual(state['trigger_id'], 'old')
        self.assertEqual(state['payload']['pending_explicit_question_ids'], ['1', '2'])
        self.assertTrue(coordinator.was_superseded('old'))


if __name__ == '__main__':
    unittest.main()
