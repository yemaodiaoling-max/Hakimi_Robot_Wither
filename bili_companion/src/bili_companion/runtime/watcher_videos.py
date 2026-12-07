"""Watcher video choice, per-video history and memory, and ending a video."""
import json

from bili_companion.domain import Scope
from bili_companion.runtime.diversity import candidates, exploration_required, topic
from bili_companion.runtime.watcher_errors import error_details
from bili_companion.runtime.watcher_state import STALE


class WatcherVideosMixin:
    """Methods of Watcher that pick recommended videos and record what was watched."""

    async def choose_video(self,epoch):
        items=await self.fenced(self.platform.get_recommendations,limit=6,epoch=epoch)
        if items is STALE:return
        with self.database.connect() as db:
            seen={r[0] for r in db.execute("SELECT bvid FROM video_history WHERE status IN ('finished','skipped','sampled','unavailable')")}
            rows=db.execute("""SELECT h.summary, s.topic FROM video_history h LEFT JOIN video_selection_hints s
                ON h.bvid=s.bvid WHERE h.observations>0 AND h.summary!='' ORDER BY h.updated_at DESC LIMIT 8""").fetchall()
        labels=[r['topic'] or topic(dict(title=r['summary'])) for r in rows]
        explore=exploration_required(labels)
        popular=[]
        available=[i for i in items or [] if i.get('bvid') not in seen and topic(i)=='other']
        if len(available)<6 and hasattr(self.platform,'get_popular'):
            try:
                page=self.state.snapshot().get('exploration_page',1)
                self.state.change(lambda s:s.update(exploration_page=page%3+1))
                popular=await self.fenced(self.platform.get_popular,limit=20,page=page,epoch=epoch)
            except Exception as exc:
                self.log('exploration_source_unavailable',**error_details(exc))
            if popular is STALE:return
        items=candidates(items or [],popular,seen,explore)
        if explore and len(labels)>=2 and labels[0]==labels[1] and labels[0].startswith('category:'):
            items=[i for i in items if 'category:'+str(i.get('category_id') or i.get('category'))!=labels[0]]
        if not items:
            self.log('recommendations_exhausted')
            self.state.change(lambda s:s.update(next_observation_at=max(s.get('next_observation_at',0),self.clock()+120)))
            return
        choice=await self.fenced(self.engine.select_video,items,recent_video_history=self.recent_video_history(),epoch=epoch)
        if choice is STALE:return
        if choice.bvid is None:
            self.schedule_observation(False)
            self.log('video_selection_quiet')
            return
        item=next((item for item in items if item['bvid']==choice.bvid),None)
        if item is None:raise ValueError('selection outside actual recommendations')
        reason=str(choice.reason)[:240]
        def select(s):
            if s['watch_epoch']==epoch and not s['live_session']:
                s.update(video=dict(bvid=item['bvid'],title=str(item.get('title','') or '')[:120],position=0,duration=item.get('duration') or None,observations=0),
                         state='WATCHING_VIDEO',watch_epoch=epoch+1)
        self.state.change(select)
        with self.database.connect(write=True) as db:
            db.execute('''INSERT INTO video_history(bvid,selected_at,updated_at,selection_reason) VALUES (?,?,?,?)
                ON CONFLICT(bvid) DO UPDATE SET updated_at=excluded.updated_at,selection_reason=excluded.selection_reason''',
                (item['bvid'],self.clock(),self.clock(),reason))
        with self.database.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO video_selection_hints VALUES (?,?,?)',
                       (item['bvid'],('category:'+str(item.get('category_id') or item.get('category')))
                        if item['selection_topic']=='other' else item['selection_topic'],item.get('source','recommendations')))
        self.log('video_selected',bvid=item['bvid'],selection_topic=item['selection_topic'],exploration=explore)
        self._refresh_presence()

    def recent_video_history(self):
        with self.database.connect() as db:
            rows=db.execute("SELECT * FROM video_history WHERE observations>0 AND summary!='' ORDER BY updated_at DESC LIMIT 8").fetchall()
        records=[]
        for row in rows:
            coverage=json.loads(row['coverage'])
            if not coverage or not row['summary']:continue
            record=dict(bvid=row['bvid'],interest=row['interest'],summary=row['summary'][:160],coverage=coverage[-4:])
            if len(json.dumps([*records,record],ensure_ascii=False,separators=(',',':')))>1200:continue
            records.append(record)
        return records

    def remember_video(self,s,result,chunk):
        bvid=s['video']['bvid']
        evidence={e.id:e for e in result.observation.evidence}
        summary_ids=tuple(getattr(result,'summary_evidence_ids',()))
        summary=str(getattr(result,'summary',''))[:400] if summary_ids and set(summary_ids)<=set(evidence) else ''
        coverage=[dict(start=e.media_start,end=e.media_end,modality=e.modality) for e in evidence.values()
            if e.modality in {'audio','video','subtitle','mixed'}]
        interest=getattr(result,'interest','neutral')
        if interest not in {'high','neutral','low'}:interest='neutral'
        action=getattr(result,'next_action','continue')
        if action not in {'continue','skip'}:action='continue'
        with self.database.connect(write=True) as db:
            old=db.execute('SELECT * FROM video_history WHERE bvid=?',(bvid,)).fetchone()
            count=(old['observations'] if old else s['video'].get('observations',0))+1
            title=str(s['video'].get('title','') or '').strip()[:80]
            combined_summary='\n'.join(filter(None,((old['summary'] if old else ''),summary)))[-1200:]
            if title and combined_summary and f'《{title}》' not in combined_summary:
                prefix=f'《{title}》'
                combined_summary=prefix+combined_summary[:max(0,1200-len(prefix))]
            combined_coverage=(json.loads(old['coverage']) if old else [])+coverage
            combined_coverage=combined_coverage[-32:]
            all_ids=list(dict.fromkeys((json.loads(old['evidence_ids']) if old else [])+list(evidence)))
            db.execute('''INSERT INTO video_history VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(bvid) DO UPDATE SET updated_at=excluded.updated_at,observations=excluded.observations,
                interest=excluded.interest,decision=excluded.decision,summary=excluded.summary,
                coverage=excluded.coverage,evidence_ids=excluded.evidence_ids,status=excluded.status''',
                (bvid,old['selected_at'] if old else self.clock(),self.clock(),old['selection_reason'] if old else '恢复既有视频，理由不代表已观察',
                 count,interest,action,combined_summary,json.dumps(combined_coverage),json.dumps(all_ids),'continuing'))
        if summary and all_ids:
            scope=Scope(self.account,'video',bvid)
            note_id='video-summary:'+bvid
            with self.memory.database.connect() as db:
                previous=db.execute('SELECT revision FROM notes WHERE id=?',(note_id,)).fetchone()
            self.memory.revise(scope,combined_summary,all_ids,note_id=note_id,expected_revision=previous[0] if previous else 0)
        self.state.change(lambda current:current['video'].update(position=chunk.end,observations=count,session_id=chunk.session_id,failures=0,
                interest=interest,comment_chunks=current['video'].get('comment_chunks',0)+1,
                comment_coverage=[*current['video'].get('comment_coverage',[]),[chunk.start,chunk.end]])
            if current['watch_epoch']==s['watch_epoch'] and current['video'] else None)
        return count,action

    def end_video(self,s,status):
        if self.state.snapshot()['watch_epoch']!=s['watch_epoch']:return
        bvid=s['video']['bvid']
        with self.database.connect(write=True) as db:
            db.execute('''INSERT INTO video_history(bvid,selected_at,updated_at,selection_reason,status) VALUES (?,?,?,?,?)
                ON CONFLICT(bvid) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at''',
                (bvid,self.clock(),self.clock(),'恢复既有视频；状态不代表已观察',status))
        self.log('video_'+status,bvid=bvid)
        self.state.change(lambda current:current.update(video=None,state='BROWSING',watch_epoch=current['watch_epoch']+1)
            if current['watch_epoch']==s['watch_epoch'] else None)
        self._refresh_presence()
