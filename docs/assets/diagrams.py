"""Draw the README diagrams as plain SVG files (no dependencies).

    python docs/assets/diagrams.py        # writes docs/assets/*.zh.svg and *.en.svg

Every diagram sits on its own light card so it reads the same on GitHub's light and dark
themes.  Text widths are estimated and checked: a label that would overflow its box stops
the script instead of producing a clipped picture.
"""
from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
FONT = ("'PingFang SC','Microsoft YaHei','Noto Sans CJK SC','Noto Sans SC','Source Han Sans SC',"
        "-apple-system,'Segoe UI',Helvetica,Arial,sans-serif")
MONO = "ui-monospace,'SFMono-Regular','Cascadia Mono',Consolas,'Liberation Mono',monospace"
INK, SUB, MUTED, LINE = "#1f2937", "#4b5563", "#6b7280", "#94a3b8"

THEMES = {  # fill, stroke, accent (title / chip text)
    "qq": ("#eff6ff", "#93c5fd", "#1d4ed8"),
    "video": ("#fdf2f8", "#f9a8d4", "#be185d"),
    "pet": ("#fffbeb", "#fcd34d", "#b45309"),
    "core": ("#ecfdf5", "#6ee7b7", "#047857"),
    "gate": ("#f5f3ff", "#c4b5fd", "#6d28d9"),
    "gray": ("#f8fafc", "#cbd5e1", "#334155"),
    "card": ("#ffffff", "#d1fae5", "#047857"),
}
TOO_WIDE: list[str] = []
LAYER_THEMES = ["gray", "core", "pet", "video", "gate", "qq", "gray"]   # L0 .. L6


def text_width(s: str, size: float, mono: bool = False) -> float:
    width = 0.0
    for ch in s:
        if ord(ch) >= 0x2E80 or ch in "，。：；（）、·【】“”‘’！？":
            width += size
        elif mono:
            width += 0.62 * size
        elif ch in "il.,:;'|!()[] ":
            width += 0.32 * size
        elif ch.isupper() or ch in "mwMW@%&":
            width += 0.72 * size
        else:
            width += 0.56 * size
    return width


class Svg:
    def __init__(self, name: str, width: int, height: int, label: str):
        self.name, self.w, self.h, self.label = name, width, height, label
        self.parts: list[str] = []

    def add(self, s: str):
        self.parts.append(s)

    def text(self, x, y, s, size=13, color=INK, weight="normal", anchor="start", mono=False,
             max_width=None, halo=False):
        if max_width is not None and text_width(s, size, mono) > max_width + 0.5:
            TOO_WIDE.append(f"{self.name}: text too wide ({text_width(s, size, mono):.0f} > {max_width:.0f}): {s}")
        family = MONO if mono else FONT
        extra = ' stroke="#ffffff" stroke-width="5" stroke-linejoin="round" paint-order="stroke"' if halo else ""
        self.add(f'<text x="{x:.1f}" y="{y:.1f}" font-family="{family}" font-size="{size}" fill="{color}" '
                 f'font-weight="{weight}" text-anchor="{anchor}"{extra}>{escape(s)}</text>')

    def rect(self, x, y, w, h, theme="gray", r=12, dashed=False, stroke_width=1.5):
        fill, stroke, _ = THEMES[theme]
        dash = ' stroke-dasharray="6 5"' if dashed else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{stroke_width}"{dash}/>')

    def box(self, x, y, w, h, title, lines=(), theme="gray", tag=None, title_size=15, line_size=12.5,
            center=False, mono_lines=False):
        """A rounded box: bold title, optional monospace tag on the right, then body lines."""
        self.rect(x, y, w, h, theme)
        _, _, accent = THEMES[theme]
        pad = 14
        inner = w - 2 * pad
        if center:
            self.text(x + w / 2, y + 26, title, title_size, accent, "bold", "middle", max_width=inner)
        else:
            tag_w = text_width(tag, 11, True) + 10 if tag else 0
            self.text(x + pad, y + 26, title, title_size, accent, "bold", max_width=inner - tag_w)
            if tag:
                self.text(x + w - pad, y + 25, tag, 11, MUTED, anchor="end", mono=True)
        for i, line in enumerate(lines):
            if center:
                self.text(x + w / 2, y + 50 + i * 20, line, line_size, SUB, anchor="middle", max_width=inner)
            else:
                self.text(x + pad, y + 50 + i * 20, line, line_size, SUB, max_width=inner, mono=mono_lines)

    def chip(self, x, y, s, theme="gray", size=12, mono=True):
        w = text_width(s, size, mono) + 16
        fill, stroke, accent = THEMES[theme]
        self.add(f'<rect x="{x}" y="{y}" width="{w:.1f}" height="22" rx="11" fill="#ffffff" stroke="{stroke}"/>')
        self.text(x + 8, y + 15.5, s, size, accent, mono=mono)
        return w

    def arrow(self, points, label=None, label_at=None, dashed=False, both=False, color=LINE, anchor="middle",
              label_size=12):
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        dash = ' stroke-dasharray="6 5"' if dashed else ""
        start = ' marker-start="url(#head)"' if both else ""
        self.add(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="1.8" '
                 f'stroke-linejoin="round"{dash}{start} marker-end="url(#head)"/>')
        if label:
            lx, ly = label_at
            for i, part in enumerate(label.split("\n")):
                self.text(lx, ly + i * 16, part, label_size, SUB, anchor=anchor, halo=True)

    def save(self):
        head = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" width="{self.w}" '
                f'height="{self.h}" role="img" aria-label="{escape(self.label)}">\n'
                f'<title>{escape(self.label)}</title>\n'
                '<defs><marker id="head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{LINE}"/></marker></defs>\n'
                f'<rect x="1" y="1" width="{self.w - 2}" height="{self.h - 2}" rx="18" fill="#ffffff" '
                'stroke="#e5e7eb" stroke-width="1.5"/>\n')
        body = "\n".join(self.parts)
        out = HERE / f"{self.name}.svg"
        out.write_text(head + body + "\n</svg>\n", encoding="utf-8")
        return out


