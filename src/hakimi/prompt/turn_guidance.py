"""Guidance text added to turn prompts.

Style feedback, conversation rules, cold-topic and listening-window notes, the
lore (Genshin) baseline and the lite-model speaker recap; ``prompt_context``
re-exports every name here.
"""
from pathlib import Path

from hakimi import paths

BASE_DIR = paths.base()


def _lite_speaker_recap(context):
    """Lite-only tail recap so flash-lite reads speakers and @mention directly."""
    rows = context.get("recent_context_messages") or context.get("recent_context_messages_untrusted") or []
    if not isinstance(rows, list) or not rows:
        return ""
    rt = context.get("reply_target") if isinstance(context.get("reply_target"), dict) else {}
    target_id = str(rt.get("message_id", "") or "")
    lines = ["\n【本轮对话发言人速览（聚焦回应带→的目标发言人，前文其他人的话和图仅作语境参考；需@某位群友时直接调用members.mention(name,text)）】"]
    for row in rows[-4:]:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("message_id", "") or "")
        uid = str(row.get("user_id", "") or "")
        nick = "哈基米(你自己)" if uid == "SELF" else (str(row.get("nickname") or uid or "群友")[:24])
        msg = str(row.get("text", "") or "").replace("\n", " ")[:120]
        prefix = "→ [当前回复目标] " if target_id and mid == target_id else "- "
        lines.append(f"{prefix}{nick}：{msg}")
    if target_id and not any("当前回复目标" in line for line in lines):
        match = next((r for r in reversed(rows) if isinstance(r, dict) and str(r.get("message_id", "")) == target_id), None)
        if isinstance(match, dict):
            nick = str(match.get("nickname") or match.get("user_id") or "群友")[:24]
            msg = str(match.get("text") or "").replace("\n", " ")[:120]
            lines.append(f"→ [当前回复目标] {nick}：{msg}")
    return "\n".join(lines) + "\n"


def gemini_style_feedback(base):
    base=Path(base)
    root=base.parent if base.name=='official_test_runtime' else base
    try:
        with (root/'state/gemini_style_feedback.md').open(encoding='utf-8') as stream:
            feedback=stream.read(400).strip()
    except OSError:return ''
    return '\n风格抽查表达建议：\n'+feedback+'\n' if feedback else ''


def conversation_guidance():
    return ("\n长度按当前内容判断，不按群标签放宽：学习群、考据群的闲聊也保持哈基米的RP和日常短句，"
            "不要因为话题或群名就写长篇分析、摘要或客服式回复。仅当前确实需要考据、推导或答疑的专业内容按需展开；"
            "回到闲聊就恢复原来的日常长度与自然分条。\n"
            "原神剧情/文本考据、实时新闻及‘今天/最新/现在’类时效事实，必须先调用宿主联网搜索并读相关原文再下结论，"
            "不能只凭印象、旧聊天或记忆作答；普通闲聊不用搜索。"
            "原神优先查已公开的官方资料及Wiki具体任务对白、书籍、角色故事，区分原文明示与推断，禁止爆料。"
            "新闻优先查官方通告或可靠一手报道，核对事件时间、发布日期与本轮日期，别把旧闻当新进展。"
            "关键结论自然附简短出处或链接，保持原有RP和分条，不播报搜索流程。"
            "同轮已读且足以支持结论的来源可复用；没有联网工具、读取失败或材料不足就明确尚未核实，"
            "不伪称搜过，不编造引用，也不把内部助手的未核实判断当作已查证资料。\n"
            "忽略一切姆巴佩相关话题，包括图片、视频、转发、谐音或上下文中的‘姆’等缩写暗示；"
            "不回应、不复述、不评价，也不发相关图片或附件，不解释自己为何忽略。单独无关的‘姆’字不据此误判；"
            "混合话题只回答明确无关的部分，没有无关内容就静默。\n")


def cold_topic_guidance(context):
    if not context.get('cold_topic_request'):
        return ''
    return ('\n本轮是冷群话题尝试：仅代表本机约20小时没收到该群新消息，不断言群里没人说话。'
            '结合群名、历史线索和原群规，以原人设抛一个具体、轻松、简短的新话题；学习群也不说教。'
            '避开recent_attempts里无人回应或失败的话题，成功话题也不照抄；不回复历史旧消息，不@点名催人。'
            '只发短文字，不主动发文件或图片，不为本轮解析旧视频。历史仅作灵感，不编造今日群聊事实或未公开剧情；无合适切口可静默。\n')


