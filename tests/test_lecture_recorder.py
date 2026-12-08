"""Unit and mocked-stream integration tests for cross-platform lecture_recorder."""

from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import struct
import sys
import threading
import time
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import lecture_recorder as lr  # noqa: E402


def _make_sine_pcm(duration_sec: float, freq_hz: float = 440.0, amp: int = 8000) -> bytes:
    """Generate 16kHz 16-bit mono PCM sine wave bytes."""
    total_samples = int(lr.SAMPLE_RATE * duration_sec)
    samples = [
        int(amp * math.sin(2.0 * math.pi * freq_hz * i / lr.SAMPLE_RATE))
        for i in range(total_samples)
    ]
    return struct.pack(f"<{total_samples}h", *samples)


def test_parse_avfoundation_audio_devices_ignores_video_section():
    sample_stderr = """
[AVFoundation indev @ 0x1234] AVFoundation video devices:
[AVFoundation indev @ 0x1234] [0] FaceTime HD Camera
[AVFoundation indev @ 0x1234] [1] Capture screen 0
[AVFoundation indev @ 0x1234] AVFoundation audio devices:
[AVFoundation indev @ 0x1234] [0] MacBook Pro 麦克风
[AVFoundation indev @ 0x1234] [1] AirPods Pro
[AVFoundation indev @ 0x1234] [2] BlackHole 2ch
"""
    devices = lr.parse_avfoundation_audio_devices(sample_stderr)
    assert devices == [
        {"index": 0, "name": "MacBook Pro 麦克风", "channels": 1, "backend": "avfoundation"},
        {"index": 1, "name": "AirPods Pro", "channels": 1, "backend": "avfoundation"},
        {"index": 2, "name": "BlackHole 2ch", "channels": 1, "backend": "avfoundation"},
    ]


def test_resolve_macos_capture_ffmpeg_skips_non_avfoundation_binary(monkeypatch):
    candidates = ["/bundled/ffmpeg", "/opt/homebrew/bin/ffmpeg"]
    monkeypatch.setattr(lr, "_candidate_ffmpeg_paths", lambda: candidates)

    def fake_run(cmd, **_kwargs):
        exe = cmd[0]
        if exe == "/bundled/ffmpeg":
            return SimpleNamespace(stdout="Devices:\n D. = Demuxing supported\n", stderr="")
        return SimpleNamespace(stdout="Devices:\n D  avfoundation    AVFoundation input device\n", stderr="")

    monkeypatch.setattr(lr.subprocess, "run", fake_run)
    assert lr.resolve_macos_capture_ffmpeg() == "/opt/homebrew/bin/ffmpeg"


def test_is_pid_alive_posix(monkeypatch):
    monkeypatch.setattr(lr.sys, "platform", "darwin")
    assert lr.is_pid_alive(None) is False
    assert lr.is_pid_alive(0) is False

    monkeypatch.setattr(lr.os, "kill", lambda _pid, _sig: None)
    assert lr.is_pid_alive(12345) is True

    def raise_perm(_pid, _sig):
        raise PermissionError("not owner")

    monkeypatch.setattr(lr.os, "kill", raise_perm)
    assert lr.is_pid_alive(12345) is True

    def raise_missing(_pid, _sig):
        raise ProcessLookupError("no such process")

    monkeypatch.setattr(lr.os, "kill", raise_missing)
    assert lr.is_pid_alive(12345) is False