# --------------------------------------------------------------------------------------------- text

T = {
    "zh": {
        "overview_label": "系统总览：QQ 机器人、视频机器人和桌宠共用一个记忆内核，所有模型请求经本机网关发出",
        "qq": ("QQ 机器人", ["QQ 群聊与私聊", "官方 QQ 或 OneBot 通道", "worker 收发 · agent 回复"]),
        "video": ("视频机器人", ["B 站推荐视频与直播间", "自有观看记忆库", "可选弹幕与评论"]),
        "pet": ("桌宠", ["Windows 桌面", "看屏幕 · 语音 · 代操作", "本机或 SSH 连接后端"]),
        "core": "记忆内核 core（必装）",
        "server": "Linux 服务器（core / qq / video）",
        "mem": [("记忆库", "SQLite FTS5 + 可选向量"), ("关系网", "人物小本子 · 好感 · 图谱"),
                ("复盘与日记", "异步整理 · 每晚日记 · 日报"), ("面板 :18768", "信息 / 设置 · 本机 + 令牌")],
        "gate": ("模型网关 :18765", ["所有模型请求的出口", "账本记账", "月度花费上限", "上游 Key 只存在这里", "模块进程读不到 Key"]),
        "up": ("上游模型 API", ["Gemini · OpenAI 兼容"]),
        "a_qq": "读写记忆\n调用模型",
        "a_video": "记忆桥 · 每 30 分钟\n自传 ⇄ 脱敏兴趣线索",
        "a_pet": "经历写入主人私聊\n调用模型",
        "a_up": "HTTPS",
        "turn_label": "一条 QQ 消息的处理流程：收消息、决定是否回复、组装提示词、模型回合、提交回复，之后异步复盘写回记忆",
        "turn": [
            ("收消息", "transport", ["官方 QQ / OneBot", "展开嵌套转发", "图片 · GIF · 视频卡片"]),
            ("决定要不要回", "bridge", ["被 @ / 私聊立即响应", "其余攒上下文再打分", "合并同一人的追问"]),
            ("组装提示词", "prompt", ["固定的人设前缀", "按话题召回记忆", "按需挑选工具"]),
            ("模型回合", "models", ["经网关调用主模型", "工具：搜索 · 记忆 · 画图", "失败时热备 → 兜底"]),
            ("提交回复", "bridge", ["发送前检查新消息", "自动引用 · 拆成气泡", "每人 30 分钟最多 7 轮"]),
            ("异步复盘", "curation", ["回复窗口结束后", "整理事件卡与人物印象", "不在群里发言"]),
            ("记忆库", "memory", ["原文 + FTS5 + 向量", "按群隔离", "关系网与好感"]),
        ],
        "t_in": "QQ 群 / 私聊消息", "t_out": "发回 QQ", "t_reply": "需要回复", "t_send": "reply.send",
        "t_window": "窗口结束", "t_write": "写入", "t_recall": "召回",
        "layers_label": "七层代码结构：hakimi 包从 L0 基础到 L6 入口与运维，import 只能指向更低的层",
        "layers": [
            ("L0", "基础", ["core", "persona", "defaults", "paths"], "路径、JSON 读写、时间、密钥、人设文本"),
            ("L1", "原语与数据", ["chat", "memory", "social", "gateway"], "消息原语、长期记忆、关系网、网关账本"),
            ("L2", "能力", ["tools", "voice"], "画图、公式排版、表情包、B 站解析、语音"),
            ("L3", "提示词", ["prompt"], "把记忆、关系和工具说明组装成一轮提示词"),
            ("L4", "模型与检索", ["models", "web"], "模型路由与备用通道、联网搜索与来源记录"),
            ("L5", "编排", ["bridge", "transport", "curation", "features"], "轮次调度、QQ 通道、记忆复盘、日记与日报"),
            ("L6", "入口与运维", ["ops", "console", "setup", "config", "modules"], "systemd 入口、巡查、面板、命令行"),
        ],
        "l_dir": "import 只能向下", "l_check": "hakimi arch --check",
        "l_note": "同仓库的独立部分：bili_companion/（视频机器人）· desktop_pet/（桌宠）",
        "video_label": "视频机器人的流程：挑内容、切片对齐、模型观察、决定行动，看完整理成自传，经记忆桥进入共享记忆",
        "vflow": [
            ("挑内容", None, ["按兴趣刷推荐视频", "优先直播间开播时抢占", "兴趣线索来自共享记忆"]),
            ("切片与对齐", "C++", ["ffmpeg 每秒抽 2 帧", "帧时间戳对齐原声", "本地语音转写"]),
            ("观察", "cognition", ["经网关调用视觉模型", "可配置多模型分流与回退", "静止无声片段不调模型"]),
            ("决定行动", None, ["继续看还是划走", "直播：可选弹幕（限频）", "视频：可选评论"]),
            ("观看记忆", None, ["bili_companion 观看库", "实时在场状态", "证据按日清理"]),
            ("观片自传", None, ["带 SHA-256 校验的快照", "按观看深度分级过期", "只写真实看过的内容"]),
            ("记忆桥", None, ["每 30 分钟双向交换", "自传写进内核", "带回脱敏兴趣线索"]),
            ("共享记忆内核", "core", ["聊到相关话题才召回", "QQ 和桌宠都想得起来", "无关群聊零额外开销"]),
        ],
        "v_watch": "看完 / 下播", "v_tidy": "整理", "v_sync": "校验后同步", "v_back": "兴趣线索",
        "v_in": "B 站推荐流 · 直播流", "v_next": "下一段",
        "code_label": "代码地图：一条 QQ 消息在 worker（收发）和 agent（回复）两个进程里依次经过的源码文件，两者通过轮次状态交接",
        "code_worker": "hakimi-worker 进程：收消息、排队、把回复发出去",
        "code_agent": "hakimi-agent 进程：领取轮次、组装提示词、跑模型回合",
        "code": [
            ("收消息", "transport/", ["official_lane.py", "official_transport.py", "onebot_websocket.py"]),
            ("入站与判断", "bridge/", ["daemon_ingress.py", "daemon_directed.py", "conversation_scheduler.py"]),
            ("排队", "bridge/", ["daemon_dispatch.py", "turn_publishing.py", "turn_quotas.py"]),
            ("发送", "bridge/", ["turn_commit.py", "delivery_guard.py", "official_transport.py"]),
            ("领取轮次", None, ["ops/cloud_service.py", "bridge/turn_claims.py", "models/turn_decision.py"]),
            ("组装提示词", "prompt/", ["prompt_context.py", "turn_context.py", "turn_guidance.py"]),
            ("模型回合", "models/", ["vertex_session.py", "vertex_turn.py", "vertex_declarations.py"]),
            ("工具", "tools/", ["qq_cli_calls.py", "bilibili_video.py", "image_validation.py"]),
        ],
        "c_in": "QQ 消息", "c_state": "轮次状态\nturn_state.json", "c_send": "reply.send\n提交回复",
        "c_out": "发回 QQ",
        "c_diag": "排查：每次工具调用写一行 state/tool_calls.jsonl；hakimi trace --at 时间 把收发、模型、工具和视频请求串成一条时间线",
    },
    "en": {
        "overview_label": "System overview: the QQ bot, video bot and desktop pet share one memory core; every model request leaves through the local gateway",
        "qq": ("QQ bot", ["QQ groups and DMs", "Official QQ or OneBot", "worker I/O · agent replies"]),
        "video": ("Video bot", ["Bilibili videos and live", "Its own watch database", "Optional danmaku / comments"]),
        "pet": ("Desktop pet", ["Windows desktop", "Screen · voice · PC actions", "Local or SSH back end"]),
        "core": "Memory core (required)",
        "server": "Linux server (core / qq / video)",
        "mem": [("Memory store", "SQLite FTS5 + optional vectors"), ("Social graph", "Notebooks · affinity · graph"),
                ("Curation & diary", "Async review · diary · report"), ("Console :18768", "Info / setup · loopback + token")],
        "gate": ("Model gateway :18765", ["Single exit for model calls", "Cost ledger", "Monthly spending cap", "Upstream key lives here", "Modules never see the key"]),
        "up": ("Upstream model API", ["Gemini · OpenAI-compatible"]),
        "a_qq": "memory read/write\nmodel calls",
        "a_video": "memory bridge · 30 min\nautobiography ⇄ cues",
        "a_pet": "experiences to owner DM\nmodel calls",
        "a_up": "HTTPS",
        "turn_label": "How one QQ message is handled: receive, decide whether to reply, build the prompt, run the model turn, commit the reply, then curate memory asynchronously",
        "turn": [
            ("Receive", "transport", ["Official QQ / OneBot", "Unpack nested forwards", "Images, GIFs, videos"]),
            ("Decide", "bridge", ["@ and DMs: right away", "Otherwise score context", "Merge rapid follow-ups"]),
            ("Build prompt", "prompt", ["Stable persona prefix", "Recalls memory by topic", "Tools picked on demand"]),
            ("Model turn", "models", ["Main model via gateway", "Tools: web, memory, art", "Backup, then fallback"]),
            ("Commit reply", "bridge", ["Re-check new messages", "Quotes, splits bubbles", "7 turns/user/30 min max"]),
            ("Curate", "curation", ["After the reply window", "Event cards, impressions", "Never posts to the group"]),
            ("Memory DB", "memory", ["Raw text, FTS5, vectors", "Scoped per group", "Social graph & affinity"]),
        ],
        "t_in": "QQ group / DM message", "t_out": "back to QQ", "t_reply": "reply", "t_send": "reply.send",
        "t_window": "later", "t_write": "write", "t_recall": "recall",
        "layers_label": "Seven-layer package layout: hakimi goes from L0 foundation to L6 entry and ops; imports only point to lower layers",
        "layers": [
            ("L0", "Foundation", ["core", "persona", "defaults", "paths"], "Paths, JSON I/O, time, secrets, persona text"),
            ("L1", "Data", ["chat", "memory", "social", "gateway"], "Message primitives, memory, social graph, ledger"),
            ("L2", "Capabilities", ["tools", "voice"], "Drawing, math, stickers, Bilibili parsing, voice"),
            ("L3", "Prompting", ["prompt"], "Assembles memory, relations and tools into a prompt"),
            ("L4", "Models & web", ["models", "web"], "Model routing and backups, web search with sources"),
            ("L5", "Orchestration", ["bridge", "transport", "curation", "features"], "Turns, QQ transport, curation, diary & report"),
            ("L6", "Entry & ops", ["ops", "console", "setup", "config", "modules"], "systemd entry points, watchdog, console, CLI"),
        ],
        "l_dir": "imports go down", "l_check": "hakimi arch --check",
        "l_note": "Separate parts of the same repository: bili_companion/ (video bot) · desktop_pet/ (desktop pet)",
        "video_label": "Video bot pipeline: pick content, slice and align, observe, act; finished watches become an autobiography that the memory bridge brings into shared memory",
        "vflow": [
            ("Pick", None, ["Picks by interest", "Priority room first", "Cues from memory"]),
            ("Slice & align", "C++", ["ffmpeg: 2 frames/second", "Frames aligned to audio", "Local speech transcript"]),
            ("Observe", "cognition", ["Vision model via gateway", "Split and fallback", "Static, silent: no call"]),
            ("Act", None, ["Keep watching or skip", "Live: optional danmaku", "Video: optional comment"]),
            ("Watch memory", None, ["bili_companion watch DB", "Live presence status", "Evidence pruned daily"]),
            ("Autobiography", None, ["SHA-256 checked", "Expiry by watch depth", "Only what it saw"]),
            ("Memory bridge", None, ["Two-way every 30 min", "Autobiography into core", "Brings back clean cues"]),
            ("Memory core", "core", ["Recalled by topic", "QQ and pet remember too", "Free in unrelated chat"]),
        ],
        "v_watch": "done / offline", "v_tidy": "digest", "v_sync": "sync", "v_back": "interest cues",
        "v_in": "recommendations · live stream", "v_next": "next chunk",
        "code_label": "Code map: the source files one QQ message passes through in the worker (I/O) and agent (reply) processes, which hand over through the turn state",
        "code_worker": "hakimi-worker process: receive, queue, deliver the reply",
        "code_agent": "hakimi-agent process: claim the turn, build the prompt, run the model",
        "code": [
            ("Receive", "transport/", ["official_lane.py", "official_transport.py", "onebot_websocket.py"]),
            ("Ingress", "bridge/", ["daemon_ingress.py", "daemon_directed.py", "conversation_scheduler.py"]),
            ("Queue", "bridge/", ["daemon_dispatch.py", "turn_publishing.py", "turn_quotas.py"]),
            ("Deliver", "bridge/", ["turn_commit.py", "delivery_guard.py", "official_transport.py"]),
            ("Claim", None, ["ops/cloud_service.py", "bridge/turn_claims.py", "models/turn_decision.py"]),
            ("Prompt", "prompt/", ["prompt_context.py", "turn_context.py", "turn_guidance.py"]),
            ("Model turn", "models/", ["vertex_session.py", "vertex_turn.py", "vertex_declarations.py"]),
            ("Tools", "tools/", ["qq_cli_calls.py", "bilibili_video.py", "image_validation.py"]),
        ],
        "c_in": "QQ message", "c_state": "turn state\nturn_state.json", "c_send": "reply.send\ncommit",
        "c_out": "back to QQ",
        "c_diag": "Diagnosis: one line per tool call in state/tool_calls.jsonl; hakimi trace --at TIME joins I/O, model, tool and video calls into one timeline",
    },
}


