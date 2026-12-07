"""Media and Claude routes with a Hydrogen backup and independent accounting.

Each engine owns its transport; concurrent QQ workers never swap shared clients,
models or price resolvers. Unknown primary charges remain reserved on fallback.
"""
import hmac
import json
import logging
import math
import random
import time
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from bili_companion.policy.budget import AUTONOMOUS_VIDEO_ONLY

from .gateway import CognitionUnavailable, GatewayClient, HYDROGEN, NATIVE_VIDEO_MODEL, INTERLEAVED_SPEECH, hydrogen_relay_video
from .live import CognitionEngine, BudgetPaused, prices, _json_response
from .openai_provider import OpenAICompatibleClient, reported_model_matches
from .profile import load_profile, load_video_selection_profile
from .video_duty import VideoDuty

PRIMARY = 'gemini-4-hydrogen-high'

TEXT_MODELS = {'fast': 'claude-haiku-5-5', 'reasoning': 'gpt-6.2-sol'}
FAST_PURPOSES = {'video-selection', 'comment-reply', 'live-decision',
                 'video-child-expression', 'live-child-expression'}
VIDEO_PROFILES = {'video-selection': 'video_selection_profile', 'video-observe': 'video_hydrogen_profile'}
NATIVE_VIDEO_ROUTE = 'video-native-observe'
QQ_MEDIA_ROUTES = (
    ('qq-video-hydrogen', 'video_hydrogen_profile', HYDROGEN, INTERLEAVED_SPEECH, 'video-line'),
    ('qq-video-sol', 'qq_video_sol_profile', 'gpt-6.2-sol', 'frames_transcript', 'video-line'),
    ('qq-claude-sol', 'claude_video_profile', 'gpt-6.2-sol', 'frames_transcript', 'claude-line'),
)
QQ_MEDIA_ORDER = (*[route[0] for route in QQ_MEDIA_ROUTES], NATIVE_VIDEO_ROUTE)
OBSERVATION_PURPOSES = {'video-observe', 'live-observe'}
LIVE_RELAY_SHARE = 0.3
LIVE_RELAY_MAX_SHARE = 0.45
# Recorded videos: the share that still goes to relay Hydrogen first; the rest start on Sol.
VIDEO_HYDROGEN_SHARE = 1.0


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


def _profile_client(profile, *, require_usage, timeout=90, receipt_cost=False, long_text=False,
                    retain_frames_without_speech=False):
    raw = profile.raw
    return OpenAICompatibleClient(profile.base_url, api_key_file=profile.api_key_file,
        input_token_upper_bound=raw['input_token_upper_bound'], media_mode=raw['media_mode'],
        output_limit_parameter=raw['output_limit_parameter'], reasoning_effort=raw.get('reasoning_effort'),
        require_usage=require_usage,
        usage_panel_actual_cost=receipt_cost or (raw.get('usage_panel_actual_cost', False) and require_usage),
        payload_token_envelope=receipt_cost or long_text or raw.get('payload_token_envelope', False),
        cached_input_rate=raw.get('cached_input_rate'),
        send_json_mode=raw.get('send_json_mode', True), wire_protocol=raw.get('wire_protocol', 'openai'),
        timeout=timeout, allow_long_text_output=long_text,
        retain_frames_without_speech=retain_frames_without_speech)


def _video_engine(profile, ledger, memory, options, *, timeout=90, long_text=False):
    model = profile.observer_model
    raw = profile.raw
    if not raw.get('single_pass'):
        raise CognitionUnavailable('video_single_pass_required')
    client = _profile_client(profile, require_usage=True, timeout=timeout, receipt_cost=True, long_text=long_text,
                             retain_frames_without_speech=raw['media_mode']=='frames_transcript')
    return CognitionEngine(client, ledger, memory, observer_model=model, decider_model=model,
        price_resolver=profile.prices, call_provider=urlsplit(profile.base_url).hostname,
        **dict(options, max_output_tokens=min(raw['max_output_tokens'], 4096 if hydrogen_relay_video(model, raw['media_mode']) else 2048),
               request_usd_limit=raw.get('per_request_usd_limit', '.04')))


def build_qq_feedback_engine(config, ledger, memory, *, timeout=90):
    from .video_budget import video_budget

    profile = load_video_selection_profile(config)
    return _video_engine(profile, ledger, memory, dict(
        audit_costs=False, spend_ledger=video_budget(config, lane='qq_video'), single_pass=True),
        timeout=timeout, long_text=True)


