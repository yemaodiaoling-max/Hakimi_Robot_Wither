# Background upkeep: relationship review, periodic state cleanup and the
# bridge heartbeat.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


async def relationship_review_loop():
    """Run foreground review and its independently bounded historical lane."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_relationship_review_foreground())
        tasks.create_task(_relationship_review_backfill())


async def _relationship_review_backfill():
    from hakimi.curation import review_backfill
    while True:
        try:
            result=await asyncio.to_thread(review_backfill.tick,BASE_DIR)
            delay=15 if result.get('status')=='idle' else 1
        except Exception:
            report_fault(BASE_DIR,'review_backfill',code='REVIEW_BACKFILL_FAILED')
            delay=30
        await asyncio.sleep(delay)


async def _relationship_review_foreground():
    """Event/due timers, with no speaking lock."""
    from hakimi.curation import post_reply_review, impression_events
    # No network request in recover; restored live windows remain open.
    try:
        await asyncio.to_thread(post_reply_review.recover,BASE_DIR,engine.conversation_scheduler,time.time())
    except Exception:
        report_fault(BASE_DIR,'post_reply_review',code='REVIEW_RECOVERY_FAILED')
    maintenance_due=time.time()
    while True:
        engine.reply_review_event.clear()
        maintenance_idle=False
        try:
            await asyncio.to_thread(post_reply_review.tick,BASE_DIR)
            now=time.time()
            retry_due=await asyncio.to_thread(post_reply_review.next_due,BASE_DIR,now,maintenance_only=True)
            if now>=maintenance_due or (retry_due is not None and retry_due<=now):
                result=await asyncio.to_thread(impression_events.tick,BASE_DIR)
                maintenance_idle=result.get('status')=='idle'
                # Keep the supervisor's existing compact status consumer intact.
                target=project_root(BASE_DIR)/'state'/'terra_watch'/'impression_results.json'
                target.parent.mkdir(parents=True,exist_ok=True)
                temp=target.with_suffix('.tmp')
                temp.write_text(json.dumps(dict(at=now,**result),ensure_ascii=False),encoding='utf-8')
                temp.replace(target)
                maintenance_due=time.time()+300
            due=await asyncio.to_thread(post_reply_review.next_due,BASE_DIR,time.time())
            delay=max(.1,min(maintenance_due-time.time(),(due-time.time()) if due is not None else 300))
            if maintenance_idle and delay<1:
                window_due=await asyncio.to_thread(post_reply_review.next_due,BASE_DIR,time.time(),window_only=True)
                if window_due is None or window_due>time.time():
                    delay=30
        except Exception:
            report_fault(BASE_DIR,'post_reply_review',code='REVIEW_LOOP_FAILED')
            delay=30
        try:
            await asyncio.wait_for(engine.reply_review_event.wait(),timeout=max(.1,delay))
        except asyncio.TimeoutError:
            pass


def _trim_jsonl_file(file_path: Path, keep_lines: int, trigger_lines: int, max_age_sec=None) -> int:
    """当 JSONL 文件行数超过 trigger_lines 时，滚动裁剪并仅保留最后 keep_lines 行。返回清理掉的行数。"""
    if not file_path.exists():
        return 0
    try:
        lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        kept = lines
        if max_age_sec is not None:
            kept = []
            cutoff = time.time()-max_age_sec
            for line in lines:
                try:
                    row = json.loads(line)
                    at = row.get('received_at',row.get('created_at',0))
                    if type(at) in (int,float) and at >= cutoff:
                        kept.append(line)
                except (ValueError,TypeError,AttributeError):
                    pass
        if len(lines) > trigger_lines or len(kept) < len(lines):
            kept = kept[-keep_lines:]
            removed = len(lines) - len(kept)
            file_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
            return removed
    except Exception as e:
        print(f"[清理异常] 裁剪 {file_path.name} 失败: {e}")
    return 0


def perform_periodic_cleanup(
    img_max_age_sec: int = 1800,
    ntqq_pic_max_age_sec: int = 2700,
    max_history_lines: int = 600,
    max_outbox_lines: int = 50,
) -> dict:
    """
    定期清理临时聊天记录与未被选为表情包的下载图片缓存：
    - 永久保留：memory.md, style_guide.md, config.json, stickers/* (含 stickers/collected/*),
      state/qzone_posts.jsonl, state/approval_requests.jsonl
    - 清理 1：state/img_cache/* 中超过 img_max_age_sec (默认30分钟) 的临时下载图片
      （已被哈基米选为表情包的图片已复制到 stickers/collected/，不受影响）
    - 清理 2：napcat 内部 NTQQ 缓存目录 (Pic / Video / Ptt / temp) 中超过 ntqq_pic_max_age_sec (默认45分钟) 的原始缓存文件
    - 清理 3：近期聊天缓存默认保留 600 条且不超过7天；原文索引另受记忆策略约束。
      outbox 是带持久化字节检查点的发送队列，运行中不得裁剪；需停机后统一归档并迁移检查点。
    """
    now = time.time()
    deleted_img_count = 0
    deleted_img_bytes = 0
    deleted_ntqq_count = 0
    deleted_ntqq_bytes = 0

    # 1. 清理 state/img_cache 中超过 30 分钟的临时图片
    if IMG_CACHE_DIR.exists():
        for p in IMG_CACHE_DIR.iterdir():
            if p.is_file():
                try:
                    st = p.stat()
                    if now - st.st_mtime > img_max_age_sec:
                        size = st.st_size
                        p.unlink(missing_ok=True)
                        deleted_img_count += 1
                        deleted_img_bytes += size
                except Exception:
                    pass

    # 2. 清理 NapCat / NTQQ 内部缓存目录中的过期临时媒体文件
    ntqq_base = BASE_DIR / "napcat" / "userdata" / "qq_data" / str(bot_identity.SELF_QQ) / "nt_qq" / "nt_data"
    napcat_temp = BASE_DIR / "napcat" / "temp"
    for cache_root in [ntqq_base / "Pic", ntqq_base / "Video", ntqq_base / "Ptt", napcat_temp]:
        if cache_root.exists():
            for p in cache_root.rglob("*"):
                if p.is_file():
                    try:
                        st = p.stat()
                        if now - st.st_mtime > ntqq_pic_max_age_sec:
                            size = st.st_size
                            p.unlink(missing_ok=True)
                            deleted_ntqq_count += 1
                            deleted_ntqq_bytes += size
                    except Exception:
                        pass

    # 3. 滚动裁剪临时聊天记录 JSONL
    memory_policy = load_config().get('memory_policy',{})
    days = float(memory_policy.get('recent_original_days',7))
    max_history_lines = max(100,int(memory_policy.get('hot_history_lines',max_history_lines)))
    try:
        from hakimi.memory.memory_store import store
        index = store(str(BASE_DIR))
        index.sync()  # Import the final complete rows before trimming the source cache.
        index.prune(now)
    except (OSError,sqlite3.Error) as exc:
        report_fault(BASE_DIR,'memory_cleanup',exc)
    # Optional bridge-side drain; the service's --db indexer is the primary path.
    try:
        from hakimi.memory.memory_store import store
        store(str(BASE_DIR)).index_pending_embeddings(limit=8)
    except (OSError, sqlite3.Error, ValueError):
        pass
    with HISTORY_IO_LOCK:
        trimmed_history = _trim_jsonl_file(INBOX_LOG, keep_lines=max_history_lines, trigger_lines=max_history_lines + 50,
                                          max_age_sec=days*86400)
    trimmed_outbox = 0  # Do not invalidate delivery_state.json's durable cursor.
    trimmed_sim = _trim_jsonl_file(SIM_INPUT_FILE, keep_lines=20, trigger_lines=40)

    total_mb = (deleted_img_bytes + deleted_ntqq_bytes) / (1024 * 1024)
    if deleted_img_count > 0 or deleted_ntqq_count > 0 or trimmed_history > 0 or trimmed_outbox > 0:
        print(
            f"[定时清理完成] 清理未收藏临时图 {deleted_img_count} 张 + NTQQ底层缓存 {deleted_ntqq_count} 个 "
            f"(释放 {total_mb:.2f} MB) | 裁剪过期聊天记录 {trimmed_history} 条 / 发送记录 {trimmed_outbox} 条"
        )
    return {
        "deleted_img_count": deleted_img_count,
        "deleted_ntqq_count": deleted_ntqq_count,
        "freed_mb": round(total_mb, 2),
        "trimmed_history": trimmed_history,
        "trimmed_outbox": trimmed_outbox,
        "trimmed_sim": trimmed_sim,
    }


async def auto_cleanup_loop():
    """后台定时清理协程：启动时立即执行一次，之后每 20 分钟自动巡检清理一次。"""
    await asyncio.sleep(2)
    while True:
        try:
            # Directory traversal/image cleanup must not pause WS ACKs or timers.
            await asyncio.to_thread(perform_periodic_cleanup)
        except Exception as e:
            report_fault(BASE_DIR, "cleanup_loop", e)
            print(f"[定时清理异常] {e}")
        await asyncio.sleep(1200)  # 每 20 分钟执行一次


async def bridge_heartbeat():
    offline_since = 0
    while True:
        offline_since = 0 if ACTIVE_WS_CLIENTS else (offline_since or time.time())
        path = STATE_DIR / "bridge_worker.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"at": time.time(), "pid": os.getpid(), "connected": bool(ACTIVE_WS_CLIENTS),
                                    "offline_since": offline_since}), encoding="utf-8")
        temp.replace(path)
        await asyncio.sleep(5)
