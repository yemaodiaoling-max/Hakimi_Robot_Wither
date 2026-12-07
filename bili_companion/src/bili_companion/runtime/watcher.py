"""Single-process watcher with interruptible capture and fenced model results."""
import argparse
import asyncio
import calendar
from dataclasses import replace
from datetime import timedelta
import json
import re
from pathlib import Path
import signal
import threading
import time

from bili_companion.domain import Scope
from bili_companion.cognition.live import BudgetPaused
from bili_companion.memory import MemoryStore
from bili_companion.policy.budget import AUTONOMOUS_VIDEO_ONLY, BudgetLedger, new_york_date
from bili_companion.policy.danmaku import ActionExecutor
from bili_companion.policy.video_comments import VideoCommentExecutor, sufficient_observation
from bili_companion.runtime.storage import Database
from bili_companion.runtime.retention import prune_activity, retained_observation_count
from bili_companion.runtime.diversity import candidates, exploration_required, topic
# Moved parts; re-exported here so existing imports keep working.
from bili_companion.runtime.watcher_state import STALE, WatchState
from bili_companion.runtime.watcher_errors import error_backoff, error_details
from bili_companion.runtime.watcher_budget import WatcherBudgetMixin
from bili_companion.runtime.watcher_capture import WatcherCaptureMixin
from bili_companion.runtime.watcher_videos import WatcherVideosMixin