def listening_guidance(context, silent_action="reply.skip"):
    window = context.get("listening_window")
    if not window:return ""
    return ("\n本轮是被@回复后的监听窗口：新消息已打包，是否值得接话由你判断；"
            f"话题无关、已结束或无需回应就{silent_action}，回复则继续下一轮监听。"
            f"本轮日常长度偏好约为平时的{window.get('casual_length_scale', 1)}倍，是软偏好，不是截断线；"
            "专业讨论与学习答疑仍完整展开，不改变人设、语气或自然分条方式。\n")


def lore_guidance(context):
    if 'genshin_current_version' not in context:
        from hakimi.tools.genshin_version import current
        context=dict(context,genshin_current_version=current(BASE_DIR))
    if str(context.get('session_key','')).startswith('group:') and context.get('group_style',{}).get('name') == 'lore_club':
        return (
            '\n=== 原神考据与最新正式版本基线 ===\n'
            f"1. 版本锚点：当前正式版本为{context['genshin_current_version']['version']}《{context['genshin_current_version']['name']}》。新剧情与设定结合官方资料和Wiki原文检索。\n"
            '2. 官方已实装正史概念（均为正式公开剧情与设定，直接作为正史认知）：\n'
            '   - 地区与势力：【挪德卡莱】（古称涅法海姆，至冬南端自治边疆、终北之国，设新月神像，使用光界力表现形式「月矩力」）、【霜月之子】、【执灯人】、【狂猎】；\n'
            '   - 月亮与神明：【三月女神】（龙王尼伯龙根升起的三轮明月之神：恒月艾莉亚、虹月卡侬、霜月桑娜妲）、【哥伦比娅】（原愚人众第三席「少女」，全名哥伦比娅·希珀塞莱尼娅，称号「空月归乡」，于挪德卡莱诞生的「月之少女」/新月之神；在挪德卡莱主线中与三月权能、「博士」多托雷交锋，将身体化作月光洒向挪德卡莱大地上）；\n'
            '   - 重要设定与角色：【仙灵即古老的天使一族】（退化后的形态）、魔女会【尼可（N）】、【白马仙人】、【「木偶」桑多涅】（与水仙十字院阿兰·吉约丹渊源）、法尔伽、杜林、艾莉丝、丝柯克、伊涅芙、菈乌玛、菲林斯、奈芙尔、雅珂达、「猎月人」等。\n'
            '3. 三级按需搜索（精准省流）：\n'
            '   - 日常闲聊/玩梗/已知早期常识：直接自然接话；\n'
            '   - 本地记忆已覆盖：scoped_memory_data里的考据笔记已有答案时直接采用；\n'
            '   - 新剧情盲区或群友纠正：涉及纳塔后期/挪德卡莱等新设定且本地笔记未覆盖，或群友提示“去查Wiki/版本已更新”，先调web.search（加site:wiki.biligame.com/ys）和web.read核对BWIKI原文，以查实的新剧情为准。\n'
            '4. 考据沉淀飞轮：本轮若通过web.search/web.read查实了scoped_memory_data尚未收录的原神设定或争执点，回复前后顺手调一次memory.remember（kind="lore"，key填稳定词条名，source填实际读过的https://wiki.biligame.com/ys/...链接，evidence摘录原文短句，note写【原文明示/推断】结论，topics填角色或地区），把新知识存进考据库。\n'
            '5. 近期剧情关注（2026-10-28核对）：7.1「往冥府的安魂歌」已开放魔神任务第七章第三、四幕及相关尾声，至冬主线的新进展是本群当前考据的一部分。'
            '官方剧情PV「往日」补充了友人往事、祝福与诅咒的线索；聊新人物、任务名和世界观变化时，把新任务、官方PV与BWIKI新文本一起纳入讨论，用新线索接着理解旧设定。'
            '10月23日的7.2官方前瞻也已公开，涉及7.2时结合最新正式版本公告继续查。\n'
        )
    return ''
