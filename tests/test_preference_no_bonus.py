"""Group preference questions cannot supply positive relationship evidence."""
import tempfile
import unittest

from hakimi.curation import impression_events
from hakimi.memory.memory_store import MemoryStore
from hakimi.social.social_schema import ensure_schema


class PreferenceNoBonusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = MemoryStore(temporary.name)
        with self.store.db() as db:
            ensure_schema(db)
            db.executescript(impression_events.SCHEMA)

    def message(self, text, at=1000, author='101', targets=('999',)):
        origin = f'message-{at}'
        self.store.observe({'session_key': 'group:1', 'user_id': author, 'text': text,
                            'message_id': origin, 'received_at': at, 'self_id': '999',
                            'direct_targets': list(targets)})
        with self.store.db() as db:
            return db.execute('SELECT * FROM records WHERE origin=?', (origin,)).fetchone()

    def settle(self, row, source='daily', event_type='practical_help', evidence=None):
        job = {'session': row['session'], 'target': row['user_id'], 'record_id': None,
               'original_id': None, 'noted_at': row['at'], 'review_job': row['id'],
               'review_source': source}
        item = {'event_id': row['id'], 'kind': 'relationship', 'directed_to_hakimi': True,
                'event_type': event_type, 'evidence': evidence or row['text'],
                'reason': 'review chose a relationship event'}
        with self.store.db() as db:
            return impression_events.apply(db, job, None, item, row['at'] + 10)

    def test_direct_question_never_increases_scores(self):
        question = self.message('这群里你最喜欢谁？')
        self.assertEqual(self.settle(question, 'window'), 'no_change')
        self.assertEqual(self.settle(question, 'daily'), 'no_change')
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM impression_effects').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM impression_scores').fetchone()[0], 0)
            reason = db.execute('SELECT reason FROM relationship_review_audit ORDER BY id DESC LIMIT 1')
            self.assertEqual(reason.fetchone()[0], 'group_preference_question')

    def test_followup_to_same_authors_question_cannot_increase_scores(self):
        self.message('[CQ:at,qq=999] 这群里你最喜欢谁？')
        self.message('除了主人呢？', at=1010)
        followup = self.message('那我呢？', at=1030)
        self.assertEqual(self.settle(followup, event_type='sustained_companionship'), 'no_change')

    def test_followup_without_same_authors_question_keeps_original_policy(self):
        self.message('这群里你最喜欢谁？', author='102')
        followup = self.message('那我呢？', at=1030)
        self.assertEqual(self.settle(followup), 'applied')

    def test_real_help_in_same_message_is_eligible(self):
        help_text = '我已经把你缺的依赖补好了'
        mixed = self.message(f'这群里你最喜欢谁？{help_text}。')
        self.assertEqual(self.settle(mixed, evidence=help_text), 'applied')

    def test_negative_evidence_retains_original_policy(self):
        question = self.message('这群里你最喜欢谁？')
        self.assertEqual(self.settle(question, event_type='pestering_or_spam'), 'applied')
        with self.store.db() as db:
            self.assertLess(db.execute('SELECT affinity_delta FROM impression_effects').fetchone()[0], 0)
