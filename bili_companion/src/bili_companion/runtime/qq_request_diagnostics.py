"""Bounded, identifier-only diagnostics for a failed or failed-over QQ request."""
import json
import re
import urllib.error


DIAGNOSTICS_MAX_BYTES=1000
DIAGNOSTIC_TOKEN=re.compile('[A-Za-z0-9_.:#-]{1,80}')
CALL_STAGES={'video-observe':'observe_media','video-qq-summary':'synthesize_video'}


def _diagnostic_token(value):
    return value if isinstance(value,str) and DIAGNOSTIC_TOKEN.fullmatch(value) else None


def note_diagnostics(report,stage,exc):
    """Record a failure in report['diagnostics']: short identifiers only, never URLs or text.

    The first failure names the stage, HTTP status, provider code, account and profile;
    later failures only add their model request ids.
    """
    diagnostics=report.setdefault('diagnostics',{})
    if 'stage' not in diagnostics:
        diagnostics['stage']=stage
        status=exc.code if isinstance(exc,urllib.error.HTTPError) else getattr(exc,'http_status',None)
        if type(status) is int:
            diagnostics['http_status']=status
        for field in ('provider_code','account','profile'):
            value=_diagnostic_token(getattr(exc,field,None))
            if value:
                diagnostics[field]=value
    ids=[identity for identity in getattr(exc,'request_ids',()) or () if _diagnostic_token(identity)]
    if ids:
        diagnostics['model_request_ids']=list(dict.fromkeys(diagnostics.get('model_request_ids',[])+ids))
    return diagnostics


def finalize_diagnostics(result):
    """Complete diagnostics from the recorded calls and bound them below 1 KB.

    A request with no failure and no failed model call carries no diagnostics.
    """
    calls=[call for call in result.get('calls') or () if isinstance(call,dict)]
    failed=[call for call in calls if call.get('state')=='failed']
    diagnostics=result.get('diagnostics')
    if diagnostics is None:
        if not failed:
            return None
        diagnostics=result['diagnostics']={'stage':CALL_STAGES.get(failed[0].get('purpose'),'model_call')}
    ids=diagnostics.get('model_request_ids',[])
    identity=lambda call:call.get('id',call.get('request_id'))
    if not ids:
        ids=diagnostics['model_request_ids']=[identity(call) for call in failed if _diagnostic_token(identity(call))]
    # The exception may lack details the call record has (e.g. after a routing failover).
    source=next((call for request_id in ids for call in failed if identity(call)==request_id),None)
    if source is not None:
        if 'http_status' not in diagnostics and type(source.get('http_status')) is int:
            diagnostics['http_status']=source['http_status']
        for field in ('provider_code','account','profile'):
            value=_diagnostic_token(source.get(field))
            if field not in diagnostics and value:
                diagnostics[field]=value
    failovers=[code for code in result.get('summary_failovers') or () if _diagnostic_token(code)]
    if failovers:
        diagnostics['failovers']=failovers[:8]
    if not diagnostics.get('model_request_ids'):
        diagnostics.pop('model_request_ids',None)
    else:
        diagnostics['model_request_ids']=diagnostics['model_request_ids'][:6]
    while len(json.dumps(diagnostics).encode())>=DIAGNOSTICS_MAX_BYTES:
        trimmed=diagnostics.get('model_request_ids') or diagnostics.get('failovers')
        if not trimmed:
            break
        trimmed.pop()
        for key in ('model_request_ids','failovers'):
            if key in diagnostics and not diagnostics[key]:
                diagnostics.pop(key)
    return diagnostics