def _qq_feedback_fallback_profile(config):
    """Sol on the Claude-line account when it is a different account from the selection profile."""
    path = config.get('claude_video_profile')
    if not path or not config.get('video_selection_profile'):
        raise CognitionUnavailable('qq_feedback_fallback_unavailable')
    profile = load_profile(path)
    primary = load_video_selection_profile(config)
    try:
        same = _same_relay_account(primary.base_url, primary.api_key_file, profile.base_url, profile.api_key_file)
    except (OSError, ValueError, TypeError):
        raise CognitionUnavailable('qq_feedback_fallback_unavailable') from None
    if profile.observer_model != 'gpt-6.2-sol' or not profile.raw.get('single_pass') or same:
        raise CognitionUnavailable('qq_feedback_fallback_unavailable')
    return profile


def qq_feedback_fallback_ready(config):
    try:
        _qq_feedback_fallback_profile(config)
    except CognitionUnavailable:
        return False
    return True


def build_qq_feedback_fallback_engine(config, ledger, memory, *, timeout=90):
    """Second account for the closing QQ video notes, used only after the first account's call fails."""
    from .video_budget import video_budget

    profile = _qq_feedback_fallback_profile(config)
    return _video_engine(profile, ledger, memory, dict(
        audit_costs=False, spend_ledger=video_budget(config, lane='qq_video'), single_pass=True),
        timeout=timeout, long_text=True)


def has_video_profiles(config):
    return any(config.get(key) for key in (*VIDEO_PROFILES.values(), 'video_native_vertex_model'))


def _same_relay_account(first_url, first_key, second_url, second_key):
    if first_url.rstrip('/') != second_url.rstrip('/'):
        return False
    first, second = Path(first_key).resolve(), Path(second_key).resolve()
    first_value = first.read_bytes().strip()
    return bool(first_value) and (first == second or hmac.compare_digest(first_value, second.read_bytes().strip()))


def claude_video_profile(config, text_settings, active_profile):
    path = config.get('claude_video_profile')
    if not path or text_settings is None:
        return None
    try:
        profile = load_profile(path)
        if not (profile.raw['media_mode'] == 'frames_transcript' and profile.raw['single_pass']):
            return None
        account = (text_settings['base_url'], text_settings['api_key_file'])
        if (_same_relay_account(profile.base_url, profile.api_key_file, *account)
                and _same_relay_account(active_profile.base_url, active_profile.api_key_file, *account)):
            return profile
    except (CognitionUnavailable, OSError, ValueError, TypeError, KeyError, RuntimeError):
        # Standby may no longer be usable after an operator changes accounts.
        return None
    return None


