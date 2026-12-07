"""Impression review jobs: schema, discovery of new person notes, recovery selection and the
evidence packet a note review reads."""
import json,os,re,time
from pathlib import Path

SCHEMA='''CREATE TABLE IF NOT EXISTS impression_jobs(
 original_id INTEGER PRIMARY KEY,record_id INTEGER,session TEXT,target TEXT,noted_at REAL,
 status TEXT DEFAULT 'pending',attempts INTEGER DEFAULT 0,next_attempt REAL DEFAULT 0,
 event_id INTEGER,verdict TEXT DEFAULT '',reason TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS impression_effects(
 scope TEXT,target TEXT,event_id INTEGER,affinity_delta INTEGER,closeness_delta INTEGER,
 original_id INTEGER,verdict TEXT,reason TEXT,updated REAL,PRIMARY KEY(scope,target,event_id));
 CREATE TABLE IF NOT EXISTS impression_scores(
 scope TEXT,target TEXT,affinity INTEGER,closeness INTEGER,confidence INTEGER,
 PRIMARY KEY(scope,target));'''


CURSOR='impression_events_v1'


LIVE={('gemini','gemini_manual'),('dsh','dsh_assisted')}


def initialize(base):
    """Start with future notebook operations; never rescore historical notes."""
    from hakimi.memory.memory_store import store
    with store(str(Path(base).resolve())).db() as db:
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO cursors(name,identity,offset) SELECT ?,?,COALESCE(MAX(id),0) FROM memory_originals",
                   (CURSOR,'notebook_events'))


def _scope(session):return 'groups' if session.startswith('group:') else session


def _own(row):return (row['provider'],row['provenance']) in LIVE and row['subject_id']=='hakimi' and not row['seed_id']


def discover(db,now):
    db.execute("""UPDATE impression_jobs SET status='pending' WHERE status='awaiting_projection'
        AND EXISTS(SELECT 1 FROM social_assessments s WHERE s.original_record_id=impression_jobs.record_id
                   AND s.subject_id='hakimi' AND s.seed_id='')""")
    db.execute("""UPDATE impression_jobs SET status='other_relation' WHERE status='awaiting_projection'
        AND EXISTS(SELECT 1 FROM social_assessments s WHERE s.original_record_id=impression_jobs.record_id
                   AND (s.subject_id!='hakimi' OR s.seed_id!=''))""")
    cursor=db.execute('SELECT offset FROM cursors WHERE name=?',(CURSOR,)).fetchone()[0]
    rows=db.execute('SELECT * FROM memory_originals WHERE id>? AND created_at<=? ORDER BY id LIMIT 100',
                    (cursor,now-20)).fetchall()
    for row in rows:
        if row['kind']=='person' and row['provider'] in {'gemini','dsh'} and not row['legacy']:
            projection=db.execute('SELECT * FROM social_assessments WHERE original_record_id=? ORDER BY id DESC LIMIT 1',
                                  (row['record_id'],)).fetchone()
            # The social writer saves the original before projecting its direction.
            if projection is None or _own(projection):
                status='awaiting_projection' if row['item_key'].startswith('关系印象·') and projection is None else 'pending'
                db.execute('INSERT OR IGNORE INTO impression_jobs(original_id,record_id,session,target,noted_at,status) VALUES (?,?,?,?,?,?)',
                           (row['id'],row['record_id'],row['session'],row['user_id'],row['created_at'],status))
        db.execute('UPDATE cursors SET offset=? WHERE name=?',(row['id'],CURSOR))


def _split(previous,current):
    prefix=len(os.path.commonprefix([previous,current]));a=previous[prefix:];b=current[prefix:]
    suffix=len(os.path.commonprefix([a[::-1],b[::-1]]))
    if suffix:a=a[:-suffix];b=b[:-suffix]
    return a,b


def _difference(previous,current):
    a,b=_split(previous,current)
    return ('删去：'+a[:400]+'\n写入：'+b[:1000]).strip()


def _without(text,part,label):
    """Show a note excerpt once: a span already given in full by note_change becomes a pointer."""
    return text.replace(part,label,1) if len(part)>len(label)+4 and part in text else text


def _clock(value):
    return time.strftime('%m-%d %H:%M',time.localtime(float(value)))


