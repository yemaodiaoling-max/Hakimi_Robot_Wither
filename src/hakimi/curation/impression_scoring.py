"""Settle one classified relationship event into impression scores, effects and the
social assessments that mirror them."""
import json,time

from hakimi.curation.impression_jobs import _own,_scope


def _recent_negative_count(db, scope, target, event_id, now, window_seconds=7 * 86400) -> int:
    row = db.execute(
        "SELECT COUNT(DISTINCT event_id) FROM impression_effects "
        "WHERE scope=? AND target=? AND affinity_delta < 0 AND event_id != ? "
        "AND updated BETWEEN ? AND ?",
        (scope, str(target), int(event_id), now - window_seconds, now - 120.0),
    ).fetchone()
    return int(row[0]) if row else 0


def _affinity_gained_today(db, scope, target, event_id, now) -> int:
    """Positive affinity already settled today (America/New_York, like the daily log)."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('America/New_York')
    day = datetime.fromtimestamp(now, zone).date()
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
    row = db.execute(
        "SELECT COALESCE(SUM(affinity_delta),0) FROM impression_effects "
        "WHERE scope=? AND target=? AND affinity_delta > 0 AND event_id != ? "
        "AND updated >= ? AND updated < ?",
        (scope, str(target), int(event_id), start.timestamp(), end.timestamp()),
    ).fetchone()
    return int(row[0]) if row else 0


def _daily_capped_affinity(db, scope, target, event_id, now, start, change, impact):
    """Limit ordinary affinity increases at high scores to the daily allowance."""
    from hakimi.social.affinity_curve import DAILY_CAP_START, DAILY_CAP_POINTS
    if change <= 0 or impact == 'major' or start < DAILY_CAP_START:
        return change, False
    room = max(0, DAILY_CAP_POINTS - _affinity_gained_today(db, scope, target, event_id, now))
    return (change, False) if change <= room else (room, True)


def _group_preference_question(db, row):
    from hakimi.memory.relationship_events import directed, packet
    from hakimi.social.preference_intent import parse

    intent = parse(row['text'], row['self_id'] if 'self_id' in row.keys() else None)
    if not intent:
        return False
    if not intent['followup']:
        return True
    recent = db.execute(
        "SELECT * FROM records WHERE session=? AND user_id=? AND kind='chat' AND state='active' "
        "AND at>=? AND (at<? OR (at=? AND id<?)) ORDER BY at DESC,id DESC LIMIT 8",
        (row['session'], row['user_id'], row['at'] - 120, row['at'], row['at'], row['id']),
    )
    for previous in recent:
        antecedent = parse(previous['text'], previous['self_id'] if 'self_id' in previous.keys() else None)
        if not antecedent:
            return False
        if not antecedent['followup']:
            return directed(packet(db, previous))
    return False


def _baseline(db,scope,target):
    saved=db.execute('SELECT * FROM impression_scores WHERE scope=? AND target=?',(scope,target)).fetchone()
    if saved:return dict(saved)
    sql="session LIKE 'group:%'" if scope=='groups' else 'session=?'
    args=[target]+([] if scope=='groups' else [scope])
    old=db.execute("SELECT * FROM social_assessments WHERE subject_id='hakimi' AND target_id=? AND "+sql+
                   " AND state!='deleted' AND ((provider='gemini' AND provenance='gemini_manual') OR (provider='dsh' AND provenance='dsh_assisted')) AND seed_id='' ORDER BY created_at DESC,id DESC LIMIT 1",args).fetchone()
    return {k:old[k] if old else None for k in ('affinity','closeness','confidence')}


def _projection(db,job,now):
    """Generic person notes gain a social view of the same immutable original."""
    existing=db.execute('SELECT id FROM social_assessments WHERE original_record_id=?',(job['record_id'],)).fetchone()
    if existing:return
    row=db.execute('SELECT * FROM memory_originals WHERE id=?',(job['original_id'],)).fetchone()
    provenance='gemini_manual' if row['provider']=='gemini' else 'dsh_assisted'
    old=db.execute("SELECT * FROM social_assessments WHERE subject_id='hakimi' AND target_id=? AND session=? AND relationship_type='人物印象' AND provider=? AND state='active' ORDER BY created_at DESC,id DESC LIMIT 1",
                   (job['target'],job['session'],row['provider'])).fetchone()
    cur=db.execute('''INSERT INTO social_assessments(request_id,subject_id,target_id,author,provider,provenance,
        impression,reason,relationship_type,original_record_id,created_at,session,version,supersedes_id)
        VALUES (?,'hakimi',?,?,?,?,?,'','人物印象',?,?,?,?,?)''',
        ('impression-event:'+str(row['id']),job['target'],row['provider'],row['provider'],provenance,row['text'],
         job['record_id'],job['noted_at'],job['session'],int(old['version'])+1 if old else 1,old['id'] if old else None))
    if old:db.execute("UPDATE social_assessments SET state='superseded',superseded_by=? WHERE id=?",(cur.lastrowid,old['id']))


def apply(db,job,packet,item,now, *, direction=None, allow_revision=False):
    from hakimi.memory.review_audit import record as audit
    from hakimi.memory import review_recovery
    execution_now=now
    scope=_scope(job['session']);target=job['target'];event=int(item['event_id'])
    recovery_kind='note' if job['record_id'] else job.get('review_source','daily')
    recovery_job=job.get('review_job',job.get('original_id') or event)
    recovery=review_recovery.load_metadata(db,recovery_kind,recovery_job)
    now=review_recovery.review_clock(db,recovery_kind,recovery_job,now)
    def reviewed(outcome, reason=''):
        from hakimi.memory.review_results import decision_details
        details=decision_details(job,item,outcome,reason)
        effect=db.execute('SELECT affinity_delta,closeness_delta,updated FROM impression_effects WHERE scope=? AND target=? AND event_id=?',(scope,target,event)).fetchone()
        if effect and effect['updated']==now and outcome in {'applied','revised','no_change'}:
            details['settled_effect']={'affinity':effect['affinity_delta'],'closeness':effect['closeness_delta']}
        audit(db,now,job=job.get('review_job',job.get('original_id') or ''),source=job.get('review_source','note' if job['record_id'] else 'daily'),event_id=event,message_id=event_row['origin'] if event_row else '',item=item,outcome=outcome,reason=reason,details=details)
        if recovery and recovery_kind in {'note','daily'}:
            status='source_unavailable' if reason=='source_unavailable' else 'already_reviewed' if reason=='recovery_already_settled' else 'done'
            explanation='原文证据已清理，本次补记未计分' if status=='source_unavailable' else '原事件已结算，本次仅补记零变化' if status=='already_reviewed' else '已按原复盘时间补记完成，未额外重复计分'
            review_recovery.complete_metadata(db,recovery_kind,recovery_job,execution_now,status,explanation)
        return outcome
    event_row=db.execute('SELECT * FROM records WHERE id=?',(event,)).fetchone()
    from hakimi.memory.relationship_policy import normalize_event, score_change
    from hakimi.memory import relationship_events
    direction=direction or (relationship_events.packet(db,event_row) if event_row else {})
    reactions = relationship_events.reaction_sources(db, event_row, direction.get('context', [])) if event_row else {'replies': [], 'notes': []}
    if job.get('original_id'):
        own_note = db.execute('SELECT text FROM memory_originals WHERE id=?', (job['original_id'],)).fetchone()
        if own_note and own_note['text'] and own_note['text'] not in reactions['notes']:
            reactions['notes'] = [own_note['text'], *reactions['notes']]
    item = normalize_event(item, event_row['text'] if event_row else '',
                           reply_texts=reactions['replies'], note_texts=reactions['notes'])
    note_row=db.execute('SELECT state FROM records WHERE id=?',(job['record_id'],)).fetchone() if job['record_id'] else {'state':'active'}
    if (not event_row or event_row['state'] in {'deleted','retracted','archived'} or not event_row['text'].strip()
            or not note_row or note_row['state'] in {'deleted','retracted'}):
        db.execute("UPDATE impression_jobs SET status='no_event',reason='原文在分类期间已删除或撤回' WHERE original_id=?",(job['original_id'],))
        return reviewed('skip','source_unavailable')
    from hakimi.memory import relationship_events
    direction=direction or relationship_events.packet(db,event_row)
    if recovery and not allow_revision and not review_recovery.eligible_event(db,event,recovery_kind,recovery_job):
        if job['original_id']:
            db.execute("UPDATE impression_jobs SET status='done',reason='already_reviewed' WHERE original_id=?",(job['original_id'],))
        return reviewed('duplicate','recovery_already_settled')
    old=db.execute('SELECT * FROM impression_effects WHERE scope=? AND target=? AND event_id=?',(scope,target,event)).fetchone()
    note=bool(job['record_id'] and job['original_id'])
    current=_baseline(db,scope,target)
    if job['record_id']:
        if not recovery:
            _projection(db,job,now)
        db.execute("UPDATE social_assessments SET affinity=?,closeness=?,confidence=? WHERE original_record_id=? AND subject_id='hakimi' AND seed_id=''",
                   (current['affinity'],current['closeness'],current['confidence'],job['record_id']))
    def finished(outcome, reason=''):
        db.execute("UPDATE impression_jobs SET status='done',event_id=?,verdict=?,reason=? WHERE original_id=?",
                   (event,item['valence'],str(reason or item['reason'])[:240],job['original_id']))
        return reviewed(outcome,reason)
    # Only this exact event can be revised; unrelated subsequent notes do not
    # change an earlier effect, and stale/replayed note operations are inert.
    unverified_cleared = bool(
        old
        and not old['original_id']
        and old['affinity_delta'] < 0
        and item.get('host_reaction_verified') is True
        and item.get('host_changes', (0, 0))[0] >= 0
    )
    if old:
        if not note and not unverified_cleared and (not allow_revision or old['original_id']):
            return finished('duplicate', 'note_priority' if old['original_id'] else 'already_settled')
        if old['original_id'] and note and not allow_revision:
            prior = db.execute('SELECT created_at FROM memory_originals WHERE id=?', (old['original_id'],)).fetchone()
            old_order = (prior[0] if prior else 0, int(old['original_id']))
            if int(job['original_id']) == int(old['original_id']) or (job['noted_at'], int(job['original_id'])) <= old_order:
                return finished('duplicate', 'note_already_reviewed_or_older')
    if old and not item['evidence']:
        return finished('no_change', 'missing_event_evidence_keep_prior')
    attributed = item.get('directed_to_hakimi') is True and str(event_row['user_id']) == str(target) and relationship_events.directed(direction)
    if not attributed:
        if not old and item.get('kind') == 'fact' and item['valence'] == 'neutral' and item['closeness'] == 'unchanged':
            return finished('no_change')
        if not (allow_revision and old and item.get('kind') == 'fact'):
            # Missing/ambiguous addressee never retracts a settled contribution.
            return finished('other_addressee', 'unconfirmed_addressee_keep_prior')
    if item.get('kind') != 'relationship':
        item = normalize_event(dict(item, event_type='personal_fact'), event_row['text']); changing = False
    if scope == 'groups' and any(change > 0 for change in item['host_changes']) and _group_preference_question(db, event_row):
        item = normalize_event(dict(item, event_type='routine_question'), event_row['text'])
        return finished('no_change', 'group_preference_question')
    from hakimi.memory.relationship_policy import escalate_negative_changes
    if item.get("host_changes", (0, 0))[0] < 0:
        if allow_revision and "repeat_negative_count" in item:
            repeat_neg = int(item["repeat_negative_count"])
        else:
            repeat_neg = max(int(item.get("repeat_negative_count") or 0),
                             _recent_negative_count(db, scope, target, event, now))
        item = dict(item, repeat_negative_count=repeat_neg)
        from hakimi.memory.relationship_policy import _event_policy
        base_changes, base_impact = _event_policy(
            item.get("event_type", "unknown"),
            item.get("host_evidence_verified") is True,
            item.get("reaction_type"),
            item.get("host_reaction_verified") is True,
            malicious=item.get("malicious") is True,
        )
        new_changes, new_impact = escalate_negative_changes(
            item.get("event_type", "unknown"),
            base_changes,
            base_impact,
            repeat_negative_count=repeat_neg,
            malicious=item.get("malicious") is True,
        )
        item["host_changes"] = new_changes
        item["host_impact"] = new_impact
        item["valence"] = "positive" if new_changes[0] > 0 else "negative" if new_changes[0] < 0 else "neutral"
        item["intensity"] = "strong" if new_impact == "major" else "ordinary" if any(new_changes) else "light"
        item["closeness"] = "closer" if new_changes[1] > 0 else "further" if new_changes[1] < 0 else "unchanged"
    changing = item['valence'] != 'neutral' or item['closeness'] != 'unchanged'
    if not old and changing:
        # Compare the movement the host can actually apply, including boundary
        # damping; a blocked closeness decrease must not defeat episode dedup.
        movement = [score_change(field, current[field] if current[field] is not None else anchor, item)
                    for field, anchor in (('affinity', 50), ('closeness', 0))]
        comparable = dict(item, valence='positive' if movement[0] > 0 else 'negative' if movement[0] < 0 else 'neutral',
                          closeness='closer' if movement[1] > 0 else 'further' if movement[1] < 0 else 'unchanged')
        if relationship_events.duplicate(db, scope, target, event_row, comparable):
            return finished('duplicate')
    if not changing and not note and not ((allow_revision or unverified_cleared) and old):
        return finished('no_change')
    desired = item['host_changes']
    scores={};deltas=[];daily_capped=False
    has_log_table = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='relationship_change_log'").fetchone())
    for field,anchor,change,oldfield in zip(('affinity','closeness'),(50,0),desired,('affinity_delta','closeness_delta')):
        before=current[field];start=max(0,min(100,(before if before is not None else anchor)-(old[oldfield] if old else 0)))
        change = score_change(field, start, item)
        if field == 'affinity':
            change, daily_capped = _daily_capped_affinity(
                db, scope, target, event, now, start, change, item.get('host_impact'))
        value=max(0,min(100,start+change))
        prior_before = before
        if old and allow_revision and has_log_table:
            log = db.execute(f"SELECT {field}_before FROM relationship_change_log WHERE scope=? AND target=? AND event_id=? AND revision=0", (scope, str(target), event)).fetchone()
            if log is not None:
                prior_before = log[0]
        scores[field]=value if (prior_before if allow_revision else before) is not None or change or any(desired) else None
        deltas.append(value-start)
    confidence=None if (scores['affinity'] is None and scores['closeness'] is None and not any(deltas)) else (max(current['confidence'] or 0,80) if any(deltas) else current['confidence'])
    db.execute('INSERT OR REPLACE INTO impression_scores VALUES (?,?,?,?,?)',(scope,target,scores['affinity'],scores['closeness'],confidence))
    db.execute('INSERT OR REPLACE INTO impression_effects VALUES (?,?,?,?,?,?,?,?,?)',
               (scope,target,event,*deltas,job['original_id'],item['valence'],item['reason'],now))
    from hakimi.memory.relationship_history import record as record_change
    record_change(db,job,item,current,scores,now,revision=bool(old))
    if not job['record_id']:
        db.execute("""INSERT OR IGNORE INTO social_assessments(request_id,subject_id,target_id,author,provider,provenance,impression,reason,relationship_type,created_at,session)
            SELECT ?,'hakimi',?,'dsh','dsh','dsh_assisted',?,?,'relationship_event',?,? WHERE NOT EXISTS(
            SELECT 1 FROM social_assessments WHERE subject_id='hakimi' AND target_id=? AND session=? AND state='active' AND seed_id='' AND ((provider='gemini' AND provenance='gemini_manual') OR (provider='dsh' AND provenance='dsh_assisted')))""",
            ('relationship-event:'+str(event),target,item['reason'],item['reason'],now,job['session'],target,job['session']))
    policy={'mode':'notebook_event' if job['record_id'] else 'relationship_event','evaluator':'program_event_policy_v3','classifier':job.get('reviewer','dsh'),'event_type':item['event_type'],'evidence':item['evidence'],'reaction_type':item['reaction_type'],'reaction_source':item['reaction_source'],'reaction_evidence':item['reaction_evidence'],'reaction_verified':item['host_reaction_verified'],'impact':item['host_impact'],'note_record_id':job['record_id'],'operation_at':job['noted_at'],
            'event_id':'M'+str(event),'valence':item['valence'],'intensity':item['intensity'],
            'closeness_tendency':item['closeness'],'event_effect':dict(zip(('affinity','closeness'),deltas)),
            'previous':current['affinity'],'applied':scores['affinity'],
            'delta':(scores['affinity'] if scores['affinity'] is not None else 50)-(current['affinity'] if current['affinity'] is not None else 50),
            'reason':item['reason']}
    if daily_capped:
        policy['affinity_daily_cap']='70分以上普通加分每天最多+1，今天已达上限，本次不再加分。'
    for key in ('review_model', 'review_reasoning_effort'):
        if key in job:policy[key]=job[key]
    sql="session LIKE 'group:%'" if scope=='groups' else 'session=?'
    args=[target]+([] if scope=='groups' else [scope])
    rows=db.execute("SELECT * FROM social_assessments WHERE subject_id='hakimi' AND target_id=? AND "+sql+
                    " AND state='active' AND seed_id=''",args).fetchall()
    for r in rows:
        if not _own(r):continue
        from hakimi.social.social_behavior import _evidence_survives
        ids=[event]
        for old_id in json.loads(r['evidence_record_ids']):
            if old_id in ids:continue
            old_row=db.execute('SELECT * FROM records WHERE id=?',(old_id,)).fetchone()
            if _evidence_survives(old_row,'group' if scope=='groups' else 'private',job['session'],target,now):ids.append(old_id)
            if len(ids)>=8:break
        stamps=[v[0] for v in db.execute('SELECT at FROM records WHERE id IN ('+','.join('?' for _ in ids)+')',ids)]
        dates=sorted({time.strftime('%Y-%m-%d',time.gmtime(v)) for v in stamps})
        db.execute('UPDATE social_assessments SET affinity=?,closeness=?,confidence=?,affinity_policy=?,evidence_record_ids=?,evidence_times=?,evidence_dates=? WHERE id=?',
                   (scores['affinity'],scores['closeness'],confidence,json.dumps(policy,ensure_ascii=False),json.dumps(ids),json.dumps(stamps),json.dumps(dates),r['id']))
    db.execute("UPDATE impression_jobs SET status='done',event_id=?,verdict=?,reason=? WHERE original_id=?",
               (event,item['valence'],item['reason'],job['original_id']))
    return reviewed('revised' if old else 'applied' if any(deltas) else 'no_change', ('affinity_daily_cap' if daily_capped else 'score_curve_no_movement') if changing and not any(deltas) else '')
