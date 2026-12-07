"""
QQ <-> Antigravity 桥接守护进程 (动态筛选 + 多模态图片缓存 + 持久发送检查点)

核心机制：
1. 【多模态图片自动落盘缓存与引用解析 (Image Cache & Reply Resolver)】：
   - 自动将群聊/私聊中的 `[CQ:image]` 通过 NapCat `get_image` 接口提取并转换为标准 RGB `.jpg` 存入白名单目录 `state/img_cache/`。
   - 自动解析 `[CQ:reply,id=...]` 引用消息（含被引用消息的文字或图片路径），让 `hakimi-flash` 直接用 `view_file` / `read_file` 即可看到群友发的任何图片或被 `@` 看的图！
2. 【优先级唤醒信标队列 (Trigger Queue + Waiting Handshake)】：
   - 采用内存优先级队列 `trigger_queue`（被 `@`/私聊高优插队，同群自动合并去重）+ `waiting.flag` 握手协议。
   - 多群触发会合并排队；唤醒队列仍在内存中，重启前需处理完积压。
3. 【统一本地会话调度】：
   - @/私聊即时进入优先队列，普通输入先积累上下文，再按价值与参与负担评分。
   - 同一公式判断相关续聊、群活跃时退让以及近期调用/发言/静默的衰减压力。
   - 本地评分不调用模型；旧巡检仅在关闭新调度时用于回退。

文件布局：本模块保留路径、状态、配置读写和 main()；其余代码按职责放在同目录的
daemon_*.py 中，由 _load_parts 在本模块命名空间里依次执行（共享全局状态，
测试仍可 patch bridge_daemon.<name>）：
- daemon_onebot.py：OneBot HTTP/反向 WebSocket、图片缓存与消息格式化、发件箱投递
- daemon_engine_attention.py / daemon_engine.py：DynamicHakimiEngine（评分、唤醒队列、学习群关注、回复复盘）
- daemon_directed.py：@/私聊提问的追问合并与即时唤醒
- daemon_dispatch.py：唤醒信标与触发队列发布
- daemon_ingress.py：接收事件、记录聊天历史与评分
- daemon_proactive.py：统一会话调度、旧巡检与冷场话题
- daemon_upkeep.py：关系复盘、定期清理与心跳
"""
from hakimi.core import bot_identity
from hakimi import paths

import asyncio
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from hakimi.transport import onebot_media, onebot_websocket
from hakimi.chat.image_permissions import register_cached_image
from hakimi.models.fallback_supervisor import coordinator_for, fallback_loop
from hakimi.bridge.participation_policy import (exploration_context_allowed,
                                  rank_exploration_candidates, reserve_exploration,
                                  study_reply_allowed, _policy_and_context,
                                  _read_attempts, _within_budget)
import websockets
from hakimi.bridge.delivery_guard import DeliveryGuard
from hakimi.bridge.conversation_scheduler import ConversationScheduler, enabled as adaptive_enabled
from hakimi.core.runtime_io import read_json_cached, invalidate
from hakimi.core.context_window import select_context
from hakimi.features.codex_help import report_fault, project_root
from hakimi.tools.bilibili_video import normalize_cards
from hakimi.tools.feeding import record_interaction
from hakimi.bridge.cold_topics import cold_store, MODE as COLD_MODE, settings as cold_settings

sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = paths.base()
CONFIG_PATH = BASE_DIR / "config.json"
STATE_DIR = BASE_DIR / "state"
IMG_CACHE_DIR = STATE_DIR / "img_cache"
STATE_DIR.mkdir(exist_ok=True)
IMG_CACHE_DIR.mkdir(exist_ok=True)

INBOX_LOG = STATE_DIR / "chat_history.jsonl"
PENDING_TRIGGER = STATE_DIR / "pending_trigger.json"
WAITING_FLAG = STATE_DIR / "waiting.flag"
OUTBOX_FILE = STATE_DIR / "outbox.jsonl"
SIM_INPUT_FILE = STATE_DIR / "simulate_in.jsonl"
ONLINE_STATUS_FILE = STATE_DIR / "qq_online.json"

