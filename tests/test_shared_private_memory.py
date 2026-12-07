import sqlite3
import unittest
from hakimi.memory.store_retrieval import StoreRetrievalMixin
from hakimi.social.social_fields import _find_prior_impression


class SharedPrivateMemoryTests(unittest.TestCase):
    def test_group_reads_present_person_private_memory_with_sources_intact(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE records(id INTEGER,session TEXT,user_id TEXT,kind TEXT,state TEXT,shared INTEGER,text TEXT)')
            db.executemany('INSERT INTO records VALUES(?,?,?,?,?,?,?)', [
                (1,'group:123','42','chat','active',0,'群聊原文'),
                (2,'private:42','42','chat','active',0,'群友9d04的私聊原文'),
                (3,'private:42','','commitment','active',0,'约定原文'),
                (4,'private:99','99','chat','active',0,'别人的私聊'),
                (5,'private:42','42','chat','deleted',0,'已删除'),
            ])
            for cross in [False, True]:
                sql, args = StoreRetrievalMixin.scope('group:123', ['42'], cross)
                rows = db.execute('SELECT id,session,text FROM records r WHERE '+sql+' ORDER BY id', args).fetchall()
                self.assertEqual([r[0] for r in rows], [1,2,3])
                self.assertEqual(rows[1][1:], ('private:42','群友9d04的私聊原文'))

    def test_private_peer_is_linked_even_without_visible_user_list(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE records(id INTEGER,session TEXT,user_id TEXT,kind TEXT,state TEXT,shared INTEGER)')
            db.executemany('INSERT INTO records VALUES(?,?,?,?,?,?)', [
                (1,'private:42','42','chat','active',0),
                (2,'group:123','42','chat','active',0),
                (3,'group:456','42','person','active',1),
                (4,'private:99','99','chat','active',0),
            ])
            sql, args = StoreRetrievalMixin.scope('private:42', [])
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM records r WHERE '+sql+' ORDER BY id', args)], [1,2,3])

    def test_person_notebook_append_uses_latest_shared_impression(self):
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE social_assessments(id INTEGER,session TEXT,subject_id TEXT,target_id TEXT,provenance TEXT,state TEXT,created_at REAL,impression TEXT)')
            db.executemany('INSERT INTO social_assessments VALUES(?,?,?,?,?,?,?,?)', [
                (1,'group:123','hakimi','42','gemini_manual','active',1,'群聊印象'),
                (2,'private:42','hakimi','42','gemini_manual','active',2,'私聊新印象'),
                (3,'private:99','hakimi','42','gemini_manual','active',3,'其他私聊'),
            ])
            for session in ['group:123','private:42']:
                row = _find_prior_impression(db, dict(session=session,subject_id='hakimi',target_id='42',provenance='gemini_manual'))
                self.assertEqual(row['id'], 2)
                self.assertEqual(row['impression'], '私聊新印象')

    def test_cross_group_person_card_recalled_past_40_local_cards_and_by_name_without_private_leak(self):
        import tempfile
        from pathlib import Path
        from hakimi.memory.memory_store import MemoryStore

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = MemoryStore(base)
            now = 1_796_600_000.0
            store.note({
                'session_key': 'group:200', 'kind': 'person', 'person_id': '6000001',
                'key': '关系印象·同群AI·abc', 'note': '自称银白发星龙的bot，擅长硬核物理数学推导。',
                'shared': True, 'created_at': now - 5000,
            })
            store.observe({
                'session_key': 'group:200', 'message_id': 'c1', 'user_id': '6000001',
                'nickname': '测试龙娘', 'text': '大家好呀', 'received_at': now - 4000,
            })
            store.observe({
                'session_key': 'private:6000001', 'message_id': 'p1', 'user_id': '6000001',
                'nickname': '测试龙娘', 'text': '这是绝对不能泄漏的私聊秘密XYZ', 'received_at': now - 3000,
            })
            # Fill group:100 with 45 newer unrelated local person cards (> old LIMIT 40).
            for i in range(45):
                store.note({
                    'session_key': 'group:100', 'kind': 'person', 'person_id': str(700000 + i),
                    'key': f'关系印象·群友·{i}', 'note': f'本群群友{i}的普通日常印象，常聊原神和游戏。',
                    'shared': True, 'created_at': now - 1000 + i,
                })

            # 1) Query with @-mention in busy group:100
            target = {'message_id': 'q1', 'user_id': '800001', 'nickname': '测试群友',
                      'text': '@哈基米 你认识[CQ:at,qq=6000001] 测试龙娘吗？'}
            notes = store.retrieve('group:100', [target], target, now=now, budget=1000, limit=4)
            self.assertTrue(notes and '银白发星龙' in notes[0], notes)
            self.assertIn('6000001(测试龙娘)', notes[0])

            # 2) Name-only query in brand-new group:300 where 测试龙娘 has never spoken (must NOT leak private chat!)
            target2 = {'message_id': 'q2', 'user_id': '800001', 'nickname': '测试群友', 'text': '@哈基米 你认识测试龙娘吗？'}
            notes2 = store.retrieve('group:300', [target2], target2, now=now, budget=1000, limit=4)
            self.assertTrue(notes2 and '银白发星龙' in notes2[0], notes2)
            self.assertFalse(any('私聊秘密XYZ' in n for n in notes2), notes2)
