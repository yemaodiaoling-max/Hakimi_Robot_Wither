"""Incremental notebook-to-event judgments; the chat models' prompts stay intact."""
import json,os,re,time
from pathlib import Path

# Job discovery and packets live in impression_jobs, score settlement in impression_scoring;
# both stay importable from here.
from hakimi.curation.impression_jobs import (  # noqa: F401
    CURSOR, LIVE, SCHEMA, _clock, _difference, _own, _packet, _pending_recovery,
    _recovery_daily_packet, _scope, _split, _without, discover, initialize)
from hakimi.curation.impression_scoring import (  # noqa: F401
    _affinity_gained_today, _baseline, _daily_capped_affinity, _projection,
    _recent_negative_count, apply)


def classify(packets,base,*,daily=(),historical=False):
    from hakimi.curation import review_runtime
    from hakimi.memory.daily_events import INSTRUCTION
    from hakimi.memory.relationship_policy import CLASSIFICATION_PROTOCOL
    task=(
        'Return one JSON object directly: {"items":[{"id":note id,"event_id":source id,"kind":"relationship",'
        '"directed_to_hakimi":true,"event_type":"类型","evidence":"原文片段",'
        '"reaction_type":"反应类型","reaction_source":"note","reaction_evidence":"笔记或回复片段","reason":"简述"}]}. '
        '按人物笔记变更对应的真实聊天事件定性，previous_note为背景，note_change为本次新增记录。'
        'event_id从event_choices选取；结合mentions、reply_author与邻近SELF发言核对作者和对话对象。'
        '目标本人与哈基米的互动标kind=relationship，单纯个人事实或群友互聊标kind=fact。'
    ) + CLASSIFICATION_PROTOCOL
    if not packets:
        task='Return one JSON object directly with items:[], 评估daily_messages，顶层包含daily_events与relationship_events。'+CLASSIFICATION_PROTOCOL
    if daily:task+=INSTRUCTION
    run_review=review_runtime.classify_sol if historical else review_runtime.classify
    return run_review(task+'\n'+json.dumps({'notes':packets,'daily_messages':list(daily)},
                        ensure_ascii=False,separators=(',',':')),base)


def _current_choice(value,choices,packets=()):
    if isinstance(value,bool):return None
    if isinstance(value,int) and value in choices:return value
    if isinstance(value,str):
        clean=value.strip().removeprefix('M')
        if clean.isdigit() and int(clean) in choices:return int(clean)
        found=[p['id'] for p in packets if str(p.get('message_id',''))==value.strip() and p['id'] in choices]
        if len(found)==1:return found[0]
    return None


