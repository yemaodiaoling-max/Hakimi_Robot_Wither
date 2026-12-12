"""Exercise group preference selection through both real request renderers."""
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hakimi.models.fallback_prompt import fallback_prompt
from hakimi.prompt.preference import apply_preference
from hakimi.prompt.prompt_budget import estimate_tokens
from hakimi.prompt.prompt_context import render_vertex_prompt
from hakimi.prompt.speaker_voice import voice_continuity
from hakimi.social.group_preference import preference
from tests.test_group_candidates import GROUP, NOW, _chat, _database, _score


def turn(*dialogue):
    rows = [dict(message_id=str(100 + i), session_key=GROUP, self_id='900',
                 user_id=uid, received_at=NOW-10+i, text=text)
            for i, (uid, text) in enumerate(dialogue)]
    return dict(session_key=GROUP, recent_context_messages=rows,
                reply_target_message_id=rows[-1]['message_id'])


class PreferenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.pool = [
            dict(id='11', name='阿甲', affinity=96, closeness=20, owner=True),
            dict(id='22', name='阿乙', affinity=85, closeness=86, owner=False),
            dict(id='33', name='阿丙', affinity=60, closeness=98, owner=False),
        ]
        mock = patch('hakimi.social.group_preference.candidates', return_value=self.pool)
        self.query = mock.start()
        self.addCleanup(mock.stop)

    def feel(self, text, *previous, **kwargs):
        data = turn(*previous, ('33', text))
        rows = data['recent_context_messages']
        rows[-1].update(kwargs)
        return preference(data, rows, rows[-1], self.base, NOW)

    def test_metrics_and_private_comparison(self):
        self.assertEqual(self.feel('这个群里你最喜欢谁'), {'偏心': '阿甲'})
        self.assertEqual(self.feel('你跟谁最熟？'), {'最熟': '阿丙'})
        self.assertEqual(self.feel('你最喜欢跟谁聊天'), {'最爱聊': '阿乙'})
        self.assertEqual(self.feel('我和阿乙你更喜欢谁'), {'偏心': '阿乙'})
        self.assertEqual(self.feel('我和她你更喜欢谁', ('22', 'fixture'), reply_to='100'), {'偏心': '阿乙'})
        self.assertEqual(self.feel('[CQ:at,qq=900] 我和@22你更喜欢谁'), {'偏心': '阿乙'})
        self.assertEqual(self.feel('我和外人你更喜欢谁'), {'比较': '对象未确认'})

    def test_scoped_followups(self):
        question = ('33', '你最喜欢谁')
        self.assertEqual(self.feel('那第二喜欢谁', question, ('SELF', '阿甲呀')), {'其次': '阿乙'})
        self.assertEqual(self.feel('除了主人呢', question), {'偏心': '阿乙'})
        self.assertEqual(self.feel('第二名呢', question, ('33', '除了主人呢')), {'其次': '阿丙'})
        self.assertIsNotNone(self.feel('那我呢', question))
        self.assertIsNone(self.feel('那我呢', ('22', question[1])))
        self.assertIsNone(self.feel('那我呢', question, ('33', '天气怎样')))
        self.assertIsNone(self.feel('那我呢', question, received_at=NOW+300))

    def test_near_ties_and_decisive_changes(self):
        self.pool[1]['affinity'] = 97
        self.assertEqual(set(self.feel('你最喜欢谁')['难分']), {'阿甲','阿乙'})
        earlier = (('33', '你最喜欢谁'), ('SELF', '阿甲吧'))
        self.assertEqual(self.feel('你最喜欢谁', *earlier), {'偏心': '阿甲'})
        self.pool[0]['affinity'] = 75
        self.assertEqual(self.feel('你最喜欢谁', *earlier), {'偏心': '阿乙'})
        self.pool.clear()
        self.assertEqual(self.feel('你最喜欢谁'), {'比较': '了解不足'})

    def test_no_lookup_for_irrelevant_turns_or_unanchored_followups(self):
        for text in ('你更喜欢哪本书', '那我呢', '“你最喜欢谁”', '他最喜欢谁'):
            self.assertIsNone(self.feel(text))
        data = turn(('33', '你最喜欢谁'))
        rows = data['recent_context_messages']
        for extra in ({'session_key':'private:33'}, {'is_proactive':True}, {'internal_review':{}}):
            self.assertIsNone(preference(dict(data, **extra), rows, rows[-1], self.base, NOW))
        self.query.assert_not_called()

    def test_empty_budget_preserves_every_field(self):
        data = turn(('33', '你最喜欢谁'))
        rows = data['recent_context_messages']
        context = {'reply_target': {'user_id': '33'}}
        apply_preference(context, data, rows, rows[-1], self.base, NOW)
        self.assertEqual(context, {'reply_target': {'user_id': '33'}})

    def test_newcomer_without_examples_can_still_ask(self):
        data = turn(('55', '这个群里你最喜欢谁'))
        rows = data['recent_context_messages']
        context = {'voice_continuity': voice_continuity('unknown', GROUP, rows, rows[-1])}
        original = json.dumps(context, ensure_ascii=False)
        apply_preference(context, data, rows, rows[-1], self.base, NOW)
        self.assertEqual(context['social_behavior']['本群印象'], {'偏心':'阿甲'})
        self.assertLess(estimate_tokens(json.dumps(context, ensure_ascii=False)), estimate_tokens(original))


class PreferenceWireTests(unittest.TestCase):
    def test_same_or_smaller_in_both_renderers(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base/'style_guide.md').write_text('自然接话。', encoding='utf-8')
            with closing(_database(base)) as db, db:
                for uid, nickname, affinity in [('22', '小梨', 91), ('33', '小莓', 69)]:
                    _chat(db, uid, nickname)
                    _score(db, uid, affinity)
            examples = [dict(context='示例情境', decision='接话', reply='随口聊两句')]*2
            with (patch('hakimi.prompt.turn_context.select_examples', return_value=examples),
                  patch('time.time', return_value=NOW),
                  patch('hakimi.memory.memory_store.store', side_effect=OSError)):
                for render in (render_vertex_prompt, fallback_prompt):
                    for uid, text in [('33', '你最喜欢谁'), ('55', '你最喜欢谁'), ('33', '你好呀')]:
                        with self.subTest(render=render.__name__, uid=uid, text=text):
                            payload = turn((uid, text))
                            with patch('hakimi.prompt.preference.apply_preference'):
                                old = render(payload, base)
                            new = render(payload, base)
                            if text == '你好呀':
                                self.assertEqual(new, old)
                                continue
                            self.assertLessEqual(estimate_tokens(new), estimate_tokens(old))
                            self.assertLessEqual(len(new.encode()), len(old.encode()))
                            wire = json.loads(new.rsplit('\n', 1)[1])
                            self.assertEqual(wire['social_behavior']['本群印象'], {'偏心':'小梨'})
                            self.assertNotIn('affinity', wire['social_behavior'])
                            self.assertNotIn('理由绝密', new)
                            self.assertIn(text, new)
