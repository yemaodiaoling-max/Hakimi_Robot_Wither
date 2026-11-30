"""Read the playable window of a short MP4, including its final audio packets."""
import json
import math
import subprocess


def probe_clip(path):
    probe = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration:stream=codec_type,duration',
         '-of', 'json', str(path)], capture_output=True, check=True, timeout=15)
    info = json.loads(probe.stdout)
    streams = info['streams']
    video = next((s for s in streams if s['codec_type'] == 'video'), None)
    has_audio = any(s['codec_type'] == 'audio' for s in streams)
    duration = float(info['format']['duration'])
    if video is None or not math.isfinite(duration) or not 0 < duration <= 31:
        raise ValueError('bounded video required')
    # A 30 s segment can close between audio packets. Admit the small muxing
    # tail only when the picture track itself still fits the normal envelope.
    if duration > 30.1:
        picture = float(video['duration'])
        if not has_audio or not 0 < picture <= 30.1 or not 0 <= duration - picture <= 1:
            raise ValueError('bounded video required')
    return duration, has_audio