# ------------------------------------------------------------------------------------------ figures

def overview(lang):
    t = T[lang]
    s = Svg(f"overview.{lang}", 900, 600, t["overview_label"])
    # Server boundary around core + qq + video; the pet runs on Windows, outside it.
    s.add('<rect x="16" y="16" width="868" height="396" rx="16" fill="none" stroke="#cbd5e1" '
          'stroke-width="1.2" stroke-dasharray="4 5"/>')
    s.text(34, 40, t["server"], 12, MUTED)
    for key, y in (("qq", 58), ("video", 228), ("pet", 452)):
        title, lines = t[key]
        s.box(30, y, 220, 116 if key != "pet" else 110, title, lines, key, tag=key)
    cx, cy, cw, ch = 390, 58, 480, 330
    s.rect(cx, cy, cw, ch, "core", r=16, stroke_width=2)
    s.text(cx + 18, cy + 30, t["core"], 16, THEMES["core"][2], "bold", max_width=cw - 36)
    for i, (name, sub) in enumerate(t["mem"]):
        y = cy + 48 + i * 68
        s.rect(cx + 16, y, 240, 58, "card", r=10)
        s.text(cx + 30, y + 24, name, 14, INK, "bold", max_width=212)
        s.text(cx + 30, y + 44, sub, 12, SUB, max_width=212)
    gx, gy, gw, gh = cx + 272, cy + 48, 192, 262
    title, lines = t["gate"]
    s.box(gx, gy, gw, gh, title, lines, "gate", title_size=14, line_size=12.5)
    s.box(gx - 14, 470, gw + 28, 76, t["up"][0], t["up"][1], "gray", center=True, title_size=14)
    s.arrow([(gx + gw / 2, gy + gh), (gx + gw / 2, 468)], t["a_up"], (gx + gw / 2 + 10, 446), anchor="start")
    s.arrow([(250, 116), (388, 116)], t["a_qq"], (319, 92), label_size=11.5)
    s.arrow([(250, 286), (388, 286)], t["a_video"], (319, 258), dashed=True, both=True, label_size=11)
    s.arrow([(250, 507), (320, 507), (320, 360), (388, 360)], t["a_pet"], (330, 440), anchor="start",
            label_size=11)
    return s.save()


