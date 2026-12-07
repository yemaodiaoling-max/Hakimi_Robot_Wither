"""Media and Claude routes with a Hydrogen backup and independent accounting.

Each engine owns its transport; concurrent QQ workers never swap shared clients,
models or price resolvers. Unknown primary charges remain reserved on fallback.
"""
import json
import math
import random
import time
from copy import deepcopy

from .gateway import CognitionUnavailable, HYDROGEN, INTERLEAVED_SPEECH, hydrogen_relay_video
from .live import CognitionEngine, BudgetPaused, _json_response
from .openai_provider import reported_model_matches
from .route_lanes import (FAST_PURPOSES, LIVE_RELAY_MAX_SHARE, LIVE_RELAY_SHARE, NATIVE_VIDEO_ROUTE,
                          OBSERVATION_PURPOSES, PRIMARY, VIDEO_HYDROGEN_SHARE)


class HydrogenRouteEngine(CognitionEngine):
    def __init__(self, *args, fallback=None, text_engine=None, fast_text_engine=None, claude_video_engine=None, flash_config=None,
                 flash_spend=None, video_routes=None, legacy_engine=None, live_relay_engine=None,
                 live_relay_share=LIVE_RELAY_SHARE, live_relay_random=random.random, observation_order=(),
                 video_hydrogen_share=VIDEO_HYDROGEN_SHARE, **kwargs):
        super().__init__(*args, **kwargs)
        self.fallback = fallback
        self.text_engine = text_engine
        self.fast_text_engine = fast_text_engine
        self.claude_video_engine = claude_video_engine
        self.live_relay_engine = live_relay_engine
        # Sol stays the more frequent live observer: the Hydrogen share is kept below one half.
        self.live_relay_share = min(max(float(live_relay_share), 0.0), LIVE_RELAY_MAX_SHARE)
        self.live_relay_random = live_relay_random
        self.video_hydrogen_share = min(max(float(video_hydrogen_share), 0.0), 1.0)
        self.video_routes = video_routes or {}
        self.observation_order = observation_order
        self.call_deadline = None
        self.legacy_engine = legacy_engine
        self.media_only = 'terra' in self.observer_model.lower()
        with self.ledger.database.connect(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS cognition_routes (request_id TEXT PRIMARY KEY, prior_ids TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS cognition_route_errors (request_id TEXT PRIMARY KEY, code TEXT)')

    def call_validated(self, model, payload, *, response_validator, **kwargs):
        return self._call(model,payload,response_validator=response_validator,**kwargs)

    def _call_for_duty(self, model, payload, validator, **kwargs):
        return self._call(model, payload, flash_validator=validator, **kwargs)

    def _call(self, model, payload, *, response_validator=None, flash_validator=None, **kwargs):
        from .frame_speech_interleaved import conversion_scope

        with conversion_scope():
            return self._dispatch(payload, model, response_validator, flash_validator, **kwargs)

    def _dispatch(self, payload, model, response_validator, flash_validator, **kwargs):
        purpose = kwargs.get('purpose')
        if purpose in self.video_routes or (purpose == 'video-observe' and (self.observation_order or NATIVE_VIDEO_ROUTE in self.video_routes)):
            media = _has_media(payload)
            if purpose == 'video-observe' and not media:
                raise CognitionUnavailable('video_observation_media_required')
            if purpose == 'video-selection' and media:
                raise CognitionUnavailable('video_selection_text_required')
            validator = flash_validator or response_validator
            if purpose == 'video-selection' and validator is None:
                validator = _selection_validator(payload)
            return self._call_video_route(payload, validator or _json_response, **kwargs)
        return self._call_legacy(payload, legacy_model=model, response_validator=response_validator,
                                 flash_validator=flash_validator, **kwargs)

    def _video_route_keys(self, purpose):
        if purpose != 'video-observe':
            return (purpose,)
        if self.observation_order:
            return self.observation_order
        relay = self.video_routes.get(purpose)
        if relay and hydrogen_relay_video(relay[0].observer_model, getattr(relay[0].client, 'media_mode', None)):
            return purpose, NATIVE_VIDEO_ROUTE
        return NATIVE_VIDEO_ROUTE, purpose

    def request_limit_for(self, purpose):
        for key in self._video_route_keys(purpose):
            route = self.video_routes.get(key)
            if route:
                engine, duty = route
                if not duty.on_standby(self.clock()):
                    return engine.request_limit
        if purpose in OBSERVATION_PURPOSES and self.claude_video_engine is not None:
            return self.claude_video_engine.request_limit
        return self.request_limit

    def set_call_timeout(self, seconds):
        """Bound successive attempts in a per-request QQ worker."""
        self.call_deadline = time.monotonic() + seconds

    def _apply_call_timeout(self, engine, later_routes=0):
        if self.call_deadline is not None:
            remaining = self.call_deadline - time.monotonic()
            if remaining < 1:
                raise TimeoutError('viewing_deadline')
            if hasattr(engine.client, 'timeout'):
                reserve = min(remaining / 2, 12 * later_routes)
                engine.client.timeout = max(1, min(90, remaining - reserve))

    def _call_video_route(self, payload, validator, **kwargs):
        purpose = kwargs['purpose']
        prior = ()
        ordered = [key for key in self._video_route_keys(purpose) if key in self.video_routes]
        strict = purpose == 'video-observe' and bool(self.observation_order)
        last_failure = None
        sol_first = (purpose == 'video-observe' and not strict and self.claude_video_engine is not None
                     and self.live_relay_random() >= self.video_hydrogen_share)
        if sol_first:
            try:
                return self._attempt_sol_video(payload, validator, **kwargs)
            except CognitionUnavailable as error:
                if error.code == 'stale_child_epoch':
                    raise
                prior += tuple(getattr(error, 'request_ids', ()))
        for index, key in enumerate(ordered):
            adjusted = _native_video_payload(payload) if key == NATIVE_VIDEO_ROUTE else payload
            try:
                later_routes = len(ordered) - index - 1 if strict else 0
                result = self._attempt_video_route(key, adjusted, validator, later_routes=later_routes, **kwargs)
            except CognitionUnavailable as error:
                if error.code == 'stale_child_epoch':
                    if prior:
                        error.request_ids = prior + tuple(getattr(error, 'request_ids', ()))
                    raise
                prior += tuple(getattr(error, 'request_ids', ()))
                last_failure = error
            except Exception as error:
                if prior:
                    error.request_ids = prior + tuple(getattr(error, 'request_ids', ()))
                raise
            else:
                if result is not None:
                    self._record_prior(result[1], prior)
                    return result
        if strict:
            failure = last_failure or CognitionUnavailable('qq_video_routes_unavailable')
            failure.request_ids = prior
            raise failure
        if sol_first and self.legacy_engine is None:
            # The legacy route would ask Sol again; go straight to the Vertex backup.
            if self.fallback is None:
                failure = last_failure or CognitionUnavailable('video_routes_unavailable')
                failure.request_ids = prior
                raise failure
            return self._call_backup(payload, validator, prior, **kwargs)
        try:
            response, identity, counts = self._call_legacy(payload, response_validator=validator, **kwargs)
        except Exception as error:
            if prior:
                error.request_ids = prior + tuple(getattr(error, 'request_ids', ()))
            raise
        self._record_prior(identity, prior)
        return response, identity, counts

    def _attempt_sol_video(self, payload, validator, **kwargs):
        engine = self.claude_video_engine
        model = engine.observer_model
        adjusted = dict(payload, generationConfig=dict(
            payload.get('generationConfig', {}), maxOutputTokens=engine.max_output))
        self._apply_call_timeout(engine)
        response, identity, counts = engine._call(model, adjusted, **kwargs)
        self._validate_primary(response, identity, model, 'claude_video', validator)
        return dict(response, _accepted_observation_model=model), identity, counts

    def _attempt_video_route(self, key, payload, validator, *, later_routes=0, **kwargs):
        engine, duty = self.video_routes[key]
        ticket = duty.admit(self.clock())
        if ticket is None:
            return None
        adjusted = dict(payload, generationConfig=dict(
            payload.get('generationConfig', {}), maxOutputTokens=engine.max_output))
        model = engine.observer_model
        try:
            self._apply_call_timeout(engine, later_routes)
            response, identity, counts = engine._call(model, adjusted, **kwargs)
            if key == NATIVE_VIDEO_ROUTE:
                # The fixed Gateway URL already pins the requested model.
                # Some responses omit modelVersion; reject a conflicting report.
                reported = response.get('modelVersion')
                if reported is not None and not reported_model_matches(model, reported):
                    self._reject_response(identity, 'video_native_model_mismatch')
                self._validate_content(response, identity, 'video_native', validator)
            else:
                self._validate_primary(response, identity, model, 'video_primary', validator)
        except Exception as error:
            duty.finish(ticket, self.clock(), error)
            raise
        duty.finish(ticket, self.clock())
        return dict(response, _accepted_observation_model=model), identity, counts

    def _call_legacy(self, payload, *, response_validator=None, flash_validator=None, legacy_model=None, **kwargs):
        if kwargs.get('purpose') in OBSERVATION_PURPOSES and self.claude_video_engine is not None:
            response_validator = response_validator or flash_validator
        if self.legacy_engine is not None:
            self._apply_call_timeout(self.legacy_engine)
            model = legacy_model or self.legacy_engine.observer_model
            response, identity, counts = self.legacy_engine._call(model, payload, **kwargs)
            if response_validator is not None:
                self._validate_content(response, identity, 'video_backup', response_validator)
            return dict(response, _accepted_observation_model=model), identity, counts
        return self._call_hybrid(payload, response_validator=response_validator or flash_validator, **kwargs)

    def _record_prior(self, identity, prior):
        if prior:
            with self.ledger.database.connect(write=True) as db:
                row = db.execute('SELECT prior_ids FROM cognition_routes WHERE request_id=?', (identity,)).fetchone()
                if row:
                    prior += tuple(json.loads(row[0]))
                db.execute('INSERT OR REPLACE INTO cognition_routes VALUES (?,?)', (identity, json.dumps(prior)))

    def _call_live_relay(self, payload, response_validator, **kwargs):
        """Live chunks: Sol or (less often) Hydrogen on the same relay, the other one if
        it fails, and Vertex Hydrogen only after both relay models failed."""
        engines = [(self.claude_video_engine, 'claude_video'), (self.live_relay_engine, 'relay_hydrogen')]
        if self.live_relay_random() < self.live_relay_share:
            engines.reverse()
        prior = ()
        for engine, prefix in engines:
            model = engine.observer_model
            adjusted = dict(payload, generationConfig=dict(
                payload.get('generationConfig', {}), maxOutputTokens=engine.max_output))
            try:
                self._apply_call_timeout(engine)
                response, identity, counts = engine._call(model, adjusted, **kwargs)
                self._validate_primary(response, identity, model, prefix, response_validator or _json_response)
            except BudgetPaused as error:
                error.request_ids = prior + tuple(getattr(error, 'request_ids', ()))
                raise
            except CognitionUnavailable as error:
                prior += tuple(getattr(error, 'request_ids', ()))
                if error.code == 'stale_child_epoch':
                    error.request_ids = prior
                    raise
                continue
            except Exception as error:
                if prior:
                    error.request_ids = prior + tuple(getattr(error, 'request_ids', ()))
                raise
            self._record_prior(identity, prior)
            return dict(response, _accepted_observation_model=model), identity, counts
        if self.fallback is None:
            failure = CognitionUnavailable('live_relay_unavailable')
            failure.request_ids = prior
            raise failure
        return self._call_backup(payload, response_validator, prior, **kwargs)

    def _call_hybrid(self, payload, *, response_validator=None, **kwargs):
        # No mutable per-request routing state: engines can be shared by threads.
        purpose = kwargs.get('purpose')
        has_media = _has_media(payload)
        if (purpose == 'live-observe' and has_media and self.claude_video_engine is not None
                and self.live_relay_engine is not None):
            return self._call_live_relay(payload, response_validator, **kwargs)
        text = (self.text_engine is not None or self.media_only) and not has_media
        if text and self.text_engine is None:
            if self.fallback is None:
                raise CognitionUnavailable('claude_text_profile_required')
            return self._call_backup(payload, response_validator, (), **kwargs)

        primary_model = self.observer_model
        primary_call = super()._call
        primary_engine = self
        error_prefix = 'hydrogen_primary'
        if text:
            primary_engine = (self.fast_text_engine or self.text_engine) if purpose in FAST_PURPOSES else self.text_engine
            primary_model = primary_engine.decider_model if purpose in FAST_PURPOSES else primary_engine.observer_model
            primary_call = primary_engine._call
            error_prefix = 'claude_primary'
        elif has_media and purpose in OBSERVATION_PURPOSES and self.claude_video_engine is not None:
            primary_engine = self.claude_video_engine
            primary_model = primary_engine.observer_model
            primary_call = primary_engine._call
            error_prefix = 'claude_video'
            payload = dict(payload, generationConfig=dict(
                payload.get('generationConfig', {}), maxOutputTokens=primary_engine.max_output))

        primary_payload = payload
        long_summary = (self.text_engine.client.usage_panel_actual_cost if text else
                        primary_model == PRIMARY or getattr(self.client, 'media_mode', None) in {'frames_transcript', INTERLEAVED_SPEECH})
        if purpose == 'video-qq-summary' and long_summary:
            primary_payload = deepcopy(payload)
            primary_payload.setdefault('generationConfig', {})['maxOutputTokens'] = 8192
        try:
            self._apply_call_timeout(primary_engine)
            response, identity, counts = primary_call(primary_model, primary_payload, **kwargs)
            self._validate_primary(response, identity, primary_model, error_prefix, response_validator or _json_response)
            return dict(response, _accepted_observation_model=primary_model), identity, counts
        except BudgetPaused:
            # Budget denial is never permission to route around a hard limit.
            raise
        except CognitionUnavailable as primary_error:
            if self.fallback is None:
                raise
            prior = tuple(getattr(primary_error, 'request_ids', ()))
            return self._call_backup(payload, response_validator, prior, **kwargs)

    def _validate_primary(self, response, identity, model, prefix, validator):
        # A paid response can fail model identity or content validation.
        reported = response.get('_provider_response_metadata', {}).get('reported_model')
        matches = reported == PRIMARY if model == PRIMARY else reported_model_matches(model, reported)
        if not matches:
            self._reject_response(identity, f'{prefix}_model_mismatch')
        self._validate_content(response, identity, prefix, validator)

    def _validate_content(self, response, identity, prefix, validator):
        try:
            validator(response)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            self._reject_response(identity, getattr(error, 'code', f'{prefix}_content_invalid'))

    def _reject_response(self, identity, code):
        with self.ledger.database.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO cognition_route_errors VALUES (?,?)', (identity, code))
        failure = CognitionUnavailable(code)
        failure.request_ids = (identity,)
        raise failure from None

    def _call_backup(self, payload, response_validator, prior, **kwargs):
        fallback_payload = deepcopy(payload)
        generation = fallback_payload.setdefault('generationConfig', {})
        generation['maxOutputTokens'] = min(generation.get('maxOutputTokens', 1536), 1536, self.fallback.max_output)
        try:
            self._apply_call_timeout(self.fallback)
            response, identity, counts = self.fallback._call(HYDROGEN, fallback_payload, **kwargs)
            self._validate_content(response, identity, 'hydrogen_backup', response_validator or _json_response)
        except Exception as fallback_error:
            fallback_error.request_ids = prior + tuple(getattr(fallback_error, 'request_ids', ()))
            raise
        self._record_prior(identity, prior)
        return dict(response, _accepted_observation_model=HYDROGEN), identity, counts

    def role_events_for(self, request_ids):
        identities = []
        with self.ledger.database.connect() as db:
            for identity in request_ids:
                row = db.execute('SELECT prior_ids FROM cognition_routes WHERE request_id=?', (identity,)).fetchone()
                if row:
                    identities.extend(json.loads(row[0]))
                identities.append(identity)
        events=super().role_events_for(tuple(dict.fromkeys(identities)))
        with self.ledger.database.connect() as db:
            for event in events:
                identity=event.get('request_id',event.get('id'))
                row=db.execute('SELECT code FROM cognition_route_errors WHERE request_id=?',(identity,)).fetchone()
                if row:event['validation_error']=row[0]
        return events


def _has_media(payload):
    return any('inlineData' in part or 'fileData' in part
               for content in payload.get('contents', ()) for part in content.get('parts', ()))


def _native_video_payload(payload):
    # The MP4 retains its soundtrack. Ask for roughly eight visual samples over
    # a normal bounded segment, with a 2 fps ceiling for very short clips.
    adjusted = deepcopy(payload)
    for content in adjusted.get('contents', []):
        duration = None
        for part in content.get('parts', []):
            if isinstance(part.get('text'), str):
                try:
                    duration = json.loads(part['text']).get('duration')
                except (ValueError, AttributeError):
                    pass
        fps = 1.
        if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
            fps = min(2., max(.25, 8 / duration))
        for part in content.get('parts', []):
            if part.get('inlineData', {}).get('mimeType') == 'video/mp4':
                part['videoMetadata'] = {'fps': fps}
    return adjusted


def _selection_validator(payload):
    data = json.loads(payload['contents'][0]['parts'][0]['text'])
    choices = {item['bvid'] for item in data['candidates']}

    def validate(response):
        value = _json_response(response)
        if (set(value) != {'bvid', 'reason'}
                or value['bvid'] is not None and value['bvid'] not in choices
                or type(value['reason']) is not str or len(value['reason']) > 120):
            raise ValueError('invalid selection')
    return validate
