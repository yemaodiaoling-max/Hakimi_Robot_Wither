"""Watcher error backoff and the allow-listed error details that may be logged."""
import re


def error_backoff(consecutive_errors):
    return min(300,5*2**min(6,max(0,consecutive_errors-1)))


def error_details(exc):
    details={'error_type':type(exc).__name__}
    from bili_companion.cognition.gateway import CognitionUnavailable
    if isinstance(exc,CognitionUnavailable):
        code=getattr(exc,'cause_code',exc.code)
        if type(code) is str and re.fullmatch('[a-z0-9_]{1,80}',code):details['error_code']=code
        provider_code=getattr(exc,'provider_code',None)
        if type(provider_code) is str and re.fullmatch('[A-Za-z][A-Za-z0-9_]{0,79}',provider_code):
            details['provider_code']=provider_code
        status=getattr(exc,'http_status',None)
        if type(status) is int:details['http_status']=status
    code=getattr(exc,'code','') if type(exc).__name__=='PlatformError' else ''
    if code and re.fullmatch('[a-z_]{1,64}',str(code)):details['error_code']=code
    if type(exc).__name__=='MediaError' and str(exc) in {
        'already_started','cancelled','capture_failed','capture_or_probe_failed','capture_timeout',
        'invalid_interval','invalid_live_recorder','invalid_media_duration','live_start_failed',
        'missing_audio_video','probe_failed','live_stalled','live_stream_ended','live_monitor_failed',
        'stopped'}:details['error_code']=str(exc)
    if type(exc).__name__=='TimeoutError' and str(exc)=='live_segment_timeout':
        details['error_code']=str(exc)
    reason=getattr(exc,'reason',None) if type(exc).__name__=='MediaError' else None
    if type(reason) is str and re.fullmatch('[a-z0-9_]{1,40}',reason):details['media_reason']=reason
    return details