HTTP_API = "http://127.0.0.1:3000"
ACTIVE_WS_CLIENTS: dict = {}
PENDING_ACKS: dict = {}
INCOMING_EVENTS = asyncio.Queue(maxsize=2000)
RECENT_EVENT_IDS: OrderedDict = OrderedDict()
DELIVERY_STATE_FILE = STATE_DIR / "delivery_state.json"
STUDY_ATTENTION_SECONDS = 150
MAX_FOLLOWUP_SOURCES = 12
HISTORY_IO_LOCK = threading.RLock()


def load_config() -> dict:
    return read_json_cached(CONFIG_PATH)


def save_config(cfg: dict):
    temporary = CONFIG_PATH.with_suffix(".runtime.tmp")
    temporary.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(CONFIG_PATH)
    invalidate(CONFIG_PATH)


def _load_parts(*names):
    """Run the named sibling files, in order, in this module's namespace.

    The daemon's functions share module state (paths, queues, ``engine``) and
    tests patch it as ``bridge_daemon.<name>``; running the parts here keeps
    that one namespace while each responsibility lives in its own file.
    """
    for name in names:
        part = Path(__file__).with_name(name + ".py")
        exec(compile(part.read_text(encoding="utf-8"), str(part), "exec"), globals())


_load_parts("daemon_onebot", "daemon_engine_attention", "daemon_engine")

engine = DynamicHakimiEngine()
LAST_WAKE_WAS_PROACTIVE = False

_load_parts("daemon_directed", "daemon_dispatch", "daemon_ingress",
            "daemon_proactive", "daemon_upkeep")


async def main():
    cfg = load_config()
    host = cfg["onebot"].get("ws_reverse_host", "127.0.0.1")
    port = cfg["onebot"].get("ws_reverse_port", 8080)
    # Establish the old-outbox baseline before any new generation can commit.
    DeliveryGuard(DELIVERY_STATE_FILE, OUTBOX_FILE, cfg.get("delivery_policy", {}))
    coordinator = coordinator_for(BASE_DIR, cfg)
    if PENDING_TRIGGER.exists() and coordinator.snapshot().get("status") == "idle":
        try:
            previous = json.loads(PENDING_TRIGGER.read_text(encoding="utf-8"))
            created = time.mktime(time.strptime(previous["timestamp"], "%Y-%m-%d %H:%M:%S"))
            if 0 <= time.time() - created <= 600:
                coordinator.publish(previous)
        except (OSError, ValueError, KeyError, TypeError):
            print("[旧信标未恢复] 缺少可验证的有效时间；未自动发送")

    restore_directed_turns(coordinator)
    if adaptive_enabled(cfg):
        engine.conversation_scheduler.restore(BASE_DIR, time.time())
        engine.restore_listening_unread()
        if not engine.conversation_scheduler.healthy:
            print("[统一会话调度] 调度状态异常，主动参与暂停，明确提问仍可提交")
    restored = engine.restore_recent_study_unread(cfg)
    if restored:
        print(f"[学习群未读恢复] {restored} 条新鲜真人消息进入普通巡检候选；未直接唤醒或发送")

    print("=== QQ <-> Antigravity 桥接与【动态引擎 + 多模态图片缓存 + 带确认的持久发送队列】已启动 ===")
    print(f"1. OneBot 反向 WebSocket 监听地址: ws://{host}:{port}/onebot/v11/ws")
    async with websockets.serve(onebot_ws_handler, host, port):
        await asyncio.gather(
            watch_simulation_and_outbox(),
            incoming_event_loop(),
            random_window_peek_loop(),
            auto_cleanup_loop(),
            fallback_loop(load_config),
            bridge_heartbeat(),
            relationship_review_loop(),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        report_fault(BASE_DIR, "legacy_bridge", exc, code="process_crash")
        raise
