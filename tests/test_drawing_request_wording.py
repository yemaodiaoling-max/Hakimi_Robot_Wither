"""Drawing request wording reaches the QQ tool catalog without live services."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hakimi.models.dsh_tools import execute
from hakimi.models.vertex_session import declarations
from hakimi.prompt.tool_selection import select_names
from hakimi.tools.drawing_intent import TOOL, requested
from hakimi.transport.official_routes import RouteStore
from hakimi.transport.official_transport import OfficialAdapter
from hakimi.transport.onebot_media import format_clean_message


def row(text, mid=11, *, author=5, session='group:123', **fields):
    return {'text': text, 'message_id': mid, 'user_id': author, 'session_key': session,
            'self_id': 99, 'received_at': 1000 + mid, **fields}


def turn(*rows, **fields):
    return {'session_key': rows[-1]['session_key'], 'reply_target_message_id': rows[-1]['message_id'],
            'recent_context_messages': list(rows), 'wake_mode': '即时唤醒(被@/私聊)', **fields}


class DrawingRequestWording(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        settings = patch('hakimi.tools.drawing.public_settings',
                         return_value={'enabled': True, 'has_api_key': True})
        settings.start()
        self.addCleanup(settings.stop)

    def assert_offered(self, payload, expected):
        names = select_names(payload, {TOOL, 'reply.send'}, self.base)
        vertex_tools = {tool['name'] for tool in declarations(names)}
        claim = {'payload': payload, 'token': 'synthetic'}
        listing = execute({'tool': 'tools.list', 'input': {}}, claim, Mock(), self.base)
        dsh_tools = {tool['name'] for tool in listing['result']['tools']}
        self.assertEqual(TOOL in vertex_tools, expected)
        self.assertEqual(TOOL in dsh_tools, expected)

    def test_casual_requests_are_offered(self):
        for phrase in ('帮我出个图', '那你就画一张猫', '我想要一张小猫的水彩插画',
                       '＠哈基米✨Gemini，帮我画一只猫', '哈基米✨Gemini 请帮我出个图'):
            with self.subTest(phrase=phrase):
                self.assert_offered(turn(row(phrase)), True)

    def test_ordinary_mentions_quotes_reading_and_payment_do_not_offer_drawing(self):
        for phrase in ('@其他人，帮我出个图', '我刚才说过，帮我出个图',
                       '他写道：“那你就画一张猫”', '请看看这张小猫插画', '你能画吗',
                       '帮我出个图要付费吗？', '帮我画一张插画多少钱？',
                       '如果要付费，先问我，帮我画一只猫', '等我确认再画，帮我出个图',
                       '不要付费，帮我出个图', '不要画一张猫，只要提示词',
                       '请别联网，帮我出个图', '帮我出个图，算了别画了', '帮我出个图表'):
            with self.subTest(phrase=phrase):
                self.assert_offered(turn(row(phrase)), False)
        self.assert_offered(turn(row('帮我出个图', direct_targets=['66'])), False)
        self.assert_offered(turn(row('帮我出个图', direct_targets=['66', '99'])), True)
        self.assert_offered(turn(row('我同意付费，帮我出个图')), True)
        self.assert_offered(turn(row('帮我出个图'), allow_network=False), False)

    def test_bot_can_draw_another_mentioned_member(self):
        self.assert_offered(turn(row('@哈基米✨Gemini帮我画一张[CQ:at,qq=66]的肖像',
                                     direct_targets=['66'])), True)
        self.assert_offered(turn(row('@哈基米 帮我画一张[CQ:at,qq=66]的肖像',
                                     direct_targets=['99', '66'])), True)
        self.assert_offered(turn(row('[CQ:at,qq=66] 帮我画一张肖像', direct_targets=['66'])), False)

    def test_reference_needs_a_visible_subject_and_active_request(self):
        subject = row('深夜的屋顶站着一只橘猫', 10)
        command = row('把刚才说的画出来')
        self.assertEqual(requested(turn(subject, command)), command)
        self.assert_offered(turn(subject, command), True)
        self.assert_offered(turn(command), False)
        self.assert_offered(turn(row('收到', 10), command), False)
        self.assert_offered(turn(row(subject['text'], 10, author=7), command), False)
        self.assert_offered(turn(row(subject['text'], 10, session='group:456'), command), False)
        self.assert_offered(turn(row(subject['text'], 10, received_at=700), command), False)
        self.assert_offered(turn(subject, command, listening_window={'selected_message_ids': [11]}), False)
        self.assert_offered(turn(row('不要联网，主题是屋顶上的橘猫', 10), command), False)

    def test_an_explicit_visible_quote_can_supply_the_subject(self):
        subject = row('深夜的屋顶站着一只橘猫', 10, author=7)
        self.assert_offered(turn(subject, row('把这条消息画出来', reply_to='10')), True)
        self.assert_offered(turn(subject, row('把这条消息画出来', reply_to='9')), False)
        self.assert_offered(turn(subject, row('看看这条消息', reply_to='10')), False)
        self.assert_offered(turn(row('把这个画出来', image_paths=['/tmp/synthetic.png'])), True)
        self.assert_offered(turn(row('看看这个', image_paths=['/tmp/synthetic.png'])), False)

    def test_reference_cannot_skip_more_recent_cancellation_or_restrictions(self):
        subject = row('深夜的屋顶站着一只橘猫', 8)
        for restriction in ('不画了', '不要联网', '要付费吗？', '等我确认再画'):
            with self.subTest(restriction=restriction):
                correction = row(restriction, 9)
                self.assert_offered(turn(subject, correction, row('把刚才说的画出来')), False)
                self.assert_offered(turn(subject, correction, row('把这条消息画出来', reply_to='8')), False)
                self.assert_offered(turn(subject, correction, row('把这条消息画出来', reply_to='8',
                                                                   image_paths=['/tmp/synthetic.png'])), False)
        self.assert_offered(turn(subject, row('不画了', 9), row('改用湖面上的月亮', 10),
                                 row('把刚才说的画出来')), True)

    def test_merged_turn_authorizes_the_requesting_row_and_honors_cancellation(self):
        subject = row('深夜的屋顶站着一只橘猫', 10)
        command = row('按刚才说的画一张')
        merged = turn(subject, command, merged_followup=True, pending_explicit_question_ids=[10, 11])
        self.assertEqual(requested(merged), command)
        self.assert_offered(merged, True)
        cancellation = row('@哈基米✨Gemini，不画了', 12)
        self.assert_offered(turn(subject, command, cancellation, merged_followup=True,
                                 pending_explicit_question_ids=[10, 11, 12]), False)
        self.assert_offered(turn(subject, command, cancellation, reply_target_message_id=11), False)

    def test_official_group_mention_and_private_event_use_numeric_aliases(self):
        store = RouteStore(self.base / 'state/official_routes.sqlite3', persistent=True)
        self.addCleanup(store.close)
        store.set('group_routes', {'TEST_GROUP': {'openid': 'TEST_GROUP', 'local_id': '123', 'active': True}})
        adapter = OfficialAdapter(self.base, {'allow_private_chat': True}, Mock(), store)
        events = ('GROUP_AT_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE')
        for index, event_type in enumerate(events):
            translated = adapter.translate(event_type, {
                'id': f'SYNTHETIC-{index}', 'group_openid': 'TEST_GROUP',
                'author': {'member_openid': 'TEST_AUTHOR', 'user_openid': 'TEST_AUTHOR'},
                'timestamp': datetime.now(timezone.utc).isoformat(), 'content': '帮我出个图',
            })
            with self.assertRaises(StopIteration) as done:
                translated.send(None)
            event = done.exception.value
            session = f"group:{event['group_id']}" if 'group_id' in event else f"private:{event['user_id']}"
            text = format_clean_message(event['raw_message'], str(event['self_id']), event['message_id'], {},
                                        post=Mock(), cache_image=Mock(), register_image=Mock(),
                                        normalize_cards=lambda raw: raw)
            self.assertEqual(len(str(event['message_id'])), 19)
            self.assert_offered(turn(row(text, event['message_id'], author=event['user_id'],
                                         session=session, self_id=event['self_id'])), True)