class Watcher(WatcherCaptureMixin, WatcherVideosMixin, WatcherBudgetMixin):
    def __init__(self,config,platform,collector,engine,*,recorder_factory=None,clock=time.time):
        self.config,self.platform,self.collector,self.engine=config,platform,collector,engine
        self.clock=clock
        self.account=config['account_id']; self.room=str(config['priority_room'])
        if not str(self.room).isdigit():
            raise ValueError('priority_room must be a numeric Bilibili live room id')
        self.root=Path(config['state_dir']); self.root.mkdir(parents=True,exist_ok=True)
        self.database=Database(self.root/'watcher.sqlite3')
        self.state=WatchState(self.database,self.room)
        self.memory=MemoryStore(Database(config['native_database']))
        self.executor=ActionExecutor(self.database,self.memory,dict(allowed_rooms=[self.room],
            cooldown_seconds=max(90,config.get('cooldown_seconds',90)),hourly_danmaku_limit=min(12,config.get('hourly_danmaku_limit',12)),
            evidence_max_age_seconds=config.get('evidence_max_age_seconds',60),dry_run=not config.get('send_enabled',False)))
        self.comments=VideoCommentExecutor(self.database,self.memory,enabled=config.get('comments_enabled',False))
        from bili_companion.policy.comment_replies import CommentReplies
        self.comment_replies=CommentReplies(self.database,self.platform,self.engine,self.account,
            clock=self.clock,enabled=config.get('comment_replies_enabled',False))
        self.recorder_factory=recorder_factory
        self.recorder=None; self.recorder_epoch=None; self.recorder_offset=0
        self.cancel_capture=threading.Event()
        self.stop_event=asyncio.Event()
        self.wake_event=asyncio.Event()
        self.retired=set()
        self.video_target=None; self.video_target_epoch=None; self.video_target_at=0
        self.decision_enabled=True
        self.recorder_skips=0
        self.video_failures={}
        self.scene_gate=None
        if config.get('static_gate',True):
            from bili_companion.media.scene_gate import StaticSceneGate
            self.scene_gate=StaticSceneGate(live_cap=config.get('static_gate_live_cap_seconds',240),
                video_cap=config.get('static_gate_video_cap_seconds',360))
        self.next_retention_check=0
        def migrate(s):
            if s.get('runtime_version',0)<2:
                s['runtime_version']=2
                s['next_observation_at']=0  # Once-only pacing migration, never a ledger reset.
                for video in (s.get('video'),s.get('bookmark')):
                    if video:video.setdefault('observations',0)
            if config.get('budget_scope')==AUTONOMOUS_VIDEO_ONLY and s['live_session']:
                s['next_observation_at']=min(s['next_observation_at'],
                    self.clock()+config.get('live_observation_seconds',90))
        self.state.change(migrate)
        if hasattr(self.engine,'epoch_is_current'):self.engine.epoch_is_current=self.epoch_is_current

    def epoch_is_current(self,scope,session,epoch):
        current=self.state.snapshot()
        if current['watch_epoch']!=epoch:return False
        if scope.kind=='live_room':
            return current['state']=='WATCHING_PRIORITY_LIVE' and current['live_session']==session and scope.identity==self.room
        video=current.get('video') or {}
        return current['state']=='WATCHING_VIDEO' and video.get('bvid')==scope.identity and video.get('session_id')==session

    def log(self,kind,**details):
        self.state.log(kind,details,self.clock())

    def _refresh_presence(self):
        try:
            from bili_companion.integrations.autobiography import write_presence_snapshot
            write_presence_snapshot(self.database.path, self.root.parent / 'presence.json', now=self.clock())
        except Exception:
            pass

    def apply_status(self,status):
        previous=self.state.snapshot()['watch_epoch']
        def update(s):
            at=float(status.get('checked_at',self.clock()))
            if at<s['last_status_at']:
                return
            s['last_status_at']=at
            live=status.get('is_live')
            if live is True:
                session=str(status.get('live_session_id') or '')
                if not session:
                    s['offline_count']=0
                    return
                if s['live_session']!=session:
                    if s['video']:
                        s['bookmark'],s['video']=s['video'],None
                    s['live_session']=session; s['watch_epoch']+=1; s['live_position']=0
                    s['next_observation_at']=self.clock()
                s['offline_count']=0
                if s['state']!='PAUSED_BUDGET':
                    s['state']='WATCHING_PRIORITY_LIVE'
            elif live is False and s['live_session']:
                s['offline_count']+=1
                if s['offline_count']>=2:
                    s['live_session']=None; s['offline_count']=0; s['watch_epoch']+=1
                    s['video'],s['bookmark']=s['bookmark'],None
                    s['next_observation_at']=min(s['next_observation_at'],
                        self.clock()+self.config.get('video_observation_seconds',180))
                    if s['state']!='PAUSED_BUDGET':
                        s['state']='WATCHING_VIDEO' if s['video'] else 'BROWSING'
            else:
                s['offline_count']=0
        current=self.state.change(update)
        if current['watch_epoch']!=previous:
            self.cancel_capture.set()
            self.wake_event.set()
            self.log('target_changed',epoch=current['watch_epoch'],state=current['state'])
            self._refresh_presence()
        return current

    async def poll(self):
        try:
            status=await asyncio.to_thread(self.platform.live_status,self.room)
        except Exception as exc:
            status=dict(is_live=None,checked_at=self.clock())
            self.log('status_unknown',error_type=type(exc).__name__)
        return self.apply_status(status)

    async def monitor(self):
        while not self.stop_event.is_set():
            await self.poll()
            try:
                await asyncio.wait_for(self.stop_event.wait(),timeout=self.config.get('monitor_seconds',120))
            except TimeoutError:
                pass

    async def monitor_comments(self):
        while not self.stop_event.is_set():
            try:
                await asyncio.to_thread(self.comment_replies.poll,lambda:
                    self.config.get('comment_replies_enabled',False) and self.config.get('comments_enabled',False)
                    and not self.state.snapshot().get('live_session') and not self.stop_event.is_set())
            except Exception as exc:
                self.log('comment_read_unavailable',error_type=type(exc).__name__)
            try:await asyncio.wait_for(self.stop_event.wait(),timeout=60)
            except TimeoutError:pass

    async def fenced(self,function,*args,epoch,**kwargs):
        cost_kind=(('live' if args[1].kind=='live_room' else 'video') if function==self.engine.observe
            else 'video' if function==getattr(self.engine,'select_video',None) else None)
        task=asyncio.create_task(asyncio.to_thread(function,*args,**kwargs))
        while not task.done():
            if self.state.snapshot()['watch_epoch']!=epoch or self.stop_event.is_set():
                self.retired.add(task)
                def finish(t):
                    self.retired.discard(t)
                    try:
                        result=t.result()
                        if cost_kind:self.record_calls(result,cost_kind)
                        path=getattr(result,'path',None)
                        if path:
                            self.delete_clip(path)
                    except BaseException:
                        pass
                task.add_done_callback(finish)
                return STALE
            await asyncio.sleep(.05)
        result=await task
        if cost_kind:self.record_calls(result,cost_kind)
        if self.state.snapshot()['watch_epoch']!=epoch:
            path=getattr(result,'path',None)
            if path:self.delete_clip(path)
            return STALE
        return result

    def record_calls(self,result,kind):
        with self.database.connect(write=True) as db:
            for request_id in getattr(result,'request_ids',()):
                db.execute('INSERT OR IGNORE INTO watcher_calls VALUES (?,?)',(request_id,kind))
        if hasattr(self.engine,'role_events_for'):
            for event in self.engine.role_events_for(getattr(result,'request_ids',())):
                self.log('model_role',**event)
        child_status=getattr(result,'child_status','not_requested')
        if child_status!='not_requested':
            self.log('child_dispatch',role=getattr(result,'child_role',None),status=child_status)

    async def step(self):
        if self.clock()>=self.next_retention_check:
            result=prune_activity(self.database,self.clock(),scope='watcher')
            self.next_retention_check=(self.clock()+3600 if result['state']=='failed' else result['next_at'])
        s=self.state.snapshot(); epoch=s['watch_epoch']
        if s['state']=='PAUSED_BUDGET':
            # Recover a pause persisted by older versions. Admission checks
            # below still apply before any paid work.
            self.state.change(lambda current:current.update(paused_day=None,state=
                'WATCHING_PRIORITY_LIVE' if current['live_session'] else 'WATCHING_VIDEO' if current['video'] else 'BROWSING'))
            self.decision_enabled=True
            return 'retry_budget'
        if not s['live_session'] and not self.observation_due(s):
            self.state.change(lambda current:current.update(understanding_state='WAITING_VIDEO_BUDGET'))
            return 'waiting_video_budget'
        if not s['live_session'] and not s['video']:
            if not self.selection_round_affordable(s):
                self.state.change(lambda current:current.update(understanding_state='WAITING_VIDEO_BUDGET'))
                return 'waiting_video_budget'
            try:
                await self.choose_video(epoch)
            except BudgetPaused:
                return self.defer_budget(epoch)
            return 'selecting'
        duration=s['video'].get('duration') if s['video'] else None
        if duration and s['video']['position']>=duration-1:
            if duration>s['video']['position']:
                self.log('perception_gap',start=s['video']['position'],end=duration,reason='tail_under_one_second',epoch=epoch)
            self.end_video(s,'finished' if s['video'].get('observations',0)>0 else 'unavailable')
            return 'finished'
        chunk=None;attempted_observation=False
        try:
            chunk=await self.clip(s)
            if chunk is STALE:return 'stale_capture'
            if s['live_session']:
                # Segment completion jitters. Wait for a nearly due slot instead of losing a whole segment.
                delay = s.get('next_observation_at', 0) - self.clock()
                if 0 < delay <= 1:
                    await asyncio.sleep(delay)
                    if self.state.snapshot()['watch_epoch'] != epoch:return 'stale_observation'
            if not self.observation_due(s):
                self.state.change(lambda current:current.update(understanding_state='REDUCED_BUDGET_PACING'))
                self.log('perception_gap',epoch=epoch,start=chunk.start,end=chunk.end,
                    reason='budget_pacing',modality=chunk.modality)
                return 'sample_skipped'
            scope=Scope(self.account,'live_room' if s['live_session'] else 'video',
                self.room if s['live_session'] else s['video']['bvid'])
            gate_key=(scope.kind,scope.identity,chunk.session_id); gate_sig=None
            if self.scene_gate is not None:
                gate_started=time.monotonic()
                decision,gate_sig=await asyncio.to_thread(self.scene_gate.check,chunk,gate_key,
                    bool(s['live_session']),self.clock())
                if self.state.snapshot()['watch_epoch']!=epoch:return 'stale_observation'
                if decision.skip:
                    return self.static_skip(s,chunk,epoch,decision,time.monotonic()-gate_started)
            sample_started = self.clock()
            if s['video']:
                latest=self.state.snapshot()
                if latest['watch_epoch']!=epoch:return 'stale_observation'
                s=latest
            extra=dict(video_context=dict(bvid=s['video']['bvid'],position=s['video']['position'],
                observed_chunks=s['video'].get('observations',0),
                recent_comments=self.comments.recent_comments(self.account),
                comment_watch_eligible=sufficient_observation(
                    dict(s['video'],comment_chunks=s['video'].get('comment_chunks',0)+1,
                         comment_coverage=[*s['video'].get('comment_coverage',[]),[chunk.start,chunk.end]]))),recent_video_history=self.recent_video_history()) if s['video'] else {}
            if s['live_session'] and hasattr(self.platform, 'recent_live_danmaku'):
                try:
                    chat = await self.fenced(self.platform.recent_live_danmaku, self.room, epoch=epoch)
                    if chat is STALE:return 'stale_observation'
                    extra['live_context'] = chat
                except Exception:
                    # Public history is optional: its failure must not interrupt
                    # media observation or expose upstream response contents.
                    self.log('live_chat_unavailable', epoch=epoch)
            if s['live_session']:
                try:
                    extra['own_recent_danmaku'] = await asyncio.to_thread(
                        self.executor.recent, self.account, self.room)
                except Exception:
                    self.log('own_danmaku_unavailable', epoch=epoch)
            attempted_observation=True
            result=await self.fenced(self.engine.observe,chunk,scope,epoch,
                allow_decision=bool(self.decision_enabled if s['live_session'] else self.config.get('comments_enabled',False)),epoch=epoch,**extra)
            if result is STALE:return 'stale_observation'
            # Fencing and appends are synchronous on the event loop: no target
            # transition can interleave between this check and evidence commit.
            if self.state.snapshot()['watch_epoch']!=epoch:return 'stale_observation'
            if s['live_session']:
                self.log('live_decision',status=getattr(result,'live_decision_status','not_requested'),epoch=epoch)
            if not result.observation.evidence:
                self.log('empty_observation',epoch=epoch,status=result.status)
                raise ValueError('empty observation')
            for evidence in result.observation.evidence:
                if evidence.scope!=scope or evidence.session_id!=chunk.session_id:
                    raise ValueError('model evidence source mismatch')
                self.memory.append(evidence)
            if s['live_session'] and result.summary and result.summary_evidence_ids:
                ids={e.id for e in result.observation.evidence}
                if set(result.summary_evidence_ids)<=ids:
                    self.memory.revise(scope,result.summary,list(result.summary_evidence_ids))
            if s['video']:self.video_failures.pop(s['video']['bvid'],None)
            if result.status=='invalid_observation':raise ValueError('invalid observation')
            count,action=self.remember_video(s,result,chunk) if s['video'] else (0,'continue')
            self.log('observed',epoch=epoch,start=chunk.start,end=chunk.end,
                modality=chunk.modality,evidence_count=len(result.observation.evidence),status=result.status)
            self.state.change(lambda current:current.update(understanding_state='SAMPLED',last_error=None,
                last_observed_at=self.clock()))
            if gate_sig is not None:self.scene_gate.commit(gate_key,gate_sig,self.clock())
            self.schedule_observation(bool(s['live_session']), started_at=sample_started)
            if result.candidate and s['live_session']:
                outcome=await asyncio.to_thread(self.executor.dispatch,result.candidate,self.state.snapshot,
                    self.platform.send_danmaku,account_id=self.account,now=self.clock(),clock=self.clock)
                self.log('danmaku',outcome=outcome,epoch=epoch)
            if s['video']:
                comment_status=getattr(result,'comment_status','silent')
                if comment_status in {'silent','ready','expired','low_confidence','invalid','disabled'}:
                    self.log('video_comment_decision',status=comment_status,epoch=epoch)
                candidate=getattr(result,'comment_candidate',None)
                if candidate:
                    outcome=await asyncio.to_thread(self.comments.dispatch,candidate,self.state.snapshot,
                        self.platform.send_video_comment,account_id=self.account,clock=self.clock)
                    self.log('video_comment',outcome=outcome,epoch=epoch)
                # Dispatch while the observed target is still active; only then
                # apply skip/cap/end, with the same epoch fence as above.
                duration=self.state.snapshot().get('video') or {}
                end=duration.get('duration')
                if action=='skip':self.end_video(s,'skipped')
                elif end and chunk.end>=end-.2:self.end_video(s,'finished')
                elif count>=min(4,max(1,self.config.get('max_video_chunks',4))):self.end_video(s,'sampled')
            self._refresh_presence()
            return 'observed'
        except Exception as exc:
            if isinstance(exc,BudgetPaused):
                return self.defer_budget(epoch)
            if self.state.snapshot()['watch_epoch']!=epoch:return 'stale_capture'
            if attempted_observation:self.schedule_observation(bool(s['live_session']))
            self.video_target_epoch=None
            self.log('watch_error',**error_details(exc),epoch=epoch)
            self.state.change(lambda current:current.update(last_error=type(exc).__name__,understanding_state='UNAVAILABLE'))
            if s['live_session']:
                if chunk is None:await self.close_recorder()
            elif s['video']:
                bvid=s['video']['bvid']
                current=self.state.snapshot()['video'] or {}
                failures=current.get('failures',0)+1
                self.state.change(lambda value:value['video'].update(failures=failures)
                    if value['watch_epoch']==epoch and value['video'] else None)
                if failures>=3:
                    self.end_video(s,'unavailable')
            return 'error'
        finally:
            if chunk is not None and chunk is not STALE:self.delete_clip(chunk.path)

    async def run(self):
        await self.poll()
        monitor=asyncio.create_task(self.monitor())
        comments_monitor=asyncio.create_task(self.monitor_comments())
        consecutive_errors=0
        try:
            while not self.stop_event.is_set():
                try:
                    status=await self.step()
                except Exception as exc:
                    # Recommendation/selection errors occur before the per-clip
                    # handler; keep the monitor alive and apply the same backoff.
                    self.log('watch_error',**error_details(exc))
                    self.state.change(lambda current:current.update(last_error=type(exc).__name__,understanding_state='UNAVAILABLE'))
                    status='error'
                if status=='error':consecutive_errors+=1
                elif status in {'observed','sample_skipped','static_skip'}:consecutive_errors=0
                current=self.state.snapshot()
                delay=(error_backoff(consecutive_errors) if status=='error'
                    else 30 if status=='waiting_video_budget'
                    else self.config.get('chunk_seconds',30) if current['video'] and status in {'observed','sample_skipped','static_skip'}
                    else 1 if status not in {'error','paused_budget','selecting'} else 5)
                waiters=[asyncio.create_task(self.stop_event.wait()),asyncio.create_task(self.wake_event.wait())]
                try:await asyncio.wait(waiters,timeout=delay,return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in waiters:
                        if not task.done():task.cancel()
                    await asyncio.gather(*waiters,return_exceptions=True)
                    self.wake_event.clear()
        finally:
            self.stop_event.set()
            self.cancel_capture.set(); monitor.cancel()
            await asyncio.gather(monitor,comments_monitor,return_exceptions=True)
            await self.close_recorder()


def build(config):
    from bili_companion.platform.bilibili import BilibiliPlatform
    from bili_companion.media.capture import MediaCollector,LiveRecorder
    from bili_companion.cognition.gateway import GatewayClient
    from bili_companion.cognition.live import CognitionEngine
    from bili_companion.persona.loader import PersonaLoader
    from bili_companion.sync import SyncStore
    if (not 1<=config.get('chunk_seconds',30)<=30 or not 30<=config.get('monitor_seconds',120)<=120
            or config.get('live_observation_seconds',90)<60 or config.get('video_observation_seconds',180)<180):
        raise ValueError('invalid monitoring/capture/pacing interval')
    from bili_companion.cognition.profile import ActivatedProfile,load_profile
    from bili_companion.cognition.gateway import HYDROGEN
    from bili_companion.cognition.live import prices
    from bili_companion.cognition.routing import build_route, build_video_overlay, has_video_profiles
    if config.get('hydrogen_route') is not None:
        monthly,daily=ActivatedProfile.budgets(config,monthly_cap=96)
        client=None
        model_options={}
    elif config.get('vertex_model') == HYDROGEN:
        client=GatewayClient.for_hydrogen(config)
        monthly,daily=ActivatedProfile.budgets(config,monthly_cap=96)
        model_options=dict(observer_model=HYDROGEN,decider_model=HYDROGEN,price_resolver=prices,
            single_pass=True,max_output_tokens=1536,request_usd_limit='.04',
            call_provider='vertex' if has_video_profiles(config) else None,
            decision_interval=max(90,config.get('cooldown_seconds',90)))
    elif config.get('provider_profile'):
        profile=load_profile(config['provider_profile'])
        from bili_companion.cognition.openai_provider import OpenAICompatibleClient
        monthly,daily=profile.budgets(config)
        client=OpenAICompatibleClient(profile.base_url,api_key_file=profile.api_key_file,
            input_token_upper_bound=profile.raw['input_token_upper_bound'],media_mode=profile.raw['media_mode'],
            output_limit_parameter=profile.raw['output_limit_parameter'],reasoning_effort=profile.raw.get('reasoning_effort'))
        model_options=dict(observer_model=profile.observer_model,decider_model=profile.decider_model,
            price_resolver=profile.prices,child_roles_enabled=profile.raw['child_roles_enabled'],
            single_pass=profile.raw.get('single_pass',False),max_output_tokens=profile.raw['max_output_tokens'],
            request_usd_limit=profile.raw.get('per_request_usd_limit','.02'))
        if model_options['single_pass']:
            model_options['decision_interval']=max(90,config.get('cooldown_seconds',90))
    else:
        for field in ('gateway_key_file','gateway_ca_file'):
            if not Path(config[field]).is_file():raise ValueError('gateway file unavailable')
        monthly,daily=str(config.get('monthly_usd','10')),str(config.get('daily_usd','1'))
        from decimal import Decimal
        if not 0<Decimal(monthly)<=10 or not 0<Decimal(daily)<=1:
            raise ValueError('unverified deployment budget exceeds authorized limit')
        client=GatewayClient(config['gateway_key_file'],config['gateway_ca_file'])
        model_options={}
    PersonaLoader(config.get('persona_dir')).load()
    db=Database(Path(config['state_dir'])/'watcher.sqlite3')
    memory=MemoryStore(Database(config['native_database']))
    ledger=BudgetLedger(db,monthly=monthly,daily=daily,
        budget_scope=config.get('budget_scope'),lane='other')
    from bili_companion.cognition.video_budget import classify_budget_history
    classify_budget_history(ledger, config['state_dir'])
    budget_lanes={purpose:'autonomous_video' for purpose in (
        'video-selection','video-observe','video-child-expression','video-child-memory')}
    from bili_companion.policy.budget import micros
    ledger.reply_daily=micros(config.get('reply_daily_reserve_usd',0))
    bridge=SyncStore(Database(config['bridge_database']),endpoint='bilibili',
        local_id='hakimi-bilibili',peer_id='hakimi-qq')
    if config.get('hydrogen_route') is not None:
        engine=build_route(config,ledger,memory,persona_loader=PersonaLoader(config.get('persona_dir')),
            bridge_store=bridge,budget_lanes=budget_lanes)
    else:
        engine=CognitionEngine(client,ledger,memory,persona_loader=PersonaLoader(config.get('persona_dir')),
            bridge_store=bridge,budget_lanes=budget_lanes,**model_options)
        engine=build_video_overlay(config,engine)
    return Watcher(config,BilibiliPlatform(config['auth_state_dir']),MediaCollector(),engine,
        recorder_factory=LiveRecorder)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--status',action='store_true')
    args=parser.parse_args(); config=json.loads(Path(args.config).read_text(encoding='utf-8'))
    if args.status:
        print(json.dumps(WatchState(Database(Path(config['state_dir'])/'watcher.sqlite3'),str(config['priority_room'])).snapshot()))
        return
    watcher=build(config)
    async def serve():
        loop=asyncio.get_running_loop()
        for sig in (signal.SIGTERM,signal.SIGINT):
            try:loop.add_signal_handler(sig,watcher.stop_event.set)
            except (NotImplementedError,ValueError):pass
        await watcher.run()
    asyncio.run(serve())


if __name__=='__main__':main()