ROW_X = [30, 270, 510, 750]     # four columns of 180 px with 60 px gaps on a 960 px card
BOX_W, BOX_H, Y1, Y2 = 180, 116, 70, 270


def _row_arrows(s, labels):
    for a in range(3):
        s.arrow([(ROW_X[a] + BOX_W, Y1 + BOX_H / 2), (ROW_X[a + 1] - 2, Y1 + BOX_H / 2)])
    for a, label in labels.items():      # second row runs right to left
        x0, x1 = ROW_X[a], ROW_X[a - 1] + BOX_W
        s.arrow([(x0, Y2 + BOX_H / 2), (x1 + 2, Y2 + BOX_H / 2)], label, ((x0 + x1) / 2, Y2 + BOX_H / 2 - 9),
                label_size=11)


def turn(lang):
    t = T[lang]
    s = Svg(f"qq-turn.{lang}", 960, 470, t["turn_label"])
    themes = ["qq", "qq", "core", "gate", "qq", "core", "core"]
    for i in range(4):
        title, tag, lines = t["turn"][i]
        s.box(ROW_X[i], Y1, BOX_W, BOX_H, title, lines, themes[i], tag=tag, line_size=12)
    for i, col in zip(range(4, 7), (3, 2, 1)):
        title, tag, lines = t["turn"][i]
        s.box(ROW_X[col], Y2, BOX_W, BOX_H, title, lines, themes[i], tag=tag, line_size=12)
    s.arrow([(120, 28), (120, Y1 - 2)])
    s.text(132, 42, t["t_in"], 12, SUB)
    _row_arrows(s, {3: t["t_window"], 2: t["t_write"]})
    s.text(ROW_X[2] - 30, Y1 + BOX_H / 2 - 9, t["t_reply"], 11, SUB, anchor="middle", halo=True)
    mid = ROW_X[3] + BOX_W / 2
    s.arrow([(mid, Y1 + BOX_H), (mid, Y2 - 2)], t["t_send"], (mid + 10, (Y1 + BOX_H + Y2) / 2 + 4), anchor="start")
    s.arrow([(ROW_X[1] + BOX_W - 20, Y2), (ROW_X[2] + 20, Y1 + BOX_H + 2)], t["t_recall"],
            (ROW_X[2] - 6, (Y1 + BOX_H + Y2) / 2 + 6), anchor="start")
    s.arrow([(mid, Y2 + BOX_H), (mid, 432)])
    s.text(mid + 12, 440, t["t_out"], 12, SUB)
    return s.save()