def test_capture_avfoundation_end_to_end_transcode_and_merge(tmp_path, monkeypatch):
    out_dir = tmp_path / "audio"
    out_dir.mkdir()
    merged_out = tmp_path / "merged_macos.mp3"
    pcm_payload = _make_sine_pcm(4.5)

    class FakePopen:
        def __init__(self, _cmd, **_kwargs):
            self.stdout = io.BytesIO(pcm_payload)
            self.stderr = io.BytesIO(b"")
            self.returncode = 0

        def poll(self):
            return self.returncode

        def send_signal(self, _sig):
            self.returncode = 0

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    real_popen = lr.subprocess.Popen

    def selective_popen(cmd, **kwargs):
        if cmd and cmd[0] == "/opt/homebrew/bin/ffmpeg":
            return FakePopen(cmd, **kwargs)
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(lr.subprocess, "Popen", selective_popen)

    ffmpeg_exe = lr.resolve_ffmpeg_exe()
    session = lr.SegmentSession(
        out_dir=str(out_dir),
        ffmpeg_exe=ffmpeg_exe,
        merged_mp3_path=str(merged_out),
        segment_seconds=2,
        start_index=1,
        start_offset_sec=0.0,
        pre_existing_chunks=0,
        device=0,
        device_name="MacBook Pro Microphone",
        backend_name="avfoundation",
    )

    rc = lr.capture_avfoundation(
        session=session,
        capture_ffmpeg="/opt/homebrew/bin/ffmpeg",
        device=0,
        stop_requested=threading.Event(),
        stop_file=str(out_dir / "STOP"),
        max_seconds=0,
    )
    assert rc == 0

    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "stopped"
    assert status["backend"] == "avfoundation"
    assert status["total_completed_chunks"] == 3
    assert status["recent_peak"] > 0
    assert status["recent_rms"] > 0

    segments = lr.read_segments(str(out_dir / "segments.jsonl"))
    assert len(segments) == 3
    assert (out_dir / "chunk_0001.mp3").is_file()
    assert (out_dir / "chunk_0002.mp3").is_file()
    assert (out_dir / "chunk_0003.mp3").is_file()
    assert merged_out.is_file() and merged_out.stat().st_size > 0


def test_capture_avfoundation_stop_file_graceful_shutdown(tmp_path, monkeypatch):
    out_dir = tmp_path / "audio"
    out_dir.mkdir()
    merged_out = tmp_path / "merged_stop.mp3"
    stop_file = out_dir / "STOP"
    one_sec_pcm = _make_sine_pcm(1.0)

    class StreamingPopen:
        def __init__(self, _cmd, **_kwargs):
            r_fd, w_fd = os.pipe()
            self.stdout = os.fdopen(r_fd, "rb")
            self._writer = os.fdopen(w_fd, "wb")
            self.stderr = io.BytesIO(b"")
            self.returncode = None
            self._stop_feed = threading.Event()
            self._feeder = threading.Thread(target=self._feed, daemon=True)
            self._feeder.start()

        def _feed(self):
            try:
                while not self._stop_feed.is_set():
                    self._writer.write(one_sec_pcm)
                    self._writer.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            finally:
                try:
                    self._writer.close()
                except OSError:
                    pass

        def poll(self):
            return self.returncode

        def _halt(self):
            self._stop_feed.set()
            try:
                self._writer.close()
            except OSError:
                pass
            self.returncode = 0

        def send_signal(self, _sig):
            self._halt()

        def terminate(self):
            self._halt()

        def wait(self, timeout=None):
            self._feeder.join(timeout=1.0)
            return 0

        def kill(self):
            self._halt()

    real_popen = lr.subprocess.Popen

    def selective_popen(cmd, **kwargs):
        if cmd and cmd[0] == "/opt/homebrew/bin/ffmpeg":
            return StreamingPopen(cmd, **kwargs)
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(lr.subprocess, "Popen", selective_popen)

    ffmpeg_exe = lr.resolve_ffmpeg_exe()
    session = lr.SegmentSession(
        out_dir=str(out_dir),
        ffmpeg_exe=ffmpeg_exe,
        merged_mp3_path=str(merged_out),
        segment_seconds=1,
        start_index=1,
        start_offset_sec=0.0,
        pre_existing_chunks=0,
        device=0,
        device_name="MacBook Pro Microphone",
        backend_name="avfoundation",
    )

    def trigger_stop():
        time.sleep(0.6)
        stop_file.write_text("stop", encoding="utf-8")

    threading.Thread(target=trigger_stop, daemon=True).start()
    rc = lr.capture_avfoundation(
        session=session,
        capture_ffmpeg="/opt/homebrew/bin/ffmpeg",
        device=0,
        stop_requested=threading.Event(),
        stop_file=str(stop_file),
        max_seconds=0,
    )
    assert rc == 0
    assert merged_out.is_file() and merged_out.stat().st_size > 0
    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "stopped"


def test_sanitize_filename_and_resolve_merged_path(tmp_path):
    assert lr.sanitize_filename('  CS101: AI/ML <2026>?  ') == "CS101_AI_ML_2026"
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    default_path = lr.resolve_merged_path(str(audio_dir), None, "离散数学:图论")
    assert Path(default_path).parent == tmp_path
    assert Path(default_path).name.startswith("完整录音_离散数学_图论_")
    assert default_path.endswith(".mp3")

    explicit = tmp_path / "custom.mp3"
    assert lr.resolve_merged_path(str(audio_dir), str(explicit), "ignored") == str(explicit)
