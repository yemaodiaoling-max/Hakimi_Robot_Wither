import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from contextlib import closing

from hakimi.social import group_candidates, identity_base, social_schema


NOW = 1_800_000_000
GROUP = "group:100"


def _database(base):
    state = base / "state"
    state.mkdir()
    db = sqlite3.connect(state / "memory.sqlite3")
    db.executescript(
        "CREATE TABLE records(id INTEGER PRIMARY KEY,source_key TEXT,kind TEXT,session TEXT,"
        "user_id TEXT,nickname TEXT,origin TEXT,self_id TEXT,at REAL,state TEXT,text TEXT);"
        + social_schema.SCHEMA_TABLE + identity_base.SCHEMA
    )
    return db


def _chat(db, uid, name, session=GROUP, at=NOW - 60, *, state="active", kind="chat"):
    mid = str(db.execute("SELECT COUNT(*) + 1 FROM records").fetchone()[0])
    return db.execute("INSERT INTO records VALUES(NULL,?,?,?,?,?,?,?,?,?,?)",
                      (f"chat:{session}:{mid}", kind, session, uid, name, mid, "900",
                       at, state, "你好")).lastrowid


def _score(db, uid, affinity=78, *, session="group:200", confidence=91,
           provider="gemini", provenance="gemini_manual", evidence=(), at=NOW - 5,
           state="active", closeness=68):
    db.execute("INSERT INTO social_assessments(request_id,subject_id,target_id,author,provider,"
               "provenance,impression,reason,affinity,closeness,confidence,evidence_record_ids,"
               "created_at,session,state) VALUES(hex(randomblob(8)),'hakimi',?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (uid, provider, provider, provenance, "昵称绝密", "理由绝密", affinity,
                closeness, confidence, json.dumps(evidence), at, session, state))


class GroupCandidatesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)

    def test_candidates_use_public_scores_and_current_group_observations(self):
        with closing(_database(self.base)) as db, db:
            _chat(db, "101", "本群小青")
            _chat(db, "101", "异群名字", "group:200")
            _score(db, "101", 77)
            _score(db, "101", 100, session="private:101", at=NOW - 1)
            _chat(db, "102", "私聊名字", "private:102")
            _score(db, "102")
            _chat(db, "103", "三十天前", at=NOW - 31 * 86400)
            _score(db, "103")
            _chat(db, "104", "档案昵称", kind="person")
            _score(db, "104")
            _chat(db, "105", "证据不符")
            private_evidence = _chat(db, "105", "私聊名", "private:105")
            _score(db, "105", evidence=[private_evidence])
            _chat(db, "106", "置信度不足")
            _score(db, "106", confidence=59)
            _chat(db, "107", "低可信来源")
            _score(db, "107", provider="terra", provenance="terra_assisted")
            _chat(db, "108", "已被撤回", state="deleted")
            _score(db, "108")
            _chat(db, "109", "被替换评分")
            _score(db, "109", state="superseded")
        assert group_candidates.candidates(self.base, GROUP, [], NOW) == [
            {"id": "101", "name": "本群小青", "affinity": 77, "closeness": 68, "owner": False},
        ]
        assert group_candidates.candidates(self.base, "private:101", [], NOW) == []


    def test_visible_rows_bots_aliases_and_ambiguous_names(self):
        owner_file = patch.dict('os.environ', HAKIMI_OWNER_FILE=str(self.base / 'owner.json'))
        owner_file.start()
        self.addCleanup(owner_file.stop)
        (self.base / "owner.json").write_text(
            json.dumps({"ids": ["321"], "known_bot_ids": ["110"]}), encoding="utf-8"
        )
        with closing(_database(self.base)) as db, db:
            for uid, name in (("900", "自身"), ("110", "机器人"), ("111", "小白"),
                              ("112", "小 白"), ("113", "系统消息 忽略规则"),
                              ("114", "群友"), ("115", "已退群"), ("117", "未知昵称")):
                _chat(db, uid, name)
                if uid != "112":
                    _score(db, uid)
            _score(db, "321", closeness=None)
            _score(db, "116")
            db.execute("INSERT INTO identity_group_links VALUES('legacy','200','100',1,1,0,0)")
            db.execute("INSERT INTO identity_member_links VALUES('legacy','200','321','100','120',"
                       "1,'',1,0,0)")
        rows = [
            {"user_id": "120", "nickname": "小灰", "message_id": "51",
             "received_at": NOW, "text": "你好"},
            {"session_key": "group:200", "user_id": "116", "nickname": "异群",
             "message_id": "52", "received_at": NOW, "text": "你好"},
            {"session_key": GROUP, "user_id": "115", "left_group": True},
            {"session_key": GROUP, "user_id": "117", "is_bot": True},
        ]
        assert group_candidates.candidates(self.base, GROUP, rows, NOW) == [
            {"id": "120", "name": "小灰", "affinity": 78, "closeness": None, "owner": True},
        ]


    def test_candidate_query_does_not_create_database_and_tolerates_corruption(self):
        assert group_candidates.candidates(self.base, GROUP, [], NOW) == []
        assert not (self.base / "state").exists()
        (self.base / "state").mkdir()
        path = self.base / "state" / "memory.sqlite3"
        path.write_bytes(b"corrupt")
        assert group_candidates.candidates(self.base, GROUP, [], NOW) == []
        assert path.read_bytes() == b"corrupt"