def _packet(db,job):
    from hakimi.social.social_base import _evidence_involves
    from hakimi.social.social_behavior import _evidence_survives
    row=db.execute('SELECT o.*,r.state,r.supersedes_id FROM memory_originals o JOIN records r ON r.id=o.record_id WHERE o.id=?',
                   (job['original_id'],)).fetchone()
    if not row or row['state'] in {'deleted','retracted'}:return None
    meta=json.loads(row['metadata']);previous=''
    prior=db.execute('SELECT text FROM memory_originals WHERE record_id=? ORDER BY id DESC LIMIT 1',(row['supersedes_id'],)).fetchone()
    if prior:previous=prior['text']
    evidence={}
    def add(r):
        if r and r['kind']=='chat' and r['session']==job['session'] and r['state'] not in {'deleted','retracted','archived'} and r['text'].strip():
            evidence[r['id']]=r
    for mid in meta.get('related_memory_ids',[])[:8]:
        value=str(mid).removeprefix('M')
        if value.isdigit():add(db.execute('SELECT * FROM records WHERE id=?',(int(value),)).fetchone())
    origin=str(meta.get('origin_message_id',''))
    if origin:add(db.execute("SELECT * FROM records WHERE session=? AND kind='chat' AND origin=? ORDER BY at DESC LIMIT 1",
                             (job['session'],origin)).fetchone())
    preferred=set(evidence)
    recent=db.execute("SELECT * FROM records WHERE session=? AND kind='chat' AND at BETWEEN ? AND ? AND state!='deleted' ORDER BY at DESC LIMIT 80",
                      (job['session'],job['noted_at']-900,job['noted_at'])).fetchall()
    for r in recent:
        if _evidence_involves(r,job['target'],db):add(r)
        if len(evidence)>=8:break
    anchors=[r for r in evidence.values() if _evidence_survives(r,'group' if job['session'].startswith('group:') else 'private',job['session'],job['target'],job['noted_at'])]
    if not anchors:return None
    anchors=sorted(anchors,key=lambda r:(r['id'] in preferred,r['at']),reverse=True)[:4]
    # Include the nearby conversation, but score only an actual target-linked event.
    for r in recent:
        if any(abs(r['at']-a['at'])<=45 for a in anchors):add(r)
        if len(evidence)>=10:break
    rows=sorted({r['id']:r for r in [*sorted(evidence.values(),key=lambda r:r['at'])[-6:],*anchors]}.values(),key=lambda r:r['at'])
    events=[]
    for r in rows:
        try:mentions=json.loads(r['direct_targets'] or '[]')
        except (ValueError,TypeError):mentions=[]
        mentions=mentions if isinstance(mentions,list) else []
        if not r['direct_targets']:mentions=re.findall(r'\[CQ:at,qq=(\d+)\]',r['text'])
        reply=db.execute("SELECT user_id FROM records WHERE kind='chat' AND session=? AND origin=? LIMIT 1",
                         (r['session'],r['reply_to'])).fetchone() if r['reply_to'] else None
        from hakimi.memory.relationship_events import reaction_sources
        reactions = reaction_sources(db, r)
        # The constant self_id is dropped; its occurrences become SELF, the name the review prompt uses.
        me=str(r['self_id'] or '')
        who=lambda value:'SELF' if me and str(value)==me else value
        event={'id':r['id'],'at':_clock(r['at']),'author':who(r['user_id']),'by_target':str(r['user_id'])==job['target'],
               'mentions':[who(v) for v in mentions],'reply_to':r['reply_to'],'reply_author':who(reply[0]) if reply else '',
               'reaction_replies':[text[:240] for text in reactions['replies']],'reaction_notes':[('〔见current_note〕' if len(text[-360:])>12 and text[-360:] in row['text'][-1000:] else text[-360:]) for text in reactions['notes']],
               'text':r['text'][:200]}
        events.append({k:v for k,v in event.items() if v or k in {'id','by_target'}})
    deleted,written=_split(previous,row['text'])
    note_tail=_without(row['text'][-1000:],written,'〔同写入〕') if len(written)<=1000 else row['text'][-1000:]
    old_tail=_without(previous[-300:],deleted,'〔同删去〕') if len(deleted)<=400 else previous[-300:]
    return {'id':job['original_id'],'written_at':_clock(job['noted_at']),
            'previous_note':old_tail,'note_change':_difference(previous,row['text']),
            'current_note':note_tail,'event_choices':[r['id'] for r in anchors],
            'events':events}


def _pending_recovery(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='review_recovery_jobs'").fetchone():return None
    row=db.execute("""SELECT r.* FROM review_recovery_jobs r
        LEFT JOIN impression_jobs n ON r.kind='note' AND n.original_id=CAST(r.job AS INTEGER)
        LEFT JOIN daily_event_jobs d ON r.kind='daily' AND d.source_id=CAST(r.job AS INTEGER)
        WHERE r.status='pending' AND ((n.status='pending' AND n.next_attempt<=?) OR
        (d.status='pending' AND d.next_attempt<=?)) ORDER BY r.original_review_at,r.id LIMIT 1""",(now,now)).fetchone()
    return dict(row) if row else None


def _recovery_daily_packet(db,event_id):
    from hakimi.memory.relationship_events import packet
    row=db.execute("SELECT * FROM records WHERE id=? AND state='active' AND text!=''",(event_id,)).fetchone()
    if not row:return None
    value=packet(db,row)
    value.update(message_id=row['origin'],source='daily',reply_to=row['reply_to'],text=row['text'][:420])
    value['context']=[dict(r,text=r['text'][:140]) for r in value.get('context',[])]
    reply=db.execute("SELECT id,user_id,at,text,state FROM records WHERE kind='chat' AND session=? AND origin=? LIMIT 1",(row['session'],row['reply_to'])).fetchone() if row['reply_to'] else None
    if reply and reply['state']=='active' and reply['text']:
        value['reply_context']={'id':reply['id'],'at':reply['at'],'text':reply['text'][:140]}
    return value
