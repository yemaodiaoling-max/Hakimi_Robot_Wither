"""Watcher media capture: the live recorder, video clip capture with play-URL refresh, clip cleanup and static skips."""
import asyncio
from dataclasses import replace
from pathlib import Path
import threading

from bili_companion.runtime.watcher_state import STALE


class WatcherCaptureMixin:
    """Methods of Watcher that produce, translate and delete media clips."""

    def delete_clip(self,path):
        path=Path(path).resolve()
        root=(self.root/'clips').resolve()
        if root in path.parents:
            path.unlink(missing_ok=True)

    async def close_recorder(self):
        if self.recorder:
            recorder,self.recorder=self.recorder,None
            await asyncio.to_thread(recorder.stop)
            self.recorder_epoch=None

    async def clip(self,s):
        epoch=s['watch_epoch']
        output=self.root/'clips'
        output.mkdir(exist_ok=True)
        if s['live_session']:
            if self.recorder_epoch!=epoch:
                await self.close_recorder()
                target=await self.fenced(self.platform.resolve_live,self.room,epoch=epoch)
                if target is STALE:return STALE
                if self.recorder_factory is None:raise RuntimeError('continuous recorder required')
                self.recorder=self.recorder_factory(target,output,duration=self.config.get('chunk_seconds',30),max_queue=3)
                self.recorder.start()
                self.recorder_epoch=epoch
                self.recorder_offset=s['live_position']
                self.recorder_skips=0
                if self.recorder_offset:
                    self.log('capture_gap',reason='recorder_restart_unknown_wall_gap',
                        wall_time=self.clock(),epoch=epoch,known_coverage=False)
            chunk=await self.fenced(self.recorder.next_clip,timeout=45,epoch=epoch)
            if chunk is STALE:return STALE
            chunk=replace(chunk,start=chunk.start+self.recorder_offset,end=chunk.end+self.recorder_offset)
            def advance(current):
                if current['watch_epoch']==epoch:current['live_position']=max(current['live_position'],chunk.end)
            self.state.change(advance)
            gaps=self.recorder.drain_skipped() if hasattr(self.recorder,'drain_skipped') else self.recorder.skipped[self.recorder_skips:]
            for gap in gaps:
                translated=dict(gap)
                for key in ('start','end'):
                    if key in translated:translated[key]+=self.recorder_offset
                self.log('capture_gap',**translated,epoch=epoch)
            self.recorder_skips=len(self.recorder.skipped)
            return chunk
        await self.close_recorder()
        if self.video_target_epoch!=epoch:
            target=await self.fenced(self.platform.resolve_video,s['video']['bvid'],epoch=epoch)
            if target is STALE:return STALE
            self.video_target,self.video_target_epoch=target,epoch
            self.video_target_at=self.clock()
            self.state.change(lambda current:current['video'].update(uploader_id=getattr(target,'uploader_id',''),
                comment_coverage=[],comment_chunks=0) if current['watch_epoch']==epoch and current['video'] else None)
            target_title=str(getattr(target,'title','') or '')[:120]
            if target_title:
                self.state.change(lambda current:current['video'].update(title=target_title)
                    if current['watch_epoch']==epoch and current['video'] and not current['video'].get('title') else None)
            if target.duration:
                self.state.change(lambda current:current['video'].update(duration=target.duration,session_id=target.session_id)
                    if current['watch_epoch']==epoch and current['video'] else None)
        elif self.clock()-self.video_target_at>self.config.get('video_target_max_age_seconds',600):
            # Signed play URLs expire while budget pacing holds a video for hours.
            if await self.refresh_video_target(s,epoch,'aged') is STALE:return STALE
        self.cancel_capture=threading.Event()
        duration=self.config.get('chunk_seconds',30)
        if self.video_target.duration:
            duration=min(duration,max(1,self.video_target.duration-s['video']['position']))
        capture=lambda:self.fenced(self.collector.capture,self.video_target,output,
            duration=duration,offset=s['video']['position'],
            cancel_event=self.cancel_capture,epoch=epoch)
        try:
            return await capture()
        except Exception as exc:
            if type(exc).__name__!='MediaError' or str(exc)!='capture_failed':raise
            # One fresh URL and one retry before this counts as a video failure.
            if await self.refresh_video_target(s,epoch,getattr(exc,'reason',None) or 'capture_failed') is STALE:
                return STALE
            return await capture()

    async def refresh_video_target(self,s,epoch,reason):
        """Re-resolve only the play URL; coverage and comment state stay as they are."""
        age=self.clock()-self.video_target_at
        target=await self.fenced(self.platform.resolve_video,s['video']['bvid'],epoch=epoch)
        if target is STALE:return STALE
        self.video_target,self.video_target_at=target,self.clock()
        self.log('video_target_refreshed',reason=reason,age_seconds=round(age),epoch=epoch)
        return target

    def static_skip(self,s,chunk,epoch,decision,seconds):
        """Book-keep a chunk the scene gate judged static and silent (no model call).

        next_observation_at is left alone, so the next chunk is gated again;
        the gate's cap forces a real observation (and memory refresh) regularly.
        """
        streak=self.scene_gate.note_skip()
        def update(current):
            if current['watch_epoch']!=epoch:return
            current.update(understanding_state='SAMPLED',last_error=None,
                static_skips=current.get('static_skips',0)+1,last_static_skip_at=self.clock())
            if s['video'] and current['video']:
                current['video']['position']=max(current['video'].get('position',0),chunk.end)
        self.state.change(update)
        self.log('static_skip',epoch=epoch,start=chunk.start,end=chunk.end,modality=chunk.modality,
            status='static_skip',streak=streak,gate_seconds=round(seconds,3),**decision.details)
        return 'static_skip'
