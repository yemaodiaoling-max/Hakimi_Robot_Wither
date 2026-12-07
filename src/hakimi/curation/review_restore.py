"""Rebuild historical review context: a job's original review time and a failed reply
window's confirmed sends, read back from the outbound journals."""
import hashlib
import json
from pathlib import Path


def _journal(base,name):
    path=Path(base)/'state'/name
    if not path.exists():return []
    rows=[]
    for line in path.read_text(encoding='utf-8').splitlines():
        try:row=json.loads(line)
        except ValueError:continue
        if isinstance(row,dict):rows.append(row)
    return rows


def _original_time(db,kind,job,fallback,event_id=None):
    source='window' if kind=='window' else kind
    at=db.execute('SELECT MIN(at) FROM relationship_review_audit WHERE source=? AND job=?',
                  (source,str(job))).fetchone()[0]
    if at is None and event_id is not None:
        at=db.execute('SELECT MIN(at) FROM relationship_review_audit WHERE event_id=?',(event_id,)).fetchone()[0]
    return (at,'first_matching_audit') if at is not None else (fallback,'original_job_time')


def _window_context(db,window,outbox,sent):
    matches=[]
    for out in outbox:
        if out.get('session_key')!=window['session']:continue
        for i,segment in enumerate(out.get('segments',[])):
            receipt=str(out.get('reply_id',''))+':'+str(i)
            if hashlib.sha256((window['session']+':'+receipt).encode()).hexdigest()[:24]==window['id']:
                matches.append((out,i))
    if len(matches)!=1:return None
    first=db.execute("SELECT MIN(at) FROM relationship_review_audit WHERE source='window' AND job=?",(window['id'],)).fetchone()[0]
    following=db.execute('SELECT MIN(created_at) FROM reply_review_windows WHERE session=? AND created_at>?',
                         (window['session'],window['created_at'])).fetchone()[0]
    ends=[at for at in (first,following) if at is not None]
    if not ends:return None
    end=min(ends)
    confirmed=[s for s in sent if s.get('session_key')==window['session']
               and window['created_at']-.05<=s.get('at',0)<end]
    replies=[];humans=[];used=set()
    for s in sorted(confirmed,key=lambda r:r['at']):
        candidates=[]
        for out in outbox:
            if out.get('session_key')!=window['session'] or out.get('trigger_id')!=s.get('trigger_id'):continue
            for i,segment in enumerate(out.get('segments',[])):
                receipt=str(out['reply_id'])+':'+str(i)
                if isinstance(segment,str) and segment==s.get('text') and receipt not in used:
                    candidates.append((out,i,receipt))
        if not candidates:
            owners=[out for out in outbox if out.get('session_key')==window['session'] and out.get('trigger_id')==s.get('trigger_id')]
            all_sent=sorted([row for row in sent if row.get('session_key')==window['session'] and row.get('trigger_id')==s.get('trigger_id')],key=lambda row:row['at'])
            if len(owners)==1 and len(all_sent)==len(owners[0].get('segments',[])):
                # Transport can remove CQ mention markup; confirmed send order
                # binds the receipt while actual text still comes only from sent.
                index=next((i for i,row in enumerate(all_sent) if row is s),None)
                if index is not None:
                    out=owners[0];receipt=str(out['reply_id'])+':'+str(index)
                    if receipt not in used:candidates=[(out,index,receipt)]
        if len(candidates)!=1:
            # Repeated equal bubbles of one reply are resolved by segment order.
            if not candidates or len({c[0]['reply_id'] for c in candidates})!=1:continue
            candidates.sort(key=lambda c:c[1])
        out,i,receipt=candidates[0];used.add(receipt)
        replies.append({'receipt':receipt,'message_id':str(s.get('message_id','')),
                        'speaker':'SELF','at':s['at'],'text':str(s.get('text',''))[:240],
                        'reply_to':[str(out['reply_target_id'])] if out.get('reply_target_id') else []})
        target=out.get('reply_target_id')
        if target:
            row=db.execute("SELECT id FROM records WHERE kind='chat' AND session=? AND origin=? AND state='active' AND text!='' ORDER BY at DESC LIMIT 1",
                           (window['session'],str(target))).fetchone()
            if row and row['id'] not in humans:humans.append(row['id'])
    first_receipt=matches[0][0]['reply_id']+':'+str(matches[0][1])
    if first_receipt not in used or not humans:return None
    return {'human_ids':humans,'replies':replies[-8:]}


def restore_window(db,base,window):
    """Rebuild only from matching outbound receipts and confirmed sends."""
    context=_window_context(db,window,_journal(base,'outbox.jsonl'),_journal(base,'sent_messages.jsonl'))
    if context is None:
        return None
    origins=[]
    for event in context['human_ids']:
        row=db.execute('SELECT origin FROM records WHERE id=?',(event,)).fetchone()
        if row and row[0]:
            origins.append(str(row[0]))
    return {'human_ids':json.dumps(origins),'replies':json.dumps(context['replies'],ensure_ascii=False)}
