"""Other people get the same cat's voice and a coarse, detail-free line about her day."""
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from hakimi.prompt import prompt_context as pc

OWNER = {"message_id": "1", "user_id": "8549864100", "nickname": "主人", "text": "哈基米你今天乖不乖"}
FRIEND = {"message_id": "2", "user_id": "811610", "nickname": "普通群友", "text": "哈基米你今天干嘛了"}
ARC = ("[桌宠近期陪伴脉络] 我在主人电脑桌面上陪他经历：主人13:10至14:40边吃零食边在B站看《某某算法大赛第3集》，"
       "随后在几个AI之间推进个人保密科研的格点模型推演，又游玩《某某星原》推进主线。")


def make_db(base, rows):
    (base / "state").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(base / "state/memory.sqlite3")
    db.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, key TEXT, text TEXT, at REAL, channel TEXT, "
               "session TEXT, kind TEXT, state TEXT)")
    for key, text, at in rows:
        db.execute("INSERT INTO records (key,text,at,channel,session,kind,state) VALUES (?,?,?,?,?,?,?)",
                   (key, text, at, "desktop_pet", "private:42", "episode", "active"))
    db.commit()
    db.close()


class VoiceContinuityTests(unittest.TestCase):
    def test_band_sets_how_much_soft_side_shows(self):
        warm = pc.voice_continuity("warm", "group:1", [FRIEND], FRIEND)
        neutral = pc.voice_continuity("unknown", "group:1", [FRIEND], FRIEND)
        self.assertIn("同一只嘴硬心软的猫", warm)
        self.assertIn("护短", warm)
        self.assertIn("不变成顺从听话", neutral)
        self.assertEqual(pc.voice_continuity("distant", "group:1", [FRIEND], FRIEND), "")
        self.assertIn("语气词", warm)
        self.assertIn("语气词", neutral)

    def test_style_guide_particle_guidance_survives_positive_filter(self):
        from hakimi import paths
        from hakimi.persona.prompt_language import instructions
        filtered = instructions(paths.persona("style_guide.md").read_text(encoding="utf-8"))
        self.assertIn("语气词", filtered)
        self.assertIn("零语气词", filtered)

    def test_owner_in_the_thread_keeps_the_same_voice(self):
        line = pc.voice_continuity("neutral", "group:1", [OWNER, FRIEND], FRIEND)
        self.assertIn("刚在这串对话里说过话", line)
        self.assertNotIn("刚在这串对话里", pc.voice_continuity("neutral", "group:1", [FRIEND], FRIEND))
        self.assertNotIn("刚在这串对话里", pc.voice_continuity("neutral", "private:811610", [OWNER, FRIEND], FRIEND))


class PublicDesktopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        patcher = patch.object(pc, "owner_session", return_value="private:42")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_fixed_activity_words_reach_others(self):
        now = time.time()
        make_db(self.base, [("桌宠阶段脉络", ARC, now - 600)])
        moment = pc._public_desktop_moment(self.base, now)
        self.assertIn("吃东西、刷B站视频、忙学习上的正事", moment["my_day"])
        for secret in ("算法大赛", "格点", "星原", "科研", "13:10", "《"):
            self.assertNotIn(secret, moment["my_day"])
        self.assertIn("嘴硬带过", moment["guidance"])

    def test_overnight_summary_keeps_its_own_date_beside_a_newer_record(self):
        night = datetime(2026, 12, 10, 23, 10, tzinfo=pc.CHAT_ZONE).timestamp()
        morning = datetime(2026, 12, 11, 6, 45, tzinfo=pc.CHAT_ZONE).timestamp()
        make_db(self.base, [("桌宠阶段脉络", ARC, night),
                            ("桌宠实时想法", "刚才打开日历", morning - 60)])
        context = pc._desktop_pet_continuity(self.base, "private:42", morning)
        self.assertIn("摘要整理于昨天 2026-12-10 23:10", context["recent_desktop_context"])
        self.assertIn("记录于今天 2026-12-11 06:44", context["fresh_desktop_moment"])
        turn = {"session_key": "private:42", "reply_target_message_id": "1",
                "recent_context_messages": [dict(OWNER, session_key="private:42")]}
        with patch("hakimi.prompt.turn_context.is_admin_turn", return_value=True):
            rendered = pc.build_context(turn, self.base, morning)["desktop_pet_continuity"]
        self.assertEqual(rendered, context)
        public = pc._public_desktop_moment(self.base, morning)["my_day"]
        self.assertIn("昨天的桌宠记录", public)
        self.assertNotIn("刚才", public)
        self.assertNotIn("23:10", public)

    def test_private_or_stale_observations_say_nothing(self):
        now = time.time()
        make_db(self.base, [("桌宠阶段脉络", "主人在微信里和人私聊，又打游戏", now - 600)])
        self.assertIsNone(pc._public_desktop_moment(self.base, now))
        stale = self.base / "stale"
        make_db(stale, [("桌宠阶段脉络", ARC, now - 9 * 3600)])
        self.assertIsNone(pc._public_desktop_moment(stale, now))
        self.assertIsNone(pc._public_desktop_moment(self.base / "missing", now))

    def test_prompts_add_the_lines_only_for_other_people(self):
        now = time.time()
        make_db(self.base, [("桌宠阶段脉络", ARC, now - 600)])
        friend = pc.build_context({"session_key": "group:1", "wake_mode": "群聊@回复",
                                   "recent_context_messages": [OWNER, FRIEND]}, self.base, now)
        self.assertIn("刚在这串对话里说过话", friend["voice_continuity"])
        self.assertIn("刷B站视频", friend["desktop_pet_public"]["my_day"])
        self.assertNotIn("desktop_pet_continuity", friend)
        owner = pc.build_context({"session_key": "group:1", "wake_mode": "群聊@回复",
                                  "recent_context_messages": [FRIEND, OWNER]}, self.base, now)
        self.assertNotIn("voice_continuity", owner)
        self.assertNotIn("desktop_pet_public", owner)
        self.assertIn("admin_privilege", owner)


if __name__ == "__main__":
    unittest.main()
