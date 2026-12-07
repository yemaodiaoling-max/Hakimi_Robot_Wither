"""Watcher spend admission and observation pacing against the daily and monthly budget."""
import calendar
from datetime import timedelta

from bili_companion.policy.budget import AUTONOMOUS_VIDEO_ONLY, new_york_date
from bili_companion.runtime.retention import retained_observation_count


class WatcherBudgetMixin:
    """Methods of Watcher that price, admit and pace paid observations."""

    def cost_profile(self,live=True):
        scoped=self.config.get('budget_scope')==AUTONOMOUS_VIDEO_ONLY
        if scoped and live:
            return None
        now=self.clock()
        local=new_york_date(now)
        day=local.strftime('%Y-%m-%d')
        month=local.strftime('%Y-%m')
        days=calendar.monthrange(local.year,local.month)[1]
        monthly_limit=float(self.config.get('monthly_usd','10'))
        daily_limit=min(float(self.config.get('daily_usd','4')),monthly_limit/days)
        hours=float(self.config.get('live_guaranteed_hours',2))
        reserve=float(self.config.get('live_daily_reserve_usd',min(.33*hours,daily_limit/2)))
        reply_reserve=float(self.config.get('reply_daily_reserve_usd',0))
        if not scoped and (not 0<hours<=24 or not 0<reserve<daily_limit
                           or not 0<=reply_reserve<daily_limit-reserve):
            raise ValueError('invalid live budget guarantee')
        with self.database.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget'").fetchone():
                return None
            query="""SELECT b.day,b.month,b.state,COALESCE(c.kind,
                CASE WHEN b.id LIKE 'bili-model-video-%' THEN 'video'
                WHEN b.id LIKE 'bili-model-live-%' THEN 'live'
                WHEN b.id LIKE 'bili-model-comment-reply-%' THEN 'reply' ELSE 'video' END) AS kind,
                CASE WHEN b.state='settled' THEN b.actual ELSE b.reserved END AS cost
                FROM budget b LEFT JOIN watcher_calls c ON c.request_id=b.id"""
            if scoped:
                query+=""" LEFT JOIN budget_lanes l ON l.request_id=b.id
                    WHERE COALESCE(l.lane,'legacy') IN ('legacy','autonomous_video')"""
            rows=db.execute(query).fetchall()
            samples=db.execute("SELECT count(*) FROM watcher_events WHERE kind='observed'").fetchone()[0]+retained_observation_count(db)
        today=sum(r['cost'] for r in rows if r['day']==day)/1_000_000
        monthly=sum(r['cost'] for r in rows if r['month']==month or r['state']!='settled')/1_000_000
        total=sum(r['cost'] for r in rows)/1_000_000
        average=max(.0004 if samples>=3 else .0015,total/max(1,samples))
        if scoped:
            daily_available,monthly_available=self.engine.spend_ledger.available(now,lane='autonomous_video')
            monthly_limit=min(monthly_limit,monthly+monthly_available/1_000_000)
            daily_limit=min(daily_limit,today+daily_available/1_000_000,monthly_limit/days)
            return dict(today=today,monthly=monthly,daily_soft=daily_limit,average=average,
                kind_today=today,kind_month=monthly,monthly_pool=monthly_limit,
                daily_limit=daily_limit,monthly_limit=monthly_limit)
        kind='live' if live else 'video'
        kind_today=sum(r['cost'] for r in rows if r['day']==day and r['kind']==kind)/1_000_000
        kind_month=sum(r['cost'] for r in rows if (r['month']==month or r['state']!='settled') and r['kind']==kind)/1_000_000
        live_today=sum(r['cost'] for r in rows if r['day']==day and r['kind']=='live')/1_000_000
        live_month=sum(r['cost'] for r in rows if (r['month']==month or r['state']!='settled') and r['kind']=='live')/1_000_000
        # Video cannot spend today's or future days' protected live allowance.
        # Live remains the priority and can use unspent video money after its guarantee.
        reply_today=sum(r['cost'] for r in rows if r['day']==day and r['kind']=='reply')/1_000_000
        reply_month=sum(r['cost'] for r in rows if (r['month']==month or r['state']!='settled') and r['kind']=='reply')/1_000_000
        protected_reply=max(reply_reserve*days,reply_month+reply_reserve*(days-local.day)+max(0,reply_reserve-reply_today))
        soft=max(0,daily_limit-max(reply_reserve,reply_today))
        if not live:soft=max(0,soft-max(reserve,live_today))
        remaining_live=reserve*(days-local.day)+max(0,reserve-live_today)
        protected_live=max(reserve*days,live_month+remaining_live)
        pool=max(0,monthly_limit-protected_reply-(0 if live else protected_live))
        return dict(today=today,monthly=monthly,daily_soft=soft,average=average,
            kind_today=kind_today,kind_month=kind_month,monthly_pool=pool,
            daily_limit=daily_limit,monthly_limit=monthly_limit,live_daily_reserve=reserve,
            live_guaranteed_hours=hours)

    def observation_due(self,s):
        if self.clock()<s.get('next_observation_at',0):return False
        profile=self.cost_profile(bool(s['live_session']))
        upper=self.video_request_limit('video-observe') if not s['live_session'] else 0
        return profile is None or (profile['today']+upper<profile['daily_limit'] and
            profile['monthly']+upper<profile['monthly_limit'] and
            profile['kind_today']+upper<profile['daily_soft'] and profile['kind_month']+upper<profile['monthly_pool'])

    def selection_round_affordable(self,s):
        profile=self.cost_profile(False)
        if profile is None:return True
        caps = self.video_request_limit('video-selection') + self.video_request_limit('video-observe')
        estimate=max(.002,profile['average']*2,caps)
        return (profile['kind_today']+estimate<=profile['daily_soft'] and
            profile['kind_month']+estimate<=profile['monthly_pool'] and
            profile['today']+estimate<=profile['daily_limit'] and
            profile['monthly']+estimate<=profile['monthly_limit'])

    def video_request_limit(self, purpose):
        if hasattr(self.engine, 'request_limit_for'):
            return float(self.engine.request_limit_for(purpose))
        return float(getattr(self.engine, 'request_limit', 0))

    def defer_budget(self,epoch):
        current=self.state.snapshot()
        if current['watch_epoch']!=epoch:return 'stale_observation'
        self.schedule_observation(bool(current['live_session']))
        # A pending reservation may settle before tomorrow. Reassess the
        # affected target within five minutes, still subject to admission.
        self.state.change(lambda s:s.update(next_observation_at=min(s['next_observation_at'],self.clock()+300),
            understanding_state='WAITING_LIVE_BUDGET' if s['live_session'] else 'WAITING_VIDEO_BUDGET'))
        self.log('budget_deferred',epoch=epoch)
        return 'budget_deferred'

    def schedule_observation(self,live, *, started_at=None):
        minimum=self.config.get('live_observation_seconds',90) if live else self.config.get('video_observation_seconds',180)
        profile=self.cost_profile(live)
        pacing_window=profile['live_guaranteed_hours']*3600 if live and profile else 86400
        pacing_pool=profile['live_daily_reserve'] if live and profile else (profile['daily_soft'] if profile else 0)
        interval=minimum
        if profile:
            now=self.clock()
            local=new_york_date(now)
            midnight=(local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
            until_reset=max(1,midnight.timestamp()-now)
            remaining=min(profile['daily_limit']-profile['today'],profile['monthly_limit']-profile['monthly'],
                profile['daily_soft']-profile['kind_today'],profile['monthly_pool']-profile['kind_month'])
            window=until_reset
            if live:
                window=min(window,max(minimum,pacing_window-self.state.snapshot()['live_position']))
            affordable_rounds=max(1,remaining/profile['average'])
            interval=min(until_reset,max(minimum,window/affordable_rounds,
                profile['average']*pacing_window/max(.000001,pacing_pool)))
        now = self.clock()
        start = started_at if live and profile is None and started_at is not None else now
        due = max(now, start + interval)
        self.state.change(lambda current:current.update(next_observation_at=due))
        self.log('pacing',next_seconds=round(due-now,2),live=live)
