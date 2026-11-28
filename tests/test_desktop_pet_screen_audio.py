"""Unit tests for Desktop Pet 5s 5-frame screen + dual-source WASAPI audio capture."""
from __future__ import annotations

import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import desktop_pet.pet_waiter as pet_waiter
import desktop_pet.screen_audio_capture as sac


class ScreenAudioCaptureTests(unittest.TestCase):
    def test_non_windows_degrades_gracefully_and_cleans_old_wav(self):
        if os.name == "nt":
            self.skipTest("Linux/non-Windows degradation check")
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "pet_peek_audio_system.wav"
            wav_path.write_bytes(b"stale-wav")
            res = sac.capture_wasapi_stream(
                data_flow=sac.E_RENDER,
                stream_flags=sac.AUDCLNT_STREAMFLAGS_LOOPBACK,
                duration_sec=1.0,
                output_wav=wav_path,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["available"])
            self.assertFalse(res["has_audio"])
            self.assertIsNone(res["path"])
            self.assertFalse(wav_path.exists())

    def test_skip_cleans_old_wav(self):
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "pet_peek_audio_mic.wav"
            wav_path.write_bytes(b"stale-mic")
            res = sac.capture_wasapi_stream(
                data_flow=sac.E_CAPTURE,
                stream_flags=0,
                duration_sec=1.0,
                output_wav=wav_path,
                skip=True,
                skip_reason="mic busy",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "mic busy")
            self.assertFalse(wav_path.exists())

    def test_pcm_and_float32_decode_and_mono_mix(self):
        # Stereo 16-bit PCM: frame0=(0.5, -0.5) -> 0.0, frame1=(0.5, 0.5) -> 0.5
        s16 = struct.pack("<4h", 16384, -16384, 16384, 16384)
        for use_np in (True, False):
            mono16 = sac.pcm_bytes_to_mono_float32(s16, "pcm", 16, 2, use_numpy=use_np)
            self.assertEqual(len(mono16), 2)
            self.assertAlmostEqual(mono16[0], 0.0, places=3)
            self.assertAlmostEqual(mono16[1], 0.5, places=3)

        # Stereo float32: frame0=(0.2, 0.6) -> 0.4
        f32 = struct.pack("<2f", 0.2, 0.6)
        for use_np in (True, False):
            monof = sac.pcm_bytes_to_mono_float32(f32, "ieee_float", 32, 2, use_numpy=use_np)
            self.assertEqual(len(monof), 1)
            self.assertAlmostEqual(monof[0], 0.4, places=5)

        # Mono 24-bit PCM: +0.5 and -0.5
        pos = (4194304).to_bytes(3, "little", signed=True)
        neg = (-4194304).to_bytes(3, "little", signed=True)
        for use_np in (True, False):
            mono24 = sac.pcm_bytes_to_mono_float32(pos + neg, "pcm", 24, 1, use_numpy=use_np)
            self.assertEqual(len(mono24), 2)
            self.assertAlmostEqual(mono24[0], 0.5, places=4)
            self.assertAlmostEqual(mono24[1], -0.5, places=4)

    def test_resample_16k_numpy_and_python_fallback(self):
        # 48kHz -> 16kHz (1/3 length)
        src = [i / 480.0 for i in range(480)]
        res_np = sac.resample_mono_float32(src, 48000, 16000, use_numpy=True)
        res_py = sac.resample_mono_float32(src, 48000, 16000, use_numpy=False)
        self.assertEqual(len(res_np), 160)
        self.assertEqual(len(res_py), 160)
        self.assertAlmostEqual(res_np[0], res_py[0], places=4)
        self.assertAlmostEqual(res_np[-1], res_py[-1], places=2)

    def test_timeline_alignment(self):
        packets = [
            (0.5, [0.1] * 1600),
            (1.5, [0.2] * 1600),
        ]
        tl = sac.align_packets_to_timeline(packets, duration_sec=2.0, sample_rate=16000)
        self.assertEqual(len(tl), 32000)
        # First packet starts at 0.5 - 0.1 = 0.4s -> sample 6400
        self.assertAlmostEqual(tl[6400], 0.1, places=5)
        # Second packet starts at 1.5 - 0.1 = 1.4s -> sample 22400
        self.assertAlmostEqual(tl[22400], 0.2, places=5)
        self.assertAlmostEqual(tl[0], 0.0, places=5)

    def test_silence_threshold_metrics(self):
        silent = [0.0005] * 100
        m_silent = sac.compute_audio_metrics(silent)
        self.assertFalse(m_silent["has_audio"])

        loud = [0.05] * 100
        m_loud = sac.compute_audio_metrics(loud)
        self.assertTrue(m_loud["has_audio"])
        self.assertGreater(m_loud["peak_db"], -30.0)

    def test_cleanup_extra_frames(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "pet_peek_frame_1.jpg").write_bytes(b"1")
            (d / "pet_peek_frame_5.jpg").write_bytes(b"5")
            (d / "pet_peek_frame_6.jpg").write_bytes(b"6")
            sac._cleanup_extra_frames(d, 5)
            self.assertTrue((d / "pet_peek_frame_1.jpg").exists())
            self.assertTrue((d / "pet_peek_frame_5.jpg").exists())
            self.assertFalse((d / "pet_peek_frame_6.jpg").exists())

    def test_capture_peek_clip_5_frames_mock(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_img = Image.new("RGB", (1600, 900), color=(40, 60, 80))

            def fake_wasapi(**kwargs):
                return {
                    "ok": True,
                    "available": True,
                    "has_audio": kwargs["data_flow"] == sac.E_RENDER,
                    "path": str(kwargs["output_wav"]).replace("\\", "/") if kwargs["data_flow"] == sac.E_RENDER else None,
                    "peak_db": -12.3 if kwargs["data_flow"] == sac.E_RENDER else -120.0,
                    "rms": 0.1 if kwargs["data_flow"] == sac.E_RENDER else 0.0,
                    "sample_rate": 16000,
                    "duration_sec": 5.0,
                    "error": "",
                }

            titles = ["Editor", "Editor", "Browser", "Browser", "Terminal"]
            title_iter = iter(titles)

            from types import SimpleNamespace
            fake_grab = SimpleNamespace(grab=lambda all_screens=False: fake_img)

            with (
                patch.object(sac, "capture_wasapi_stream", side_effect=fake_wasapi),
                patch.object(sac, "ImageGrab", fake_grab),
                patch.object(sac.time, "sleep", return_value=None),
            ):
                clip = sac.capture_peek_clip(
                    d,
                    duration=5.0,
                    frame_count=5,
                    window_title_fn=lambda: next(title_iter, "Terminal"),
                )

            self.assertEqual(clip["frame_count"], 5)
            self.assertEqual(len(clip["frames"]), 5)
            self.assertEqual(clip["window_titles"], ["Editor", "Browser", "Terminal"])
            self.assertIsNotNone(clip["latest_screen_path"])
            self.assertTrue((d / "pet_screen_latest.jpg").exists())
            self.assertTrue(clip["audio"]["system"]["has_audio"])
            self.assertFalse(clip["audio"]["mic"]["has_audio"])


class PetWaiterRenderPromptTests(unittest.TestCase):
    def _base_pack(self):
        return {"voice_transcript": "", "memory_pack": {"ok": True}, "bili_presence": {}}

    def _base_state(self):
        return {"turns": 1, "max_turns": 10, "rolling_summary": ""}

    def test_render_prompt_5_frames_and_audio_variants(self):
        frames = [
            {"index": i, "offset_sec": float(i - 1), "path": f"/tmp/frame_{i}.jpg", "window_title": "App"}
            for i in range(1, 6)
        ]

        variants = [
            # system only
            (
                {
                    "system": {"ok": True, "has_audio": True, "path": "/tmp/sys.wav", "peak_db": -10.5},
                    "mic": {"ok": True, "has_audio": False, "path": None},
                },
                ["电脑声音: 有声音（请并行 read_file 收听", "/tmp/sys.wav", "麦克风: 安静/无明显声音"],
            ),
            # mic only
            (
                {
                    "system": {"ok": True, "has_audio": False, "path": None},
                    "mic": {"ok": True, "has_audio": True, "path": "/tmp/mic.wav", "peak_db": -14.2},
                },
                ["电脑声音: 安静/无明显声音", "麦克风: 有声音（请并行 read_file 收听", "/tmp/mic.wav"],
            ),
            # both active
            (
                {
                    "system": {"ok": True, "has_audio": True, "path": "/tmp/sys.wav", "peak_db": -9.0},
                    "mic": {"ok": True, "has_audio": True, "path": "/tmp/mic.wav", "peak_db": -11.0},
                },
                ["电脑声音: 有声音", "麦克风: 有声音"],
            ),
            # both silent
            (
                {
                    "system": {"ok": True, "has_audio": False, "path": None},
                    "mic": {"ok": False, "has_audio": False, "path": None, "error": "unavailable"},
                },
                ["电脑声音: 安静/无明显声音", "麦克风: 未采集/不可用（unavailable）"],
            ),
        ]

        for peek_audio, expected_substrings in variants:
            turn = {
                "turn_id": "t1",
                "mode": "peek",
                "text": "",
                "window_title": "App",
                "screen_frames": frames,
                "peek_audio": peek_audio,
                "peek_duration_sec": 5.0,
                "window_titles": ["App", "Browser"],
            }
            prompt = pet_waiter.render_prompt(turn, self._base_pack(), self._base_state())
            self.assertIn("定时查看5秒屏幕与声音", prompt)
            self.assertIn("共 5 帧", prompt)
            self.assertIn("第5帧", prompt)
            self.assertIn("期间窗口切换: App -> Browser", prompt)
            self.assertIn("务必标记 private", prompt)
            for sub in expected_substrings:
                self.assertIn(sub, prompt)

    def test_render_prompt_single_frame_compat(self):
        turn = {
            "turn_id": "t2",
            "mode": "peek",
            "text": "",
            "window_title": "Editor",
            "screen_path": "/tmp/pet_screen_latest.jpg",
        }
        prompt = pet_waiter.render_prompt(turn, self._base_pack(), self._base_state())
        self.assertIn("主动看屏幕并吐槽", prompt)
        self.assertIn("屏幕截图（请先 read_file 查看", prompt)
        self.assertIn("/tmp/pet_screen_latest.jpg", prompt)
        self.assertNotIn("5秒连续屏幕画面", prompt)


if __name__ == "__main__":
    unittest.main()
