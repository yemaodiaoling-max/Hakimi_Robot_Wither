"""Multi-frame screen + dual-source WASAPI audio capture for Hakimi Desktop Pet.

Captures a short window (default 5s, 5 frames) of the primary screen alongside
Windows system loopback audio and microphone audio using pure ctypes COM/WASAPI
(gracefully degrading on non-Windows platforms).
"""
from __future__ import annotations

import ctypes
import math
import os
from pathlib import Path
import struct
import threading
import time
import wave

try:
    from PIL import Image, ImageGrab
except Exception:  # pragma: no cover - headless Linux fallback
    Image = None  # type: ignore
    ImageGrab = None  # type: ignore

WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
UINT = ctypes.c_uint32

try:
    import numpy as np  # type: ignore
except Exception:  # pragma: no cover - optional acceleration
    np = None


TARGET_SAMPLE_RATE = 16000
PEAK_AUDIO_THRESHOLD = 0.008
RMS_AUDIO_THRESHOLD = 0.002

# COM / WASAPI constants
COINIT_MULTITHREADED = 0x0
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106 as signed 32-bit
CLSCTX_ALL = 0x17

E_RENDER = 0
E_CAPTURE = 1
E_CONSOLE = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
AUDCLNT_S_BUFFER_EMPTY = 0x08890001

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", DWORD),
        ("Data2", WORD),
        ("Data3", WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, guid_str: str) -> "GUID":
        clean = guid_str.strip().strip("{}")
        parts = clean.split("-")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        d4_hex = parts[3] + parts[4]
        d4 = (ctypes.c_ubyte * 8)(*[int(d4_hex[i:i + 2], 16) for i in range(0, 16, 2)])
        return cls(d1, d2, d3, d4)

    def to_tuple(self) -> tuple[int, int, int, bytes]:
        return (self.Data1, self.Data2, self.Data3, bytes(self.Data4))


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", WORD),
        ("nChannels", WORD),
        ("nSamplesPerSec", DWORD),
        ("nAvgBytesPerSec", DWORD),
        ("nBlockAlign", WORD),
        ("wBitsPerSample", WORD),
        ("cbSize", WORD),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("Samples", WORD),
        ("dwChannelMask", DWORD),
        ("SubFormat", GUID),
    ]