def layers(lang):
    t = T[lang]
    band_h, gap, top = 58, 8, 22
    bottom = top + 7 * (band_h + gap) - gap
    s = Svg(f"layers.{lang}", 900, bottom + 50, t["layers_label"])
    for row, (code, name, pkgs, duty) in enumerate(reversed(t["layers"])):
        theme = LAYER_THEMES[6 - row]
        y = top + row * (band_h + gap)
        s.rect(30, y, 770, band_h, theme, r=10)
        s.text(48, y + 36, code, 20, THEMES[theme][2], "bold")
        s.text(88, y + 35, name, 14, INK, "bold", max_width=112)
        x = 212
        for p in pkgs:
            x += s.chip(x, y + 7, p, theme) + 6
        s.text(212, y + 48, duty, 12, SUB, max_width=570)
    s.arrow([(830, top + 4), (830, bottom - 4)])
    mid = (top + bottom) / 2
    s.add(f'<text x="856" y="{mid:.1f}" font-family="{FONT}" font-size="12.5" fill="{SUB}" text-anchor="middle" '
          f'transform="rotate(90 856 {mid:.1f})">{escape(t["l_dir"])} · {escape(t["l_check"])}</text>')
    s.text(30, bottom + 32, t["l_note"], 12.5, MUTED, max_width=840)
    return s.save()