def live_relay_profile(config, sol_profile):
    """Hydrogen on the same relay API as the Sol live observer, using a verified video mode.
    The relay may issue it a separate key (its own quota), but never another endpoint."""
    path = config.get('live_relay_hydrogen_profile')
    if not path or sol_profile is None:
        return None
    try:
        profile = load_profile(path)
        if (profile.observer_model == HYDROGEN and profile.raw.get('single_pass')
                and hydrogen_relay_video(profile.observer_model, profile.raw.get('media_mode'))
                and profile.base_url.rstrip('/') == sol_profile.base_url.rstrip('/')):
            return profile
    except (CognitionUnavailable, OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    return None


def _build_video_routes(config, ledger, memory, options):
    routes = {}
    for purpose, key in VIDEO_PROFILES.items():
        path = config.get(key)
        if not path:
            continue
        profile = load_video_selection_profile(config) if purpose == 'video-selection' else load_profile(path)
        engine = _video_engine(profile, ledger, memory, options)
        routes[purpose] = engine, VideoDuty(engine.spend_ledger.database, purpose, path)
    model = config.get('video_native_vertex_model')
    if model is not None:
        engine = _native_video_engine(config, ledger, memory, options)
        routes[NATIVE_VIDEO_ROUTE] = engine, VideoDuty(engine.spend_ledger.database, NATIVE_VIDEO_ROUTE, model)
    return routes


def _native_video_engine(config, ledger, memory, options):
    model = config.get('video_native_vertex_model')
    if model != NATIVE_VIDEO_MODEL:
        raise CognitionUnavailable('video_native_model_unverified')
    return CognitionEngine(GatewayClient.for_hydrogen(config), ledger, memory,
        observer_model=model, decider_model=model, price_resolver=prices, call_provider='vertex',
        **dict(options, max_output_tokens=4096, request_usd_limit='.04'))


def build_qq_observer(config, ledger, memory, *, persona_loader, bridge_store):
    from .video_budget import video_budget

    spend = video_budget(config, lane='qq_video')
    options = dict(audit_costs=False, spend_ledger=spend, single_pass=True)
    routes = {}
    for key, field, model, mode, channel in QQ_MEDIA_ROUTES:
        try:
            profile = load_profile(config[field])
            if profile.observer_model != model or profile.raw['media_mode'] != mode:
                raise CognitionUnavailable('qq_video_profile_mismatch')
            engine = _video_engine(profile, ledger, memory, options)
        except (KeyError, ValueError, OSError, CognitionUnavailable) as exc:
            logging.getLogger(__name__).warning('QQ video route %s unavailable: %s', key, getattr(exc, 'code', type(exc).__name__))
            continue
        engine.call_provider = channel
        routes[key] = engine, VideoDuty(ledger.database, key, config[field])
    try:
        native = _native_video_engine(config, ledger, memory, options)
    except (KeyError, ValueError, OSError, CognitionUnavailable) as exc:
        logging.getLogger(__name__).warning('QQ Vertex video unavailable: %s', getattr(exc, 'code', type(exc).__name__))
    else:
        routes[NATIVE_VIDEO_ROUTE] = native, VideoDuty(ledger.database, 'qq-native-observe', NATIVE_VIDEO_MODEL)
    client = next((engine.client for engine, _ in routes.values()), None)
    return HydrogenRouteEngine(client, ledger, memory, observer_model=HYDROGEN, decider_model=HYDROGEN,
        video_routes=routes, observation_order=QQ_MEDIA_ORDER, max_output_tokens=4096,
        persona_loader=persona_loader, bridge_store=bridge_store, **options)


def build_video_overlay(config, legacy_engine):
    """Keep explicitly configured duties when restoring a pre-Hydrogen standby."""
    if not has_video_profiles(config):
        return legacy_engine
    engine = legacy_engine
    options = dict(persona_loader=engine.persona, bridge_store=engine.bridge,
        clock=engine.clock, max_output_tokens=engine.max_output, decision_interval=engine.decision_interval,
        request_usd_limit=engine.request_limit, observer_model=engine.observer_model,
        decider_model=engine.decider_model, price_resolver=engine.price_resolver,
        single_pass=engine.single_pass, child_roles_enabled=engine.child_roles_enabled,
        audit_costs=engine.audit_costs, spend_ledger=engine.spend_ledger, budget_lanes=engine.budget_lanes)
    routes = _build_video_routes(config, engine.ledger, engine.memory,
        dict(audit_costs=engine.audit_costs, spend_ledger=engine.spend_ledger,
             budget_lanes=engine.budget_lanes, single_pass=True))
    return HydrogenRouteEngine(engine.client, engine.ledger, engine.memory,
        video_routes=routes, legacy_engine=engine, **options)


def build_route(config, ledger, memory, *, persona_loader=None, bridge_store=None, audit_costs=True,
                budget_lanes=None):
    route = config['hydrogen_route']
    if type(route) is not dict or set(route) - {'primary_profile', 'primary_model', 'fallback_enabled'}:
        raise ValueError('invalid Hydrogen route configuration')
    fallback_enabled = route.get('fallback_enabled', True)
    if type(fallback_enabled) is not bool:
        raise ValueError('fallback_enabled must be boolean')
    primary = route.get('primary_model', PRIMARY)
    replacement = 'primary_model' in route
    scoped = config.get('budget_scope') == AUTONOMOUS_VIDEO_ONLY
    profile = load_profile(route.get('primary_profile') or config['provider_profile'],
                           audit_costs=audit_costs or replacement or scoped)
    if profile.observer_model != primary or profile.decider_model != primary:
        raise CognitionUnavailable('hydrogen_primary_model_required')
    if not profile.raw.get('single_pass'):
        raise CognitionUnavailable('hydrogen_single_pass_required')
    text_settings = None
    if 'text_provider_profile' in config or 'text_models' in profile.raw:
        from .companion_text import claude_line_models, rates_for, text_profile
        text_settings = text_profile(config)
        if text_settings is None:
            text_settings = profile.raw
        models = claude_line_models(text_settings.get('text_models') or {})
        text_settings = dict(text_settings, text_models=models)
        if set(models) != set(TEXT_MODELS) or not set(models.values()) <= set(TEXT_MODELS.values()):
            raise CognitionUnavailable('claude_text_models_invalid')
    use_video_profiles = has_video_profiles(config)
    client = _profile_client(profile, require_usage=audit_costs or replacement or scoped)
    common = dict(persona_loader=persona_loader, bridge_store=bridge_store, single_pass=True,
        child_roles_enabled=False, audit_costs=audit_costs, max_output_tokens=profile.raw['max_output_tokens'],
        decision_interval=max(90, config.get('cooldown_seconds', 90)),
        request_usd_limit=profile.raw.get('per_request_usd_limit', '.04'), budget_lanes=budget_lanes)
    paid = common
    if (replacement or text_settings is not None or use_video_profiles or scoped
            or config.get('claude_video_profile')) and not audit_costs:
        # Keep QQ turn ownership separate from the monetary ledger.
        from .video_budget import video_budget
        paid = dict(common, spend_ledger=video_budget(config, lane='qq_video'))
    text_engine = fast_text_engine = None
    if text_settings is not None:
        settings = text_settings['text_models']
        panel_cost = text_settings.get('usage_panel_actual_cost', False)
        standalone_text_profile = bool(config.get('text_provider_profile'))
        def text_model_engine(model):
            sol = model == 'gpt-6.2-sol'
            text_client = OpenAICompatibleClient(
                text_settings.get('base_url', profile.base_url),
                api_key_file=text_settings.get('api_key_file', profile.api_key_file),
                input_token_upper_bound=text_settings.get('input_token_upper_bound', profile.raw['input_token_upper_bound']),
                media_mode='frames_transcript', output_limit_parameter='max_tokens',
                wire_protocol='openai' if sol or not standalone_text_profile else 'anthropic',
                reasoning_effort='low' if sol else None,
                usage_panel_actual_cost=panel_cost, payload_token_envelope=True)
            return CognitionEngine(text_client, ledger, memory, observer_model=model, decider_model=model,
                price_resolver=lambda name, now: rates_for(name),
                call_provider=urlsplit(text_settings.get('base_url', profile.base_url)).hostname,
                **dict(paid, request_usd_limit='.20' if panel_cost else common['request_usd_limit']))
        text_engine = text_model_engine(settings['reasoning'])
        fast_text_engine = text_engine if settings['fast'] == settings['reasoning'] else text_model_engine(settings['fast'])
    video_routes = _build_video_routes(config, ledger, memory, paid)
    claude_video = claude_video_profile(config, text_settings, profile)
    claude_video_engine = _video_engine(claude_video, ledger, memory, paid) if claude_video else None
    live_relay = live_relay_profile(config, claude_video) if claude_video_engine is not None else None
    live_relay_engine = _video_engine(live_relay, ledger, memory, paid) if live_relay else None
    fallback = None
    if fallback_enabled:
        media_limit = (live_relay.raw.get('per_request_usd_limit') if live_relay
                       and live_relay.raw['media_mode'] == INTERLEAVED_SPEECH else None)
        fallback = CognitionEngine(GatewayClient.for_hydrogen(config), ledger, memory,
            observer_model=HYDROGEN, decider_model=HYDROGEN, price_resolver=prices,
            call_provider='vertex' if use_video_profiles or scoped else None,
            media_request_usd_limit=media_limit,
            **dict(paid, max_output_tokens=1536, request_usd_limit='.04'))
    return HydrogenRouteEngine(client, ledger, memory, observer_model=primary,
        live_relay_engine=live_relay_engine,
        live_relay_share=config.get('live_relay_hydrogen_share', LIVE_RELAY_SHARE),
        video_hydrogen_share=config.get('video_hydrogen_share', VIDEO_HYDROGEN_SHARE),
        decider_model=fast_text_engine.decider_model if fast_text_engine is not None else primary,
        price_resolver=profile.prices, fallback=fallback, text_engine=text_engine, fast_text_engine=fast_text_engine,
        claude_video_engine=claude_video_engine,
        call_provider=urlsplit(profile.base_url).hostname,
        video_routes=video_routes,
        **(paid if replacement or video_routes or scoped else common))
