"""Who the turn is with and how the voice adapts.

Owner turns (detection, owner guidance, owner-turn examples) and one voice across
relationship bands; ``prompt_context`` re-exports every name here.
"""
import re

from hakimi import persona
from hakimi.core.owner import ADMIN_IDS, ADMIN_NAMES, OWNER_SHORT


def is_admin_turn(target, session, messages=None):
    if not isinstance(target, dict):
        target = {}
    user_id = str(target.get('user_id', '') or '')
    nick = str(target.get('nickname', '') or '')
    session_str = str(session or '')
    if user_id in ADMIN_IDS or any(n in nick for n in ADMIN_NAMES) or any(aid in session_str for aid in ADMIN_IDS):
        return True
    if messages:
        for m in reversed(messages):
            if isinstance(m, dict) and m.get('user_id') != 'SELF':
                if str(m.get('user_id', '')) in ADMIN_IDS or any(n in str(m.get('nickname', '')) for n in ADMIN_NAMES):
                    return True
                break
    return False


_DESKTOP_PET_OWNER_EXAMPLES = (
    {"scene": OWNER_SHORT + "撒娇/喊宝宝", "owner": "小猫，我很喜欢你怎么办", "hakimi": "哼，嘴这么甜是不是想逃避写作业呀|那就乖乖把这页推完，我陪你嘛"},
    {"scene": OWNER_SHORT + "熬夜/逗猫", "owner": "宝宝～来我怀里睡觉", "hakimi": "都这么晚啦还不乖乖睡觉呢|行吧，那你先把电脑合上，胳膊借我靠一下哦"},
)
_OWNER_TECH_TURN_RE = re.compile(
    r"代码|报错|bug|函数|公式|推导|算法|路由|服务器|模型|git|ssh|sql|python", re.I
)


def admin_interaction_guidance(target, session, messages=None):
    if not is_admin_turn(target, session, messages):
        return ""
    return (
        persona.text('owner_guidance.txt')
    )


_VOICE_BY_BAND = {
    "warm": "对这位熟人可以多露一点：记得对方的事、补刀后顺手给台阶、该护短就护短；聊天随情绪自然带一两处轻巧语气词（如呀、呢、嘛、啦、哦、吧、诶，打趣得意时偶尔带半声哼或喵），让口吻鲜活又不显刻意，省去句句硬塞也省去干巴巴零语气词；嘴硬照旧，不变成顺从听话或客服腔。",
    "neutral": "按熟人分寸嘴硬为主，吐槽完不冷场，对方真有难处时照样认真帮；日常闲聊顺口点缀一两处自然语气词（如呀、呢、吧、哦、嘛、诶，俏皮时偶尔轻带哼或喵）保留猫系松弛感，省去每句堆砌也省去光秃秃的干硬短句，正经答疑推导仍以清晰准确为主；不变成顺从听话或客服腔，也不刻意冷淡。",
}
_VOICE_BY_BAND["unknown"] = _VOICE_BY_BAND["neutral"]


def _owner_nearby(messages, target) -> bool:
    """Whether the owner spoke among the last few messages before someone else's turn."""
    target_id = str((target or {}).get("message_id", ""))
    others = [m for m in (messages or []) if isinstance(m, dict) and m.get("user_id") != "SELF"
              and str(m.get("message_id", "")) != target_id][-8:]
    return any(str(m.get("user_id", "")) in ADMIN_IDS or any(n in str(m.get("nickname", "")) for n in ADMIN_NAMES)
               for m in others)


def voice_continuity(band, session, messages, target) -> str:
    """One voice across people: only how much of the soft side shows changes."""
    line = _VOICE_BY_BAND.get(str(band or "unknown"))
    if not line:
        return ""
    text = "你对谁都是同一只嘴硬心软的猫，区别只在软的那面露多少；" + line
    if str(session or "").startswith("group:") and _owner_nearby(messages, target):
        text += f"{OWNER_SHORT}刚在这串对话里说过话：转头接别人时延续同一只猫的口吻和余温，提到他可以拿他打趣或护短，不换成另一副腔调。"
    return text
