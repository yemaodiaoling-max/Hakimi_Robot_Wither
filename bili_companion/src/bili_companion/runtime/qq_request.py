"""Synchronous QQ-delegated viewing; no watcher state or public sends.

Each real A/V sample uses the activated watcher's single-pass perception. The
call store tracks request lifecycle while spending is recorded in the shared budget.
"""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextvars import ContextVar
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request
import urllib.error

from bili_companion.domain import Scope
from bili_companion.cognition.qq_summary import (FEEDBACK_INSTRUCTION, FEEDBACK_REVISION,
    SummaryValidationError, extract_feedback_frame, feedback_data, normalize_feedback, validate_feedback)
from bili_companion.memory import MemoryStore
from bili_companion.runtime.storage import Database
# Moved parts; re-exported here so existing imports and patches keep working.
from bili_companion.runtime.qq_request_store import QQCallStore
from bili_companion.runtime.qq_request_media import (
    MAX_RESOLUTION_RECOVERIES, MEDIA_RESOLVER_REVISION, RECOVERY_BACKOFF_SECONDS, RESOLUTION_RETRY_DELAYS,
    VIEW_REVISION, _owner_alive, _transient_resolution, coverage_state, intervals, timeline_order,
    video_identity)
from bili_companion.runtime.qq_request_diagnostics import (
    CALL_STAGES, DIAGNOSTIC_TOKEN, DIAGNOSTICS_MAX_BYTES, _diagnostic_token, finalize_diagnostics,
    note_diagnostics)
from bili_companion.runtime.qq_request_summary import QQSummaryMixin