def tick(base,now=None,*,runner=None,backfill=None):
    """Invoked by the existing five-minute maintenance tick; no extra daemon."""
    from hakimi.memory.memory_store import store
    from hakimi.memory import daily_events, relationship_events, review_recovery
    from hakimi.curation import review_backfill
    from hakimi.curation import review_runtime
    if runner is None and not review_runtime.is_enabled(base):
        return {'status':'idle','classified':0,'reason':'review_disabled'}
    real_time=now is None
    now=time.time() if real_time else now;index=store(str(Path(base).resolve()))
    if not backfill:
        initialize(base)
    job_status='backfill' if backfill else 'pending'
    with index.db() as db:
        if backfill:
            db.execute('BEGIN IMMEDIATE')
            if not review_backfill.current(db,backfill):
                return {'status':'idle','classified':0}
            recovery=review_recovery.load_metadata(db,backfill['kind'],backfill['job'])
            daily=[]
        else:
            from hakimi.memory.relationship_history import maintain
            maintain(db,now)
            discover(db,now)
            review_recovery.ensure_metadata(db)
            jobs=db.execute("""SELECT n.* FROM impression_jobs n WHERE n.status='pending' AND n.next_attempt<=?
                AND NOT EXISTS(SELECT 1 FROM review_recovery_jobs r WHERE r.kind='note' AND r.job=CAST(n.original_id AS TEXT))
                ORDER BY n.original_id LIMIT 4""",(now,)).fetchall()
            daily=daily_events.prepare(db,now,with_impressions=bool(jobs),exclude_recovery=True)
            recovery=_pending_recovery(db,now) if not jobs and not daily else None
        if recovery:
            jobs=db.execute("SELECT * FROM impression_jobs WHERE original_id=? AND status=?",(recovery['job'],job_status)).fetchall() if recovery['kind']=='note' else []
        packets=[];selected={}
        for row in jobs:
            job=dict(row)
            try:packet=_packet(db,job)
            except (ValueError,KeyError,TypeError) as exc:
                if not backfill:
                    db.execute("UPDATE impression_jobs SET status='error',reason=? WHERE original_id=?",(type(exc).__name__,job['original_id']))
                    continue
                packet=None
            if not packet:
                db.execute("UPDATE impression_jobs SET status='no_event',reason='本次时间窗口没有相关可读事件' WHERE original_id=?",(job['original_id'],))
                if recovery:review_recovery.complete_metadata(db,'note',job['original_id'],now,'source_unavailable','原文证据已清理，本次补记未计分')
                continue
            if recovery:
                packet['event_choices']=[eid for eid in packet['event_choices'] if review_recovery.eligible_event(db,eid,'note',job['original_id'])]
                if not packet['event_choices']:
                    db.execute("UPDATE impression_jobs SET status='done',reason='already_reviewed' WHERE original_id=?",(job['original_id'],))
                    review_recovery.complete_metadata(db,'note',job['original_id'],now,'already_reviewed','原事件已结算，本次仅补记零变化')
                    continue
            if packets and len(json.dumps([*packets,packet],ensure_ascii=False))>8500:break
            packets.append(packet);selected[job['original_id']]=job
        if recovery:
            daily=[]
            if recovery['kind']=='daily':
                ready=db.execute("SELECT 1 FROM daily_event_jobs WHERE source_id=? AND status=?",(recovery['job'],job_status)).fetchone()
                if ready:
                    source=_recovery_daily_packet(db,int(recovery['job']))
                    if source and review_recovery.eligible_event(db,source['id'],'daily',recovery['job']):daily=[source]
                    else:
                        status='already_reviewed' if source else 'source_unavailable'
                        db.execute("UPDATE daily_event_jobs SET status='done' WHERE source_id=?",(recovery['job'],))
                        review_recovery.complete_metadata(db,'daily',recovery['job'],now,status,'原事件已结算，本次仅补记零变化' if source else '原文证据已清理，本次补记未计分')
        if not packets and not daily:
            if backfill:
                review_backfill.finish(db,backfill)
            return {'status':'idle','classified':0}
    try:
        if backfill and not review_backfill.debit(index,backfill):
            return {'status':'idle','classified':0}
        result=runner(packets,base) if runner else (
            classify(packets,base,daily=daily,historical=True) if backfill else classify(packets,base,daily=daily))
        from hakimi.curation.review_runtime import reviewer_metadata
        review_metadata=reviewer_metadata(result)
        if daily and (not isinstance(result,dict) or 'daily_events' not in result):raise ValueError('missing_daily_events')
        items=result.get('items',[]) if isinstance(result,dict) else result
        daily_items=daily_events.validate(result.get('daily_events',[]),daily) if isinstance(result,dict) else []
        relation_items=[];rejected=[];relation_seen=set()
        daily_sources=[p for p in daily if p.get('source')!='prune']
        daily_choices={p['id'] for p in daily_sources}
        reported=result.get('relationship_events',[]) if isinstance(result,dict) else []
        reported=reported if isinstance(reported,list) else []
        for raw_item in reported[:12]:
            event=_current_choice(raw_item.get('event_id'),daily_choices,daily_sources) if isinstance(raw_item,dict) else None
            if event is None or event in relation_seen:
                rejected.append('REVIEW_INVALID_RELATIONSHIP_SOURCE');continue
            try:relation_items.extend(relationship_events.validate([dict(raw_item,event_id=event)],daily_sources))
            except (ValueError,TypeError,KeyError):
                rejected.append('REVIEW_INVALID_RELATIONSHIP_EVENT');continue
            relation_seen.add(event)
        if not isinstance(items,list):raise ValueError('invalid_classification')
        mapped={}
        for item in items[:12]:
            key=_current_choice(item.get('id'),set(selected)) if isinstance(item,dict) else None
            packet=next((p for p in packets if p['id']==key),None)
            event=_current_choice(item.get('event_id'),set(packet['event_choices']),packet['events']) if packet else None
            if key is None or key in mapped or event is None:
                rejected.append('REVIEW_INVALID_RELATIONSHIP_SOURCE');continue
            mapped[key]=dict(item,id=key,event_id=event,reason=str(item.get('reason',''))[:240])
        with index.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if backfill and not review_backfill.current(db,backfill):
                return {'status':'idle','classified':0}
            fresh=False
            active_ids={source['id'] for source in daily if db.execute(
                'SELECT 1 FROM daily_event_jobs WHERE source_id=? AND status=?',(source['id'],job_status)).fetchone()}
            daily=[source for source in daily if source['id'] in active_ids]
            daily_items=[item for item in daily_items if set(item['source_ids'])<=active_ids]
            relation_items=[item for item in relation_items if item['event_id'] in active_ids]
            for packet in packets:
                job=dict(selected[packet['id']],**review_metadata)
                state=db.execute('SELECT status FROM impression_jobs WHERE original_id=?',(job['original_id'],)).fetchone()
                if state and state[0]==job_status:
                    fresh=True
                    if packet['id'] in mapped:apply(db,job,packet,mapped[packet['id']],now)
                    else:
                        from hakimi.memory.review_audit import record as audit
                        review_at=review_recovery.review_clock(db,'note',job['original_id'],now)
                        audit(db,review_at,job=job['original_id'],source='note',outcome='skip',error_code='REVIEW_INVALID_RELATIONSHIP_SOURCE',reason='no matching event in current note choices',details=review_metadata)
                        db.execute("UPDATE impression_jobs SET status='done',reason='no_matching_event' WHERE original_id=?",(job['original_id'],))
                        review_recovery.complete_metadata(db,'note',job['original_id'],now,reason='原复盘输出未匹配当前事件，已补记未计分')
            for item in relation_items:
                source=next(p for p in daily if p['id']==item['event_id'])
                job={'session':source['session'],'target':str(source['author']),'record_id':None,'original_id':None,'noted_at':source['at'],'review_job':source['id'],'review_source':'daily'}
                job.update(review_metadata)
                apply(db,job,None,item,now)
            from hakimi.memory.review_audit import record as audit
            for code in rejected:
                failed_at=review_recovery.review_clock(db,recovery['kind'],recovery['job'],now) if recovery else now
                audit(db,failed_at,job=recovery['job'] if recovery else '',source=recovery['kind'] if recovery else 'maintenance',outcome='skip',error_code=code,details=review_metadata)
            reviewed_ids={i['event_id'] for i in relation_items}
            raw={event:i for i in reported if isinstance(i,dict) and (event:=_current_choice(i.get('event_id'),daily_choices,daily_sources)) is not None}
            for source in daily:
                if source['id'] not in reviewed_ids:
                    item=raw.get(source['id'],{})
                    if source.get('source')=='prune':
                        outcome='skip';reason='cleanup_only'
                    elif not item:
                        outcome='not_selected';reason='no representative relationship event selected'
                    elif item.get('kind')=='fact':
                        outcome='no_change';reason=item.get('reason','fact only')
                    elif item.get('directed_to_hakimi') is not True or not relationship_events.directed(source):
                        outcome='other_addressee';reason=item.get('reason','unconfirmed addressee')
                    else:
                        outcome='no_change';reason=item.get('reason','no relationship movement')
                    source_at=review_recovery.review_clock(db,'daily',source['id'],now)
                    audit(db,source_at,job=source['id'],source=source.get('source','daily'),event_id=source['id'],
                          message_id=source.get('message_id',''),item=item,outcome=outcome,reason=reason,details=review_metadata)
            if isinstance(result,dict):
                daily_at=review_recovery.review_clock(db,'daily',daily[0]['id'],now) if recovery and daily else now
                daily_events.apply(index,db,daily,daily_items,daily_at,status=job_status,update_cadence=not backfill)
                if recovery:
                    if not backfill:
                        db.execute("INSERT OR REPLACE INTO memory_meta VALUES ('daily_events_last_attempt',?)",(str(now),))
                    for source in daily:
                        if review_recovery.load_metadata(db,'daily',source['id'])['status']=='pending':
                            review_recovery.complete_metadata(db,'daily',source['id'],now,reason='已按原复盘时间补记完成，未额外重复计分')
            if backfill:
                review_backfill.finish(db,backfill)
            elif not recovery and (fresh or any(source['source']!='prune' for source in daily)):
                review_backfill.grant(db,base)
        return {'status':'completed','classified':len(packets),'daily_events':len(daily_items),'relationship_events':len(relation_items)}
    except Exception as exc:
        now=time.time() if real_time else now
        from hakimi.curation.review_runtime import error_code
        from hakimi.memory.review_audit import record as audit
        code=error_code(exc)
        with index.db() as db:
            if backfill:
                db.execute('BEGIN IMMEDIATE')
                if not review_backfill.current(db,backfill):
                    return {'status':'idle','classified':0}
            if recovery:
                failed_at=review_recovery.review_clock(db,recovery['kind'],recovery['job'],now)
                audit(db,failed_at,job=recovery['job'],source=recovery['kind'],outcome='error',error_code=code)
            else:audit(db,now,source='maintenance',outcome='error',error_code=code)
            if not backfill:
                for uid in selected:
                    db.execute("UPDATE impression_jobs SET attempts=attempts+1,next_attempt=? + CASE attempts WHEN 0 THEN 30 WHEN 1 THEN 120 ELSE 300 END,status=CASE WHEN attempts>=3 THEN 'error' ELSE 'pending' END,reason=? WHERE original_id=? AND status='pending'",
                               (now,code,uid))
                daily_events.failed(db,daily,now)
        from hakimi.features.codex_help import report_fault
        if not backfill:
            report_fault(base,'impression_events',code=code)
        return {'status':'error','reason':code}
