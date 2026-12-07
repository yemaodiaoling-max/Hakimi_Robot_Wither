"""Route lanes: model ids, purposes, profile config keys and shares used by the routing engine."""
from .gateway import HYDROGEN, INTERLEAVED_SPEECH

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

# The closing QQ video notes run on the video-selection profile: the name predates this use.
QQ_SUMMARY_PROFILE = 'video_selection_profile'
QQ_SUMMARY_FALLBACK_PROFILE = 'claude_video_profile'
