"""Profile selection and engine builders for the media and Claude routes.

The routing engine itself lives in route_engine and the lane constants in route_lanes;
both are re-exported here. Each engine owns its transport; concurrent QQ workers never
swap shared clients, models or price resolvers.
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

from .accounts import key_fingerprint, tag_engine, tag_profile_engine
from .gateway import CognitionUnavailable, GatewayClient, HYDROGEN, NATIVE_VIDEO_MODEL, INTERLEAVED_SPEECH, hydrogen_relay_video
from .live import CognitionEngine, BudgetPaused, prices, _json_response
from .openai_provider import OpenAICompatibleClient, reported_model_matches
from .profile import load_profile, load_video_selection_profile
from .video_duty import VideoDuty
# Moved parts; re-exported here so existing imports and patches keep working.
from .route_lanes import (
    FAST_PURPOSES, LIVE_RELAY_MAX_SHARE, LIVE_RELAY_SHARE, NATIVE_VIDEO_ROUTE, OBSERVATION_PURPOSES, PRIMARY,
    QQ_MEDIA_ORDER, QQ_MEDIA_ROUTES, QQ_SUMMARY_FALLBACK_PROFILE, QQ_SUMMARY_PROFILE, TEXT_MODELS,
    VIDEO_HYDROGEN_SHARE, VIDEO_PROFILES)
from .route_engine import HydrogenRouteEngine, _has_media, _native_video_payload, _selection_validator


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


def qq_feedback_profile(config):
    """Sol account for the closing QQ video notes (first choice)."""
    return load_video_selection_profile(config)


def build_qq_feedback_engine(config, ledger, memory, *, timeout=90):
    from .video_budget import video_budget

    profile = qq_feedback_profile(config)
    engine = _video_engine(profile, ledger, memory, dict(
        audit_costs=False, spend_ledger=video_budget(config, lane='qq_video'), single_pass=True),
        timeout=timeout, long_text=True)
    return tag_profile_engine(engine, profile, QQ_SUMMARY_PROFILE)


def _qq_feedback_fallback_profile(config):
    """Sol on the Claude-line account when it is a different account from the selection profile."""
    path = config.get(QQ_SUMMARY_FALLBACK_PROFILE)
    if not path or not config.get(QQ_SUMMARY_PROFILE):
        raise CognitionUnavailable('qq_feedback_fallback_unavailable')
    profile = load_profile(path)
    primary = qq_feedback_profile(config)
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
    engine = _video_engine(profile, ledger, memory, dict(
        audit_costs=False, spend_ledger=video_budget(config, lane='qq_video'), single_pass=True),
        timeout=timeout, long_text=True)
    return tag_profile_engine(engine, profile, QQ_SUMMARY_FALLBACK_PROFILE)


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
        engine = tag_profile_engine(_video_engine(profile, ledger, memory, options), profile, key)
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
    engine = CognitionEngine(GatewayClient.for_hydrogen(config), ledger, memory,
        observer_model=model, decider_model=model, price_resolver=prices, call_provider='vertex',
        **dict(options, max_output_tokens=4096, request_usd_limit='.04'))
    return tag_engine(engine, account=key_fingerprint(config.get('gateway_key_file')),
                      profile='video_native_vertex_model')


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
            logging.getLogger(__name__).warning('QQ video route %s unavailable: profile=%s %s', key, field,
                                                getattr(exc, 'code', type(exc).__name__))
            continue
        engine.call_provider = channel
        tag_profile_engine(engine, profile, field)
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
    overlay = HydrogenRouteEngine(engine.client, engine.ledger, engine.memory,
        video_routes=routes, legacy_engine=engine, **options)
    return tag_engine(overlay, account=getattr(engine, 'account', None),
                      profile=getattr(engine, 'profile_name', None))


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
    primary_profile_name = 'hydrogen_route.primary_profile' if route.get('primary_profile') else 'provider_profile'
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
        text_profile_name = 'text_provider_profile' if standalone_text_profile else primary_profile_name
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
            model_engine = CognitionEngine(text_client, ledger, memory, observer_model=model, decider_model=model,
                price_resolver=lambda name, now: rates_for(name),
                call_provider=urlsplit(text_settings.get('base_url', profile.base_url)).hostname,
                **dict(paid, request_usd_limit='.20' if panel_cost else common['request_usd_limit']))
            return tag_engine(model_engine,
                              account=key_fingerprint(text_settings.get('api_key_file', profile.api_key_file)),
                              profile=text_profile_name)
        text_engine = text_model_engine(settings['reasoning'])
        fast_text_engine = text_engine if settings['fast'] == settings['reasoning'] else text_model_engine(settings['fast'])
    video_routes = _build_video_routes(config, ledger, memory, paid)
    claude_video = claude_video_profile(config, text_settings, profile)
    claude_video_engine = _video_engine(claude_video, ledger, memory, paid) if claude_video else None
    tag_profile_engine(claude_video_engine, claude_video, 'claude_video_profile')
    live_relay = live_relay_profile(config, claude_video) if claude_video_engine is not None else None
    live_relay_engine = _video_engine(live_relay, ledger, memory, paid) if live_relay else None
    tag_profile_engine(live_relay_engine, live_relay, 'live_relay_hydrogen_profile')
    fallback = None
    if fallback_enabled:
        media_limit = (live_relay.raw.get('per_request_usd_limit') if live_relay
                       and live_relay.raw['media_mode'] == INTERLEAVED_SPEECH else None)
        fallback = CognitionEngine(GatewayClient.for_hydrogen(config), ledger, memory,
            observer_model=HYDROGEN, decider_model=HYDROGEN, price_resolver=prices,
            call_provider='vertex' if use_video_profiles or scoped else None,
            media_request_usd_limit=media_limit,
            **dict(paid, max_output_tokens=1536, request_usd_limit='.04'))
        tag_engine(fallback, account=key_fingerprint(config.get('gateway_key_file')), profile='vertex_model')
    route_engine = HydrogenRouteEngine(client, ledger, memory, observer_model=primary,
        live_relay_engine=live_relay_engine,
        live_relay_share=config.get('live_relay_hydrogen_share', LIVE_RELAY_SHARE),
        video_hydrogen_share=config.get('video_hydrogen_share', VIDEO_HYDROGEN_SHARE),
        decider_model=fast_text_engine.decider_model if fast_text_engine is not None else primary,
        price_resolver=profile.prices, fallback=fallback, text_engine=text_engine, fast_text_engine=fast_text_engine,
        claude_video_engine=claude_video_engine,
        call_provider=urlsplit(profile.base_url).hostname,
        video_routes=video_routes,
        **(paid if replacement or video_routes or scoped else common))
    return tag_profile_engine(route_engine, profile, primary_profile_name)