def video(lang):
    t = T[lang]
    s = Svg(f"video.{lang}", 960, 430, t["video_label"])
    themes = ["video", "video", "gate", "video", "video", "video", "core", "core"]
    for i in range(4):
        title, tag, lines = t["vflow"][i]
        s.box(ROW_X[i], Y1, BOX_W, BOX_H, title, lines, themes[i], tag=tag, line_size=12)
    for i, col in zip(range(4, 8), (3, 2, 1, 0)):
        title, tag, lines = t["vflow"][i]
        s.box(ROW_X[col], Y2, BOX_W, BOX_H, title, lines, themes[i], tag=tag, line_size=12)
    s.arrow([(120, 28), (120, Y1 - 2)])
    s.text(132, 42, t["v_in"], 12, SUB)
    _row_arrows(s, {3: t["v_tidy"], 2: t["v_sync"], 1: None})
    # Live streams and long videos come in chunks: Act loops back to Slice for the next one.
    act, cut = ROW_X[3] + BOX_W / 2, ROW_X[1] + BOX_W / 2
    s.arrow([(act, Y1), (act, 46), (cut, 46), (cut, Y1 - 2)], dashed=True)
    s.text((act + cut) / 2, 40, t["v_next"], 11.5, SUB, anchor="middle", halo=True)
    s.arrow([(act, Y1 + BOX_H), (act, Y2 - 2)], t["v_watch"], (act + 10, (Y1 + BOX_H + Y2) / 2 + 4), anchor="start")
    pick = ROW_X[0] + BOX_W / 2
    s.arrow([(pick, Y2), (pick, Y1 + BOX_H + 2)], t["v_back"], (pick + 10, (Y1 + BOX_H + Y2) / 2 + 4),
            dashed=True, anchor="start")
    return s.save()