class QQVideoRequests(QQSummaryMixin):
    def __init__(self, database, memory, platform, collector, engine, *, clock=time.time,
                 engine_factory=None,max_workers=2,monotonic=time.monotonic,
                 feedback_engine_factory=None, observation_route='', feedback_fallback_factory=None):
        self.database, self.memory, self.platform = database, memory, platform
        self.collector, self.engine, self.clock = collector, engine, clock
        self.engine_factory=engine_factory
        self.max_workers=min(2,max(1,int(max_workers))) if engine_factory else 1
        self.monotonic=monotonic
        self.feedback_engine_factory = feedback_engine_factory
        self.feedback_fallback_factory = feedback_fallback_factory if feedback_engine_factory else None
        self.observation_route = observation_route
        if Path(engine.ledger.database.path).resolve() != Path(database.path).resolve():
            raise ValueError('QQ calls must use the isolated request database')
        if Path(memory.database.path).resolve() == Path(database.path).resolve():
            raise ValueError('native memory must be separate from QQ requests')
        with database.connect(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS qq_requests (
                id TEXT PRIMARY KEY,url_hash TEXT NOT NULL,state TEXT NOT NULL,
                created REAL NOT NULL,updated REAL NOT NULL,result TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS qq_request_recovery (
                request_id TEXT PRIMARY KEY,recoveries INTEGER NOT NULL,
                retry_after REAL NOT NULL,owner_pid INTEGER)''')
            db.execute('''CREATE TABLE IF NOT EXISTS qq_public_observations (
                source TEXT PRIMARY KEY, expires REAL NOT NULL, observation TEXT NOT NULL)''')
        with memory.database.connect(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS qq_viewing_sources (
                request_id TEXT PRIMARY KEY,source TEXT NOT NULL,bvid TEXT,session TEXT,
                evidence_ids TEXT NOT NULL,observed REAL NOT NULL,part INTEGER NOT NULL)''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(qq_viewing_sources)')}
            if 'part' not in columns:
                db.execute('ALTER TABLE qq_viewing_sources ADD COLUMN part INTEGER NOT NULL DEFAULT 1')

    def _checkpoint(self,request_id,result,*,state='running'):
        if result.get('duration'):
            result.update(coverage_state(result['duration'],result['sampled_intervals']))
        result['summaries'].sort(key=lambda item:item['start'])
        result['sampled_intervals'].sort(key=lambda item:item['start'])
        result['evidence'].sort(key=lambda item:(item['media_start'],item['media_end']))
        result['status']='partial' if result['evidence'] else 'unavailable'
        with self.database.connect(write=True) as db:
            db.execute('UPDATE qq_requests SET state=?,updated=?,result=? WHERE id=?',
                (state,self.clock(),json.dumps(result,ensure_ascii=False),request_id))

    @staticmethod
    def _has_model_calls(db,request_id):
        for table in ('qq_model_calls','qq_request_calls'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                if db.execute('SELECT 1 FROM '+table+' WHERE owner=? LIMIT 1',(request_id,)).fetchone():return True
        return False

    def _resolve(self,operation,stage,request_id,result,deadline):
        """Retry reads only, with backoff; no model or publication is repeated."""
        for attempt in range(len(RESOLUTION_RETRY_DELAYS)+1):
            result.setdefault('resolution_attempts',{})[stage]=attempt+1
            try:return operation()
            except Exception as exc:
                report={'error_stage':stage,'error_type':type(exc).__name__,
                    'error_detail':getattr(exc,'code',None),'http_status':getattr(exc,'code',None) if isinstance(exc,urllib.error.HTTPError) else None,
                    'error_features':getattr(exc,'features',())}
                if attempt>=len(RESOLUTION_RETRY_DELAYS) or not _transient_resolution(report):raise
                delay=RESOLUTION_RETRY_DELAYS[attempt]
                if deadline-self.monotonic()<=delay+42:raise  # One extractor call is bounded at 40s.
                with self.database.connect() as db:
                    if self._has_model_calls(db,request_id):raise
                time.sleep(delay)

    def _segment(self,request_id,index,target,scope,directory,offset,duration,stop_at,cancel):
        engine=self.engine_factory() if self.engine_factory else self.engine
        remaining=stop_at-self.monotonic()
        if remaining<2 or cancel.is_set():raise TimeoutError('viewing_deadline')
        chunk=self.collector.capture(target,Path(directory)/str(index),duration=duration,offset=offset,cancel_event=cancel)
        try:
            remaining=stop_at-self.monotonic()
            if remaining<=1 or cancel.is_set():raise TimeoutError('viewing_deadline')
            timeout=min(90,remaining-.5)
            if hasattr(engine, 'set_call_timeout'):
                engine.set_call_timeout(timeout)
            elif hasattr(engine.client,'timeout'):
                engine.client.timeout=timeout
            token=engine.ledger.owner.set(request_id)
            try:
                perceived=engine.observe(chunk,scope,0,allow_decision=False,video_context={
                    'title':target.title,'comment_watch_eligible':False,'continuous_viewing':True,
                    'position':offset,'total_duration':target.duration})
            finally:engine.ledger.owner.reset(token)
            if not perceived.observation.evidence:
                failure=ValueError('no_grounded_observation');failure.request_ids=perceived.request_ids
                raise failure
            return chunk,perceived
        finally:Path(chunk.path).unlink(missing_ok=True)

    def _remember_segment(self,request_id,index,target,scope,page,chunk,perceived,result):
        for evidence in perceived.observation.evidence:
            if evidence.scope!=scope or evidence.session_id!=target.session_id:
                raise ValueError('evidence_source_mismatch')
            self.memory.append(evidence);result['evidence'].append(asdict(evidence))
        ids=[e.id for e in perceived.observation.evidence]
        summary=perceived.summary if perceived.summary_evidence_ids else '；'.join(e.text for e in perceived.observation.evidence)
        self.memory.revise(scope,('QQ按需观看（连续）《'+target.title+'》P'+str(page)+'：'+summary)[:2000],
            ids,note_id='qq-view-'+request_id+'-'+str(index))
        result['summaries'].append({'text':summary,'evidence_ids':ids,'start':chunk.start,'end':chunk.end})
        result['sampled_intervals'].append({'start':chunk.start,'end':chunk.end,'modality':chunk.modality})
        result['coverage'].extend({'start':e.media_start,'end':e.media_end,'modality':e.modality,
            'evidence_id':e.id} for e in perceived.observation.evidence)
        result['missing_modalities']=sorted(set(result['missing_modalities'])|set(perceived.observation.missing_modalities))
        result['memory_saved']=True
        with self.memory.database.connect(write=True) as db:
            db.execute('''INSERT OR REPLACE INTO qq_viewing_sources
                (request_id,source,bvid,session,evidence_ids,observed,part) VALUES (?,?,?,?,?,?,?)''',
                (request_id,'qq_on_demand',scope.identity,target.session_id,
                    json.dumps([e['id'] for e in result['evidence']]),self.clock(),page))
        self._checkpoint(request_id,result)

    def add_feedback(self, request_id, request, report, deadline, *, screenshot_path=None,
                     source=None, input_options=()):
        if not self.feedback_engine_factory or not request:
            return
        model = 'gpt-6.2-sol'
        feedback = dict(status='unavailable', model=model, video_notes='')
        try:
            data, evidence = feedback_data(report, request)
            allow_screenshot = bool(screenshot_path and source is not None)
            data['allow_screenshot'] = allow_screenshot
            factories = self._feedback_factories()
            for attempt, factory in enumerate(factories):
                remaining = deadline - self.monotonic()
                if remaining < 4:
                    raise TimeoutError('summary_deadline')
                timeout = min(90, max(1, remaining - (8 if allow_screenshot else 1)))
                try:
                    engine = factory(timeout=timeout)
                    if engine.observer_model != model:
                        raise SummaryValidationError('feedback_model_mismatch')
                    token = engine.ledger.owner.set(request_id)
                    try:
                        response, identity, _ = engine._call(model, engine._payload(FEEDBACK_INSTRUCTION, data),
                                                              purpose='video-qq-summary')
                    finally:
                        engine.ledger.owner.reset(token)
                    report.setdefault('model_request_ids', []).append(identity)
                    reported = response.get('_provider_response_metadata', {}).get('reported_model')
                    if not isinstance(reported, str) or not re.fullmatch(r'gpt-6\.2-sol(?:-\d{4}-\d{2}-\d{2})?', reported):
                        raise SummaryValidationError('feedback_model_mismatch')
                    notes = validate_feedback(response, evidence, allow_screenshot=allow_screenshot)
                except Exception as exc:
                    if attempt + 1 >= len(factories) or not self._try_next_account(exc):
                        raise
                    self._note_failover(report, exc)
                    continue
                break
            feedback.update(notes)
            report['synthesis_status'] = 'completed'
            shot = feedback.pop('screenshot', None)
            remaining = deadline - self.monotonic()
            if shot and remaining > 1:
                try:
                    shot = extract_feedback_frame(source, input_options, shot, evidence, screenshot_path,
                                                  ffmpeg=getattr(self.collector, 'ffmpeg', 'ffmpeg'),
                                                  timeout=min(8, remaining - .2))
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    shot = None
                if shot:
                    feedback['screenshot'] = shot
        except Exception as exc:
            from bili_companion.cognition.live import BudgetPaused
            report.setdefault('model_request_ids', []).extend(getattr(exc, 'request_ids', ()))
            note_diagnostics(report, 'synthesize_video', exc)
            error = getattr(exc, 'cause_code', getattr(exc, 'code', 'summary_call_failed'))
            if isinstance(exc, BudgetPaused) and str(exc) in {'model_budget_exhausted', 'request_cost_cap'}:
                error = str(exc)
            feedback['error'] = error if isinstance(error, str) and re.fullmatch('[a-zA-Z0-9_]{1,80}', error) else 'summary_call_failed'
            report['synthesis_status'] = 'unavailable'
        report['feedback'] = feedback

    def _public_observations(self, source, result, *, save=False):
        fields = ('evidence', 'coverage', 'sampled_intervals', 'summaries', 'missing_modalities', 'memory_saved')
        with self.database.connect(write=save) as db:
            if save:
                now = self.clock()
                db.execute('DELETE FROM qq_public_observations WHERE expires <= ?', (now,))
                db.execute('INSERT OR REPLACE INTO qq_public_observations VALUES (?,?,?)',
                           (source, now + 86400, json.dumps({key: result[key] for key in fields}, ensure_ascii=False)))
                return False
            row = db.execute('SELECT observation FROM qq_public_observations WHERE source=? AND expires>?',
                             (source, self.clock())).fetchone()
        if row:
            result.update(json.loads(row['observation']), observations_cached=True)
        return bool(row)

    def view(self,request_id,url,*,timeout_seconds=175,feedback=None,screenshot_path=None):
        if not re.fullmatch('[a-f0-9]{64}',str(request_id)):raise ValueError('invalid_request_id')
        started=self.monotonic();deadline=started+max(1,min(175,timeout_seconds))
        feedback = normalize_feedback(feedback)
        input_key = VIEW_REVISION+'|'+url
        if feedback:
            input_key += '|'+FEEDBACK_REVISION+'|'+json.dumps(feedback, ensure_ascii=False, sort_keys=True)
        digest=hashlib.sha256(input_key.encode()).hexdigest();now=self.clock()
        with self.database.connect(write=True) as db:
            old=db.execute('SELECT * FROM qq_requests WHERE id=?',(request_id,)).fetchone()
            recovery=db.execute('SELECT * FROM qq_request_recovery WHERE request_id=?',(request_id,)).fetchone()
            recoveries=recovery['recoveries'] if recovery else 0
            if old:
                if old['url_hash']!=digest:return {'error':'QQ_VIDEO_REQUEST_ID_CONFLICT'}
                if old['result']:
                    previous=json.loads(old['result'])
                    # One retry after an actual resolver upgrade, only for the
                    # fixed format-selection failure before any model/evidence.
                    upgraded=(old['state']=='unavailable' and previous.get('error_stage')=='resolve_media'
                        and previous.get('media_resolver_revision')!=MEDIA_RESOLVER_REVISION
                        and 'format_unavailable' in previous.get('error_features',[])
                        and not set(previous.get('error_features',[])) & {'http_403','http_404','http_412','risk_control','login_required'})
                    cooldown=recovery['retry_after'] if recovery else old['updated']+RECOVERY_BACKOFF_SECONDS
                    retry=(old['state']=='unavailable' and (upgraded or _transient_resolution(previous) and now>=cooldown)
                        and not any(previous.get(key) for key in ('evidence','coverage','sampled_intervals','model_request_ids','calls','memory_saved')))
                    if not retry or recoveries>=MAX_RESOLUTION_RECOVERIES or self._has_model_calls(db,request_id):
                        return dict(previous,cached=True)
                else:
                    interrupted=now-old['updated']>=240
                    if (not interrupted or recoveries>=MAX_RESOLUTION_RECOVERIES
                            or _owner_alive(recovery['owner_pid'] if recovery else None)
                            or self._has_model_calls(db,request_id)):
                        return {'error':'QQ_VIDEO_REQUEST_INTERRUPTED' if interrupted else 'QQ_VIDEO_REQUEST_IN_PROGRESS','request_id':request_id}
                recoveries+=1
                db.execute("UPDATE qq_requests SET state='running',updated=?,result=NULL WHERE id=?",(now,request_id))
            else:
                db.execute("INSERT INTO qq_requests VALUES (?,?,'running',?,?,NULL)",(request_id,digest,now,now))
            db.execute('INSERT OR REPLACE INTO qq_request_recovery VALUES (?,?,0,?)',(request_id,recoveries,os.getpid()))
        result=dict(request_id=request_id,source='bilibili_companion_qq_on_demand',funding='qq_on_demand',
            view_mode=VIEW_REVISION,url=url,evidence=[],coverage=[],sampled_intervals=[],summaries=[],
            missing_modalities=[],memory_saved=False,model_request_ids=[],synthesis_status='pending',
            media_resolver_revision=MEDIA_RESOLVER_REVISION,resolution_recoveries=recoveries)
        stage='resolve_identity';failures=[];cancel=threading.Event();pool=None
        try:
            bvid,page=self._resolve(lambda:video_identity(url,self.platform),stage,request_id,result,deadline);result.update(bvid=bvid,part=page)
            stage='resolve_media';target=self._resolve(lambda:self.platform.resolve_video(bvid,page=page),stage,request_id,result,deadline)
            scope=Scope(self.engine.account_id,'video',bvid)
            result.update(title=target.title,duration=target.duration)
            plan=intervals(target.duration);result['planned_segments']=len(plan)
            observation_source = json.dumps(('av-detail-v2', VIEW_REVISION, self.observation_route, bvid, page,
                                             target.session_id, target.duration))
            reused = bool(feedback and self.feedback_engine_factory and self._public_observations(observation_source, result))
            viewing_deadline=deadline-min(30,max(.5,timeout_seconds*.2))
            stage='observe_media'
            with tempfile.TemporaryDirectory(prefix='bili-qq-view-') as directory:
                pool=ThreadPoolExecutor(max_workers=self.max_workers,thread_name_prefix='qq-view')
                pending={};order=iter(timeline_order(len(plan)))
                def submit():
                    if reused or cancel.is_set() or self.monotonic()>=viewing_deadline:return False
                    try:index=next(order)
                    except StopIteration:return False
                    offset,duration=plan[index]
                    future=pool.submit(self._segment,request_id,index,target,scope,directory,offset,duration,viewing_deadline,cancel)
                    pending[future]=index;return True
                for _ in range(self.max_workers):submit()
                while pending and self.monotonic()<viewing_deadline:
                    done,_=wait(pending,timeout=max(.01,min(.2,viewing_deadline-self.monotonic())),return_when=FIRST_COMPLETED)
                    for future in done:
                        index=pending.pop(future)
                        try:
                            chunk,perceived=future.result();result['model_request_ids'].extend(perceived.request_ids)
                            self._remember_segment(request_id,index,target,scope,page,chunk,perceived,result)
                        except Exception as exc:
                            result['model_request_ids'].extend(getattr(exc,'request_ids',()));failures.append(exc)
                            note_diagnostics(result,stage,exc)
                            if getattr(exc,'http_status',None) in {401,403}:cancel.set()
                        submit()
                cancel.set()
                # Socket deadlines and capture cancellation bound active work; no queued tasks continue.
                for future in pending:future.cancel()
                pool.shutdown(wait=True,cancel_futures=True);pool=None
                for future,index in pending.items():
                    if future.cancelled():continue
                    try:
                        chunk,perceived=future.result();result['model_request_ids'].extend(perceived.request_ids)
                        self._remember_segment(request_id,index,target,scope,page,chunk,perceived,result)
                    except Exception as exc:
                        result['model_request_ids'].extend(getattr(exc,'request_ids',()));failures.append(exc)
                        note_diagnostics(result,stage,exc)
            self._checkpoint(request_id,result)
            if not result['evidence']:
                if failures:raise failures[0]
                raise TimeoutError('viewing_deadline')
            stage='synthesize_video'
            try:
                if feedback and self.feedback_engine_factory:
                    if not reused and result['coverage_status'] == 'complete':
                        self._public_observations(observation_source, result, save=True)
                    headers = ''.join(f'{key}: {value}\r\n' for key, value in target.headers.items()
                                      if key in {'Referer', 'User-Agent'} and '\r' not in value and '\n' not in value)
                    options = ['-rw_timeout', '6000000']
                    if headers:
                        options += ['-headers', headers]
                    self.add_feedback(request_id, feedback, result, deadline, screenshot_path=screenshot_path,
                                      source=target.url, input_options=options)
                else:
                    self._synthesize(request_id,scope,result,deadline)
            except Exception as exc:
                result['model_request_ids'].extend(getattr(exc,'request_ids',()))
                note_diagnostics(result,stage,exc)
                from bili_companion.cognition.qq_summary import SUMMARY_ERROR_CODES
                reason=getattr(exc,'code',None)
                if reason not in SUMMARY_ERROR_CODES:
                    reason='summary_deadline' if isinstance(exc,TimeoutError) else 'summary_call_failed'
                result.update(synthesis_status='unavailable',synthesis_error=reason,warning='QQ_VIDEO_SYNTHESIS_UNAVAILABLE')
            result['status']='observed' if result['coverage_status']=='complete' and result['synthesis_status']=='completed' else 'partial'
            if result['coverage_status']!='complete':result['warning']='QQ_VIDEO_PARTIAL_COVERAGE'
            elif result['synthesis_status']!='completed':result['warning']='QQ_VIDEO_SYNTHESIS_UNAVAILABLE'
        except Exception as exc:
            result['model_request_ids'].extend(getattr(exc,'request_ids',()))
            note_diagnostics(result,stage,exc)
            result.update(status='partial' if result['coverage'] else 'unavailable',error_type=type(exc).__name__,error_stage=stage)
            detail=getattr(exc,'cause_code',getattr(exc,'code',None))
            if type(detail) is str and re.fullmatch('[A-Za-z0-9_]{1,80}',detail):result['error_detail']=detail
            status=getattr(exc,'http_status',None)
            if type(status) is int:result['http_status']=status
            provider_code=getattr(exc,'provider_code',None)
            if type(provider_code) is str and re.fullmatch('[A-Za-z][A-Za-z0-9_]{0,79}',provider_code):
                result['error_features']=['provider_code_'+provider_code.lower()]
            if isinstance(exc,urllib.error.HTTPError):result.update(http_status=exc.code,error_detail='http_'+str(exc.code))
            from bili_companion.platform.bilibili import PlatformError
            from bili_companion.platform.auth import AuthError
            if isinstance(exc,(PlatformError,AuthError)) and re.fullmatch('[a-z_]{1,64}',exc.code):result['error_detail']=exc.code
            features=getattr(exc,'features',())
            if features and all(re.fullmatch('[a-z0-9_]{1,64}',item) for item in features):result['error_features']=list(features)
            result['warning' if result['coverage'] else 'error']='QQ_VIDEO_TIMEOUT' if isinstance(exc,TimeoutError) else 'QQ_VIDEO_VIEW_UNAVAILABLE'
        finally:
            cancel.set()
            if pool:pool.shutdown(wait=False,cancel_futures=True)
        if result.get('duration'):result.update(coverage_state(result['duration'],result['sampled_intervals']))
        transcript_modes = (':local-wenet-transcript:', ':local-timestamped-frames:')
        has_transcript_input = any(any(mode in event.get('version', '') for mode in transcript_modes)
                                   for event in result['evidence'])
        limits = ('标记为本地转写的音频依据来自 WeNet 识别的台词，时间范围为整段。'
                  '这些片段使用实际采样帧和可用转写，无法据此判断音乐、音色或语气。' if has_transcript_input else
                  '画面按低清采样，音频证据仅限实际送入模型的音轨。')
        if any(':local-wenet-interval-transcript:' in event.get('version', '') for event in result['evidence']):
            limits += ('时间轴片段包含分段原声和 WeNet 台词转写，台词时间以对应区间为准。')
        result['limitations']=(limits+'coverage是有事实证据的事件时段。'
            'coverage_status为partial时，unobserved_intervals中的内容未看，不可冒称整片理解。')
        result['elapsed_seconds']=round(self.monotonic()-started,3)
        result['model_request_ids']=list(dict.fromkeys(result['model_request_ids']))
        result['calls']=self.engine.role_events_for(result['model_request_ids'])
        finalize_diagnostics(result)
        with self.database.connect(write=True) as db:
            db.execute('UPDATE qq_requests SET state=?,updated=?,result=? WHERE id=?',
                (result['status'],self.clock(),json.dumps(result,ensure_ascii=False),request_id))
            if _transient_resolution(result):
                db.execute('UPDATE qq_request_recovery SET retry_after=? WHERE request_id=?',
                    (self.clock()+RECOVERY_BACKOFF_SECONDS,request_id))
        return result


def build(config):
    from urllib.parse import urlsplit

    from bili_companion.cognition.accounts import key_fingerprint, tag_engine, tag_profile_engine
    from bili_companion.cognition.live import CognitionEngine
    from bili_companion.cognition.openai_provider import OpenAICompatibleClient
    from bili_companion.cognition.profile import load_profile
    from bili_companion.media.capture import MediaCollector
    from bili_companion.persona.loader import PersonaLoader
    from bili_companion.platform.bilibili import BilibiliPlatform
    from bili_companion.sync import SyncStore
    from bili_companion.cognition.gateway import GatewayClient, HYDROGEN
    from bili_companion.cognition.routing import (QQ_MEDIA_ROUTES, build_qq_observer, build_route,
        build_video_overlay, has_video_profiles, _profile_client)
    from bili_companion.cognition.video_budget import video_budget
    from bili_companion.policy.budget import AUTONOMOUS_VIDEO_ONLY
    hydrogen = config.get('vertex_model') == HYDROGEN
    routed = config.get('hydrogen_route') is not None
    scoped = config.get('budget_scope') == AUTONOMOUS_VIDEO_ONLY
    paid = has_video_profiles(config) or scoped
    ordered = 'qq_video_sol_profile' in config
    profile = None if ordered or hydrogen or routed else load_profile(config['provider_profile'], audit_costs=scoped)
    database = Database(Path(config['state_dir'])/'qq_requests.sqlite3')
    memory = MemoryStore(Database(config['native_database']))
    calls=QQCallStore(database)
    bridge=SyncStore(Database(config['bridge_database']),endpoint='bilibili',local_id='hakimi-bilibili',peer_id='hakimi-qq')
    def new_engine():
        if ordered:
            engine = build_qq_observer(config, calls, memory, persona_loader=PersonaLoader(config.get('persona_dir')), bridge_store=bridge)
            engine.account_id = config['account_id']
            return engine
        if routed:
            engine=build_route(config,calls,memory,
                persona_loader=PersonaLoader(config.get('persona_dir')),bridge_store=bridge,
                audit_costs=False)
            engine.account_id=config['account_id'];return engine
        options = dict(spend_ledger=video_budget(config, lane='qq_video')) if paid else {}
        if hydrogen:
            client=GatewayClient.for_hydrogen(config)
            observer=decider=HYDROGEN
            output_limit=1536
            if paid:
                options.update(call_provider='vertex', request_usd_limit='.04')
        elif paid:
            client=_profile_client(profile, require_usage=True)
            observer,decider=profile.observer_model,profile.decider_model
            output_limit=profile.raw['max_output_tokens']
            options.update(price_resolver=profile.prices, call_provider=urlsplit(profile.base_url).hostname,
                request_usd_limit=profile.raw.get('per_request_usd_limit','.02'))
        else:
            client=OpenAICompatibleClient(profile.base_url,api_key_file=profile.api_key_file,
                input_token_upper_bound=profile.raw['input_token_upper_bound'],media_mode=profile.raw['media_mode'],
                output_limit_parameter=profile.raw['output_limit_parameter'],reasoning_effort=profile.raw.get('reasoning_effort'),require_usage=False)
            observer,decider=profile.observer_model,profile.decider_model
            output_limit=profile.raw['max_output_tokens']
        engine=CognitionEngine(client,calls,memory,persona_loader=PersonaLoader(config.get('persona_dir')),bridge_store=bridge,
            single_pass=True,child_roles_enabled=False,observer_model=observer,
            decider_model=decider,audit_costs=False,max_output_tokens=output_limit,**options)
        if hydrogen:
            tag_engine(engine,account=key_fingerprint(config.get('gateway_key_file')),profile='vertex_model')
        else:
            tag_profile_engine(engine,profile,'provider_profile')
        engine=build_video_overlay(config,engine)
        engine.account_id=config['account_id'];return engine
    def new_feedback_engine(*, timeout):
        from bili_companion.cognition.routing import build_qq_feedback_engine
        return build_qq_feedback_engine(config, calls, memory, timeout=timeout)
    def new_feedback_fallback(*, timeout):
        from bili_companion.cognition.routing import build_qq_feedback_fallback_engine
        return build_qq_feedback_fallback_engine(config, calls, memory, timeout=timeout)
    from bili_companion.cognition.routing import qq_feedback_fallback_ready
    engine = new_engine()
    observation_models = [engine.observer_model, config.get('video_native_vertex_model'),
                          config.get('video_hydrogen_profile'),
                          config.get('hydrogen_route')]
    if ordered:
        observation_models = [(key, config.get(field)) for key, field, *_ in QQ_MEDIA_ROUTES]
        observation_models.append(('vertex', config.get('video_native_vertex_model')))
    elif routed and engine.claude_video_engine is not None:
        observation_models.append(config['claude_video_profile'])
    observation_route = json.dumps(observation_models, sort_keys=True)
    return QQVideoRequests(database,memory,BilibiliPlatform(config['auth_state_dir']),MediaCollector(),engine,
        engine_factory=new_engine,max_workers=2,observation_route=observation_route,
        feedback_engine_factory=new_feedback_engine if config.get('video_selection_profile') else None,
        feedback_fallback_factory=new_feedback_fallback if qq_feedback_fallback_ready(config) else None)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--request-id',required=True)
    parser.add_argument('--url',required=True)
    parser.add_argument('--timeout',type=float,default=180)
    parser.add_argument('--feedback-stdin', action='store_true')
    parser.add_argument('--screenshot-path', type=Path)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 180:
        parser.error('timeout must be between 1 and 180 seconds')
    def expired(*_):
        raise TimeoutError('qq_viewing_deadline')
    if hasattr(signal,'SIGALRM'):
        signal.signal(signal.SIGALRM,expired)
        signal.signal(signal.SIGTERM,expired)
        signal.setitimer(signal.ITIMER_REAL,args.timeout)
    try:
        raw = sys.stdin.buffer.read(16 * 1024 + 1) if args.feedback_stdin else b''
        if len(raw) > 16 * 1024:
            raise ValueError('qq_feedback_request_too_large')
        feedback = json.loads(raw) if raw else None
        result = build(json.loads(Path(args.config).read_text(encoding='utf-8'))).view(
            args.request_id, args.url, timeout_seconds=max(1,args.timeout-3), feedback=feedback,
            screenshot_path=args.screenshot_path)
    except Exception as exc:
        result = {'error':'QQ_VIDEO_SERVICE_UNAVAILABLE','error_type':type(exc).__name__,'error_stage':'initialize'}
        note_diagnostics(result,'initialize',exc)
        finalize_diagnostics(result)
    finally:
        if hasattr(signal,'SIGALRM'):
            signal.setitimer(signal.ITIMER_REAL,0)
    print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