CLSID_MMDEVICE_ENUMERATOR = GUID.from_string("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDEVICE_ENUMERATOR = GUID.from_string("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAUDIO_CLIENT = GUID.from_string("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAUDIO_CAPTURE_CLIENT = GUID.from_string("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")

KSDATAFORMAT_SUBTYPE_PCM = GUID.from_string("{00000001-0000-0010-8000-00AA00389B71}").to_tuple()
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_string("{00000003-0000-0010-8000-00AA00389B71}").to_tuple()


def _com_method(obj_ptr: ctypes.c_void_p, index: int, restype, *argtypes):
    """Build a callable bound to a COM object's vtable slot."""
    vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    func_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return func_type(vtable[index])


def _com_release(obj_ptr: ctypes.c_void_p | None) -> None:
    if obj_ptr:
        try:
            release_fn = _com_method(obj_ptr, 2, ctypes.c_ulong)
            release_fn(obj_ptr)
        except Exception:
            pass


def _parse_wave_format(fmt_ptr: ctypes.c_void_p) -> dict:
    """Inspect WAVEFORMATEX / WAVEFORMATEXTENSIBLE returned by GetMixFormat."""
    wfx = ctypes.cast(fmt_ptr, ctypes.POINTER(WAVEFORMATEX)).contents
    tag = int(wfx.wFormatTag)
    channels = int(wfx.nChannels)
    sample_rate = int(wfx.nSamplesPerSec)
    block_align = int(wfx.nBlockAlign)
    bits_per_sample = int(wfx.wBitsPerSample)

    if tag == WAVE_FORMAT_IEEE_FLOAT:
        format_kind = "ieee_float"
    elif tag == WAVE_FORMAT_PCM:
        format_kind = "pcm"
    elif tag == WAVE_FORMAT_EXTENSIBLE:
        wfxe = ctypes.cast(fmt_ptr, ctypes.POINTER(WAVEFORMATEXTENSIBLE)).contents
        sub = wfxe.SubFormat.to_tuple()
        if sub == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT:
            format_kind = "ieee_float"
        elif sub == KSDATAFORMAT_SUBTYPE_PCM:
            format_kind = "pcm"
        else:
            raise ValueError(f"Unsupported WAVEFORMATEXTENSIBLE SubFormat: {sub}")
    else:
        raise ValueError(f"Unsupported WAVEFORMATEX tag: {tag}")

    return {
        "format_kind": format_kind,
        "channels": max(1, channels),
        "sample_rate": max(1, sample_rate),
        "block_align": max(1, block_align),
        "bits_per_sample": bits_per_sample,
    }


def pcm_bytes_to_mono_float32(
    raw_bytes: bytes,
    format_kind: str,
    bits_per_sample: int,
    channels: int,
    use_numpy: bool = True,
) -> list[float]:
    """Convert interleaved PCM or IEEE float bytes into mono float32 samples in [-1, 1]."""
    if not raw_bytes or channels <= 0:
        return []

    bytes_per_sample = bits_per_sample // 8
    frame_size = bytes_per_sample * channels
    if frame_size <= 0:
        return []

    usable_len = (len(raw_bytes) // frame_size) * frame_size
    if usable_len <= 0:
        return []
    buf = raw_bytes[:usable_len]

    if use_numpy and np is not None and bits_per_sample in (8, 16, 24, 32):
        if format_kind == "ieee_float" and bits_per_sample == 32:
            arr = np.frombuffer(buf, dtype="<f4").astype(np.float32, copy=False)
        elif format_kind == "pcm" and bits_per_sample == 16:
            arr = np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0
        elif format_kind == "pcm" and bits_per_sample == 32:
            arr = np.frombuffer(buf, dtype="<i4").astype(np.float32) / 2147483648.0
        elif format_kind == "pcm" and bits_per_sample == 8:
            arr = (np.frombuffer(buf, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif format_kind == "pcm" and bits_per_sample == 24:
            raw_u8 = np.frombuffer(buf, dtype=np.uint8).reshape(-1, 3)
            signed = (
                raw_u8[:, 0].astype(np.int32)
                | (raw_u8[:, 1].astype(np.int32) << 8)
                | (raw_u8[:, 2].astype(np.int32) << 16)
            )
            signed = np.where(signed & 0x800000, signed - 0x1000000, signed)
            arr = signed.astype(np.float32) / 8388608.0
        else:
            arr = None

        if arr is not None:
            if channels > 1:
                mono = arr.reshape(-1, channels).mean(axis=1)
            else:
                mono = arr
            return mono.tolist()

    # Pure Python fallback
    frame_count = usable_len // frame_size
    out: list[float] = [0.0] * frame_count
    inv_ch = 1.0 / channels

    if format_kind == "ieee_float" and bits_per_sample == 32:
        total_samples = frame_count * channels
        vals = struct.unpack(f"<{total_samples}f", buf)
        if channels == 1:
            return list(vals)
        for i in range(frame_count):
            base = i * channels
            out[i] = sum(vals[base:base + channels]) * inv_ch
        return out

    if format_kind == "pcm" and bits_per_sample == 16:
        total_samples = frame_count * channels
        vals = struct.unpack(f"<{total_samples}h", buf)
        scale = 1.0 / 32768.0
        if channels == 1:
            return [v * scale for v in vals]
        for i in range(frame_count):
            base = i * channels
            out[i] = sum(vals[base:base + channels]) * inv_ch * scale
        return out

    if format_kind == "pcm" and bits_per_sample == 32:
        total_samples = frame_count * channels
        vals = struct.unpack(f"<{total_samples}i", buf)
        scale = 1.0 / 2147483648.0
        if channels == 1:
            return [v * scale for v in vals]
        for i in range(frame_count):
            base = i * channels
            out[i] = sum(vals[base:base + channels]) * inv_ch * scale
        return out

    if format_kind == "pcm" and bits_per_sample == 24:
        scale = 1.0 / 8388608.0
        for i in range(frame_count):
            acc = 0.0
            f_off = i * frame_size
            for ch in range(channels):
                s_off = f_off + ch * 3
                val = buf[s_off] | (buf[s_off + 1] << 8) | (buf[s_off + 2] << 16)
                if val & 0x800000:
                    val -= 0x1000000
                acc += val * scale
            out[i] = acc * inv_ch
        return out

    if format_kind == "pcm" and bits_per_sample == 8:
        scale = 1.0 / 128.0
        for i in range(frame_count):
            f_off = i * frame_size
            out[i] = sum((buf[f_off + ch] - 128) * scale for ch in range(channels)) * inv_ch
        return out

    raise ValueError(f"Unsupported sample format: {format_kind} {bits_per_sample}-bit")


def resample_mono_float32(
    samples: list[float],
    src_rate: int,
    dst_rate: int = TARGET_SAMPLE_RATE,
    use_numpy: bool = True,
) -> list[float]:
    """Resample mono float samples from src_rate to dst_rate using linear interpolation."""
    n = len(samples)
    if n == 0 or src_rate <= 0 or dst_rate <= 0 or src_rate == dst_rate:
        return list(samples)

    out_len = max(1, int(round(n * (dst_rate / src_rate))))
    if n == 1:
        return [float(samples[0])] * out_len

    if use_numpy and np is not None:
        src_arr = np.asarray(samples, dtype=np.float32)
        x_old = np.linspace(0.0, float(n - 1), num=n, dtype=np.float64)
        x_new = np.arange(out_len, dtype=np.float64) * (src_rate / dst_rate)
        x_new = np.clip(x_new, 0.0, float(n - 1))
        return np.interp(x_new, x_old, src_arr).astype(np.float32).tolist()

    ratio = src_rate / dst_rate
    out: list[float] = [0.0] * out_len
    max_idx = n - 1
    for i in range(out_len):
        pos = i * ratio
        if pos >= max_idx:
            out[i] = float(samples[max_idx])
        else:
            idx = int(pos)
            frac = pos - idx
            s0 = float(samples[idx])
            s1 = float(samples[idx + 1])
            out[i] = s0 + (s1 - s0) * frac
    return out


def compute_audio_metrics(
    samples: list[float],
    peak_threshold: float = PEAK_AUDIO_THRESHOLD,
    rms_threshold: float = RMS_AUDIO_THRESHOLD,
) -> dict:
    """Compute RMS, peak, peak_db and permissive has_audio flag."""
    if not samples:
        return {
            "rms": 0.0,
            "peak": 0.0,
            "peak_db": -120.0,
            "has_audio": False,
        }

    if np is not None:
        arr = np.asarray(samples, dtype=np.float32)
        peak = float(np.max(np.abs(arr)))
        rms = float(np.sqrt(np.mean(arr * arr)))
    else:
        peak = 0.0
        sq_sum = 0.0
        for s in samples:
            a = abs(s)
            if a > peak:
                peak = a
            sq_sum += s * s
        rms = math.sqrt(sq_sum / len(samples))

    peak_db = 20.0 * math.log10(max(peak, 1e-6))
    has_audio = bool(peak >= peak_threshold or rms >= rms_threshold)
    return {
        "rms": round(rms, 6),
        "peak": round(peak, 6),
        "peak_db": round(peak_db, 2),
        "has_audio": has_audio,
    }


def write_wav_16k_mono(path: Path, samples: list[float], sample_rate: int = TARGET_SAMPLE_RATE) -> None:
    """Atomically write mono float samples to a 16-bit PCM WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")

    if np is not None:
        arr = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
        pcm_bytes = (arr * 32767.0).astype("<i2").tobytes()
    else:
        int_samples = [
            max(-32767, min(32767, int(round(max(-1.0, min(1.0, s)) * 32767.0))))
            for s in samples
        ]
        pcm_bytes = struct.pack(f"<{len(int_samples)}h", *int_samples)

    with wave.open(str(tmp_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    os.replace(tmp_path, path)


def align_packets_to_timeline(
    packets: list[tuple[float, list[float]]],
    duration_sec: float,
    sample_rate: int = TARGET_SAMPLE_RATE,
) -> list[float]:
    """Place timestamped mono 16kHz packets into a fixed-length timeline buffer."""
    total_samples = max(1, int(round(duration_sec * sample_rate)))
    timeline = [0.0] * total_samples
    last_written_idx = 0
    jitter_tol = int(0.04 * sample_rate)

    for packet_end_sec, samples in packets:
        if not samples:
            continue
        packet_dur = len(samples) / sample_rate
        expected_start = int(round((packet_end_sec - packet_dur) * sample_rate))
        if expected_start < 0:
            expected_start = 0

        if expected_start <= last_written_idx + jitter_tol:
            start_idx = last_written_idx
        else:
            start_idx = expected_start

        if start_idx >= total_samples:
            continue
        copy_len = min(len(samples), total_samples - start_idx)
        timeline[start_idx:start_idx + copy_len] = samples[:copy_len]
        last_written_idx = start_idx + copy_len

    return timeline


def capture_wasapi_stream(
    data_flow: int,
    stream_flags: int,
    duration_sec: float,
    output_wav: Path,
    start_time: float | None = None,
    skip: bool = False,
    skip_reason: str = "",
) -> dict:
    """Capture a single WASAPI shared-mode stream into 16kHz mono WAV if non-silent."""
    base_result = {
        "ok": False,
        "available": os.name == "nt",
        "has_audio": False,
        "path": None,
        "peak_db": -120.0,
        "rms": 0.0,
        "sample_rate": TARGET_SAMPLE_RATE,
        "duration_sec": float(duration_sec),
        "error": "",
    }

    if skip:
        output_wav.unlink(missing_ok=True)
        base_result["error"] = skip_reason or "skipped"
        return base_result

    if os.name != "nt":
        output_wav.unlink(missing_ok=True)
        base_result["available"] = False
        base_result["error"] = "WASAPI audio capture is only available on Windows"
        return base_result

    t0 = start_time if start_time is not None else time.monotonic()
    deadline = t0 + max(0.2, float(duration_sec))

    ole32 = ctypes.WinDLL("ole32", use_last_error=False)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    need_uninit = hr_init in (0, 1)
    if hr_init not in (0, 1, RPC_E_CHANGED_MODE):
        output_wav.unlink(missing_ok=True)
        base_result["error"] = f"CoInitializeEx failed: 0x{hr_init & 0xFFFFFFFF:08X}"
        return base_result

    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    audio_client = ctypes.c_void_p()
    capture_client = ctypes.c_void_p()
    mix_fmt_ptr = ctypes.c_void_p()
    started = False

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDEVICE_ENUMERATOR),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDEVICE_ENUMERATOR),
            ctypes.byref(enumerator),
        )
        if hr != 0 or not enumerator:
            raise OSError(f"CoCreateInstance(MMDeviceEnumerator) failed: 0x{hr & 0xFFFFFFFF:08X}")

        get_default = _com_method(
            enumerator, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )
        hr = get_default(enumerator, data_flow, E_CONSOLE, ctypes.byref(device))
        if hr != 0 or not device:
            raise OSError(f"GetDefaultAudioEndpoint(flow={data_flow}) failed: 0x{hr & 0xFFFFFFFF:08X}")

        activate = _com_method(
            device,
            3,
            ctypes.c_long,
            ctypes.POINTER(GUID),
            DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = activate(device, ctypes.byref(IID_IAUDIO_CLIENT), CLSCTX_ALL, None, ctypes.byref(audio_client))
        if hr != 0 or not audio_client:
            raise OSError(f"IMMDevice::Activate(IAudioClient) failed: 0x{hr & 0xFFFFFFFF:08X}")

        get_mix_format = _com_method(
            audio_client, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
        )
        hr = get_mix_format(audio_client, ctypes.byref(mix_fmt_ptr))
        if hr != 0 or not mix_fmt_ptr:
            raise OSError(f"IAudioClient::GetMixFormat failed: 0x{hr & 0xFFFFFFFF:08X}")

        fmt_info = _parse_wave_format(mix_fmt_ptr)

        initialize = _com_method(
            audio_client,
            3,
            ctypes.c_long,
            ctypes.c_int,
            DWORD,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        # 1 second shared buffer in 100-ns units
        hr = initialize(
            audio_client,
            AUDCLNT_SHAREMODE_SHARED,
            stream_flags,
            10_000_000,
            0,
            mix_fmt_ptr,
            None,
        )
        if hr != 0:
            raise OSError(f"IAudioClient::Initialize failed: 0x{hr & 0xFFFFFFFF:08X}")

        get_service = _com_method(
            audio_client,
            14,
            ctypes.c_long,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = get_service(audio_client, ctypes.byref(IID_IAUDIO_CAPTURE_CLIENT), ctypes.byref(capture_client))
        if hr != 0 or not capture_client:
            raise OSError(f"IAudioClient::GetService(IAudioCaptureClient) failed: 0x{hr & 0xFFFFFFFF:08X}")

        start_fn = _com_method(audio_client, 10, ctypes.c_long)
        stop_fn = _com_method(audio_client, 11, ctypes.c_long)
        get_next_packet = _com_method(
            capture_client, 5, ctypes.c_long, ctypes.POINTER(UINT)
        )
        get_buffer = _com_method(
            capture_client,
            3,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(UINT),
            ctypes.POINTER(DWORD),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        )
        release_buffer = _com_method(capture_client, 4, ctypes.c_long, UINT)

        hr = start_fn(audio_client)
        if hr != 0:
            raise OSError(f"IAudioClient::Start failed: 0x{hr & 0xFFFFFFFF:08X}")
        started = True

        packets: list[tuple[float, list[float]]] = []
        packet_frames = UINT(0)
        data_ptr = ctypes.c_void_p()
        num_frames = UINT(0)
        flags = DWORD(0)
        dev_pos = ctypes.c_uint64(0)
        qpc_pos = ctypes.c_uint64(0)

        while time.monotonic() < deadline:
            hr = get_next_packet(capture_client, ctypes.byref(packet_frames))
            if hr != 0:
                break
            if packet_frames.value == 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.015, remaining))
                continue

            while packet_frames.value > 0:
                hr = get_buffer(
                    capture_client,
                    ctypes.byref(data_ptr),
                    ctypes.byref(num_frames),
                    ctypes.byref(flags),
                    ctypes.byref(dev_pos),
                    ctypes.byref(qpc_pos),
                )
                if hr == AUDCLNT_S_BUFFER_EMPTY:
                    break
                if hr != 0:
                    break

                frames_read = int(num_frames.value)
                t_rel = max(0.0, time.monotonic() - t0)
                if frames_read > 0 and not (flags.value & AUDCLNT_BUFFERFLAGS_SILENT) and data_ptr.value:
                    byte_count = frames_read * fmt_info["block_align"]
                    raw = ctypes.string_at(data_ptr.value, byte_count)
                    mono = pcm_bytes_to_mono_float32(
                        raw,
                        format_kind=fmt_info["format_kind"],
                        bits_per_sample=fmt_info["bits_per_sample"],
                        channels=fmt_info["channels"],
                    )
                    resampled = resample_mono_float32(
                        mono,
                        src_rate=fmt_info["sample_rate"],
                        dst_rate=TARGET_SAMPLE_RATE,
                    )
                    if resampled:
                        packets.append((t_rel, resampled))

                release_buffer(capture_client, frames_read)
                if time.monotonic() >= deadline:
                    break
                hr = get_next_packet(capture_client, ctypes.byref(packet_frames))
                if hr != 0:
                    break

        stop_fn(audio_client)
        started = False

        timeline = align_packets_to_timeline(packets, duration_sec=duration_sec, sample_rate=TARGET_SAMPLE_RATE)
        metrics = compute_audio_metrics(timeline)

        saved_path: str | None = None
        if metrics["has_audio"]:
            write_wav_16k_mono(output_wav, timeline, sample_rate=TARGET_SAMPLE_RATE)
            saved_path = str(output_wav.resolve()).replace("\\", "/")
        else:
            output_wav.unlink(missing_ok=True)

        return {
            "ok": True,
            "available": True,
            "has_audio": metrics["has_audio"],
            "path": saved_path,
            "peak_db": metrics["peak_db"],
            "rms": metrics["rms"],
            "sample_rate": TARGET_SAMPLE_RATE,
            "duration_sec": float(duration_sec),
            "error": "",
        }
    except Exception as exc:
        output_wav.unlink(missing_ok=True)
        base_result["error"] = str(exc)
        return base_result
    finally:
        if started and audio_client:
            try:
                _com_method(audio_client, 11, ctypes.c_long)(audio_client)
            except Exception:
                pass
        if mix_fmt_ptr:
            ole32.CoTaskMemFree(mix_fmt_ptr)
        _com_release(capture_client)
        _com_release(audio_client)
        _com_release(device)
        _com_release(enumerator)
        if need_uninit:
            ole32.CoUninitialize()


def _cleanup_extra_frames(output_dir: Path, frame_count: int) -> None:
    for p in output_dir.glob("pet_peek_frame_*.jpg"):
        stem = p.stem
        suffix = stem.replace("pet_peek_frame_", "", 1)
        try:
            idx = int(suffix)
        except ValueError:
            continue
        if idx < 1 or idx > frame_count:
            p.unlink(missing_ok=True)


def capture_peek_clip(
    output_dir: Path,
    duration: float = 5.0,
    frame_count: int = 5,
    max_width: int = 1280,
    jpeg_quality: int = 78,
    capture_system_audio: bool = True,
    capture_mic_audio: bool = True,
    window_title_fn=None,
) -> dict:
    """Capture 5s multi-frame screen clip alongside system loopback and mic audio."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    duration = max(0.5, float(duration))
    frame_count = max(1, int(frame_count))
    _cleanup_extra_frames(out_dir, frame_count)

    system_wav = out_dir / "pet_peek_audio_system.wav"
    mic_wav = out_dir / "pet_peek_audio_mic.wav"

    start_time = time.monotonic()
    audio_results: dict[str, dict] = {}

    def _run_sys() -> None:
        audio_results["system"] = capture_wasapi_stream(
            data_flow=E_RENDER,
            stream_flags=AUDCLNT_STREAMFLAGS_LOOPBACK,
            duration_sec=duration,
            output_wav=system_wav,
            start_time=start_time,
            skip=not capture_system_audio,
            skip_reason="system audio disabled",
        )

    def _run_mic() -> None:
        audio_results["mic"] = capture_wasapi_stream(
            data_flow=E_CAPTURE,
            stream_flags=0,
            duration_sec=duration,
            output_wav=mic_wav,
            start_time=start_time,
            skip=not capture_mic_audio,
            skip_reason="mic audio skipped",
        )

    sys_thread = threading.Thread(target=_run_sys, daemon=True)
    mic_thread = threading.Thread(target=_run_mic, daemon=True)
    sys_thread.start()
    mic_thread.start()

    frames: list[dict] = []
    window_titles: list[str] = []
    seen_titles: set[str] = set()
    latest_path = out_dir / "pet_screen_latest.jpg"
    latest_saved: str | None = None

    interval = duration / frame_count
    for idx in range(frame_count):
        target_offset = idx * interval
        wait_sec = (start_time + target_offset) - time.monotonic()
        if wait_sec > 0:
            time.sleep(wait_sec)

        actual_offset = round(max(0.0, time.monotonic() - start_time), 2)
        title = ""
        if callable(window_title_fn):
            try:
                title = str(window_title_fn() or "").strip()
            except Exception:
                title = ""
        if title and title not in seen_titles:
            seen_titles.add(title)
            window_titles.append(title)

        frame_path = out_dir / f"pet_peek_frame_{idx + 1}.jpg"
        if ImageGrab is None or Image is None:
            continue
        try:
            img = ImageGrab.grab(all_screens=False)
            if img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            if w > max_width:
                new_h = max(1, int(h * (max_width / w)))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
            img.save(frame_path, format="JPEG", quality=jpeg_quality, optimize=True)
            norm_frame = str(frame_path.resolve()).replace("\\", "/")
            if idx == frame_count - 1:
                img.save(latest_path, format="JPEG", quality=jpeg_quality, optimize=True)
                latest_saved = str(latest_path.resolve()).replace("\\", "/")
            frames.append({
                "index": idx + 1,
                "offset_sec": actual_offset,
                "path": norm_frame,
                "window_title": title,
            })
        except Exception:
            continue

    if latest_saved is None and frames:
        try:
            last_file = Path(frames[-1]["path"])
            if last_file.exists():
                latest_path.write_bytes(last_file.read_bytes())
                latest_saved = str(latest_path.resolve()).replace("\\", "/")
        except Exception:
            pass

    join_deadline = start_time + duration + 4.0
    for th in (sys_thread, mic_thread):
        rem = max(0.5, join_deadline - time.monotonic())
        th.join(timeout=rem)

    def _fallback_audio_entry(key: str) -> dict:
        if key in audio_results:
            return audio_results[key]
        return {
            "ok": False,
            "available": os.name == "nt",
            "has_audio": False,
            "path": None,
            "peak_db": -120.0,
            "rms": 0.0,
            "sample_rate": TARGET_SAMPLE_RATE,
            "duration_sec": float(duration),
            "error": "audio capture thread timed out",
        }

    return {
        "duration_sec": float(duration),
        "frame_count": len(frames),
        "frames": frames,
        "latest_screen_path": latest_saved,
        "window_titles": window_titles,
        "audio": {
            "system": _fallback_audio_entry("system"),
            "mic": _fallback_audio_entry("mic"),
        },
    }