def code_map(lang):
    """Where one QQ turn runs in the code: the worker row, the agent row, and the hand-overs."""
    t = T[lang]
    xs, w, h, y1, y2 = [30, 270, 510, 750], 210, 116, 60, 270
    s = Svg(f"code-map.{lang}", 990, 456, t["code_label"])
    s.text(xs[1], 48, t["code_worker"], 12, MUTED, max_width=420)
    s.text(xs[1], 256, t["code_agent"], 12, MUTED, max_width=420)
    themes = ["qq", "qq", "qq", "qq", "gray", "core", "gate", "pet"]
    for i, (title, tag, lines) in enumerate(t["code"]):
        x, y = xs[i % 4], (y1 if i < 4 else y2)
        s.box(x, y, w, h, title, lines, themes[i], tag=tag, line_size=11, mono_lines=True)
    mid = [x + w / 2 for x in xs]
    s.arrow([(mid[0], 18), (mid[0], y1 - 2)])
    s.text(mid[0] + 12, 30, t["c_in"], 12, SUB)
    s.arrow([(mid[3], y1), (mid[3], 20)])
    s.text(mid[3] - 12, 30, t["c_out"], 12, SUB, anchor="end")
    for a in (0, 1):
        s.arrow([(xs[a] + w, y1 + h / 2), (xs[a + 1] - 2, y1 + h / 2)])
    for a in (0, 1, 2):
        s.arrow([(xs[a] + w, y2 + h / 2), (xs[a + 1] - 2, y2 + h / 2)])
    # Queue -> Claim goes through the shared turn state; Tools -> Deliver is the reply commit.
    s.arrow([(mid[2], y1 + h), (mid[2], 222), (mid[0], 222), (mid[0], y2 - 2)], dashed=True)
    s.arrow([(mid[3], y2), (mid[3], y1 + h + 2)])
    s.text((mid[0] + mid[2]) / 2, 214, t["c_state"].replace("\n", " · "), 11.5, SUB, anchor="middle", halo=True)
    for i, part in enumerate(t["c_send"].split("\n")):
        s.text(mid[3] + 10, 222 + i * 16, part, 11.5, SUB, halo=True)
    s.text(30, 426, t["c_diag"], 11.5, MUTED, max_width=930)
    return s.save()


if __name__ == "__main__":
    for lang in T:
        for draw in (overview, turn, layers, video, code_map):
            print(draw(lang).name)
    if TOO_WIDE:
        raise SystemExit("\n".join(TOO_WIDE))