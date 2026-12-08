"""Continuous segmented audio recorder for Windows (WinMM) and macOS (AVFoundation)."""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import json
import math
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import wave

try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None

SAMPLE_RATE = 16000
CHANNELS = 1
BITS_PER_SAMPLE = 16
BYTES_PER_SAMPLE = BITS_PER_SAMPLE // 8
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE
NUM_BUFFERS = 8
BUFFER_BYTES = BYTES_PER_SECOND  # 1 second per buffer

WAVE_FORMAT_PCM = 1
WHDR_DONE = 0x00000001
MMSYSERR_NOERROR = 0

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5
STILL_ACTIVE = 259
CHUNK_PATTERN = re.compile(r"^chunk_(\d+)\.mp3$")
AVFOUNDATION_DEVICE_PATTERN = re.compile(r"\[AVFoundation[^\]]*\]\s+\[(\d+)\]\s+(.+)")


def configure_stdio() -> None:
    """Ensure UTF-8 stdout/stderr on Windows and POSIX consoles."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


if sys.platform == "win32":
    from ctypes import wintypes

    class WAVEFORMATEX(ctypes.Structure):
        """Windows WAVEFORMATEX structure."""

        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class WAVEHDR(ctypes.Structure):
        """Windows WAVEHDR structure with 64-bit safe pointer/size fields."""

        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    class WAVEINCAPSW(ctypes.Structure):
        """Windows WAVEINCAPSW structure."""

        _fields_ = [
            ("wMid", wintypes.WORD),
            ("wPid", wintypes.WORD),
            ("vDriverVersion", wintypes.UINT),
            ("szPname", ctypes.c_wchar * 32),
            ("dwFormats", wintypes.DWORD),
            ("wChannels", wintypes.WORD),
            ("wReserved1", wintypes.WORD),
        ]

    def setup_winmm():
        """Load winmm.dll and configure 64-bit safe argtypes/restype."""
        winmm = ctypes.WinDLL("winmm")

        winmm.waveInGetNumDevs.argtypes = []
        winmm.waveInGetNumDevs.restype = wintypes.UINT

        winmm.waveInGetDevCapsW.argtypes = [
            ctypes.c_size_t,
            ctypes.POINTER(WAVEINCAPSW),
            wintypes.UINT,
        ]
        winmm.waveInGetDevCapsW.restype = wintypes.UINT

        winmm.waveInOpen.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        winmm.waveInOpen.restype = wintypes.UINT

        for fn_name in (
            "waveInPrepareHeader",
            "waveInAddBuffer",
            "waveInUnprepareHeader",
        ):
            fn = getattr(winmm, fn_name)
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
            fn.restype = wintypes.UINT

        for fn_name in ("waveInStart", "waveInStop", "waveInReset", "waveInClose"):
            fn = getattr(winmm, fn_name)
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = wintypes.UINT

        return winmm


def _candidate_ffmpeg_paths() -> list[str]:
    """Return ordered, deduplicated candidate ffmpeg executables."""
    candidates: list[str] = []
    env_exe = os.environ.get("IMAGEIO_FFMPEG_EXE")
    if env_exe:
        candidates.append(env_exe)

    which_exe = shutil.which("ffmpeg")
    if which_exe:
        candidates.append(which_exe)

    if sys.platform == "darwin":
        candidates.extend(["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"])

    if imageio_ffmpeg is not None:
        try:
            bundled = imageio_ffmpeg.get_ffmpeg_exe()
            if bundled:
                candidates.append(bundled)
        except Exception:
            pass

    seen: set[str] = set()
    valid: list[str] = []
    for path in candidates:
        norm = os.path.abspath(path) if os.path.sep in path or "/" in path else path
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(norm):
            valid.append(norm)
    return valid


def resolve_ffmpeg_exe() -> str:
    """Resolve an ffmpeg binary for transcoding and concatenation."""
    candidates = _candidate_ffmpeg_paths()
    if candidates:
        return candidates[0]
    if sys.platform == "darwin":
        raise RuntimeError("ffmpeg not found. Install via: brew install ffmpeg")
    raise RuntimeError("ffmpeg not found. Install via: pip install imageio-ffmpeg")


def ffmpeg_supports_avfoundation(ffmpeg_exe: str) -> bool:
    """Return True if the given ffmpeg binary includes the avfoundation device."""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    output = f"{proc.stdout}\n{proc.stderr}".lower()
    return "avfoundation" in output


def resolve_macos_capture_ffmpeg() -> str | None:
    """Return the first ffmpeg binary that supports macOS avfoundation capture."""
    for exe in _candidate_ffmpeg_paths():
        if ffmpeg_supports_avfoundation(exe):
            return exe
    return None


def is_pid_alive(pid: int | None) -> bool:
    """Return True if a process with the given PID is still active."""
    if not pid or pid <= 0:
        return False

    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            # Process exists in another integrity/sandbox context if access is denied.
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def parse_avfoundation_audio_devices(stderr_text: str) -> list[dict]:
    """Parse audio input devices from `ffmpeg -f avfoundation -list_devices true` output."""
    devices: list[dict] = []
    in_audio_section = False
    for line in stderr_text.splitlines():
        if "AVFoundation audio devices:" in line:
            in_audio_section = True
            continue
        if in_audio_section and "AVFoundation " in line and "devices:" in line:
            break
        if not in_audio_section:
            continue
        match = AVFOUNDATION_DEVICE_PATTERN.search(line)
        if match:
            devices.append(
                {
                    "index": int(match.group(1)),
                    "name": match.group(2).strip(),
                    "channels": 1,
                    "backend": "avfoundation",
                }
            )
    return devices


def enumerate_devices() -> list[dict]:
    """List available audio input devices on Windows or macOS."""
    if sys.platform == "win32":
        winmm = setup_winmm()
        num_devs = winmm.waveInGetNumDevs()
        devices: list[dict] = []
        for idx in range(num_devs):
            caps = WAVEINCAPSW()
            name = f"Device {idx}"
            channels = 0
            if winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == MMSYSERR_NOERROR:
                name = caps.szPname
                channels = int(caps.wChannels)
            devices.append(
                {"index": idx, "name": name, "channels": channels, "backend": "winmm"}
            )
        return devices

    if sys.platform == "darwin":
        cap_ffmpeg = resolve_macos_capture_ffmpeg()
        if cap_ffmpeg:
            proc = subprocess.run(
                [cap_ffmpeg, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            return parse_avfoundation_audio_devices(proc.stderr)

        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError(
                "macOS capture requires Homebrew ffmpeg (`brew install ffmpeg`) "
                "with avfoundation support, or `pip install sounddevice`."
            ) from exc

        devices = []
        for idx, dev in enumerate(sd.query_devices()):
            if int(dev.get("max_input_channels", 0)) > 0:
                devices.append(
                    {
                        "index": idx,
                        "name": str(dev.get("name", f"Device {idx}")),
                        "channels": int(dev.get("max_input_channels", 1)),
                        "backend": "sounddevice",
                    }
                )
        return devices

    try:
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError(
            f"Unsupported platform '{sys.platform}' without sounddevice installed."
        ) from exc

    return [
        {
            "index": idx,
            "name": str(dev.get("name", f"Device {idx}")),
            "channels": int(dev.get("max_input_channels", 1)),
            "backend": "sounddevice",
        }
        for idx, dev in enumerate(sd.query_devices())
        if int(dev.get("max_input_channels", 0)) > 0
    ]


def sanitize_filename(name: str) -> str:
    """Strip Windows/macOS-illegal filename characters and collapse whitespace."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    cleaned = re.sub(r"[\s_]+", "_", cleaned).strip(" ._")
    return cleaned


def resolve_merged_path(
    out_dir: str,
    merged_out: str | None,
    title: str | None,
    existing_status: dict | None = None,
) -> str:
    """Determine the target merged MP3 file path."""
    if merged_out:
        return os.path.abspath(merged_out)
    if existing_status and existing_status.get("merged_out"):
        return os.path.abspath(existing_status["merged_out"])
    date_tag = datetime.now().strftime("%Y%m%d")
    parent_dir = os.path.dirname(os.path.abspath(out_dir))
    safe_title = sanitize_filename(title) if title else ""
    filename = f"完整录音_{safe_title}_{date_tag}.mp3" if safe_title else f"完整录音_{date_tag}.mp3"
    return os.path.join(parent_dir, filename)


def format_hms(seconds: float) -> str:
    """Format elapsed seconds as HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def compute_pcm_levels(pcm_bytes: bytes) -> tuple[int, float]:
    """Compute peak amplitude and RMS from 16-bit signed little-endian PCM bytes."""
    count = len(pcm_bytes) // 2
    if count == 0:
        return 0, 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    peak = 0
    sum_sq = 0
    for s in samples:
        a = abs(s)
        if a > peak:
            peak = a
        sum_sq += s * s
    rms = math.sqrt(sum_sq / count)
    return peak, round(rms, 2)


def atomic_write_json(path: str, payload: dict) -> None:
    """Atomically write JSON status to disk with file-lock retries."""
    tmp_path = f"{path}.tmp"
    for attempt in range(5):
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
            return
        except OSError as exc:
            if attempt < 4:
                time.sleep(0.05)
            else:
                print(f"[warn] failed to write {path}: {exc}", file=sys.stderr)


def read_json_safe(path: str) -> dict:
    """Read a JSON file safely, returning an empty dict on error or absence."""
    if not os.path.isfile(path):
        return {}
    for attempt in range(3):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            if attempt < 2:
                time.sleep(0.05)
    return {}


def read_segments(segments_path: str) -> list[dict]:
    """Read valid JSON records from segments.jsonl."""
    if not os.path.isfile(segments_path):
        return []
    records: list[dict] = []
    with open(segments_path, "r", encoding="utf-8") as f:
        for line in f:
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    records.append(obj)
            except json.JSONDecodeError:
                continue
    return records


def list_chunk_mp3s(out_dir: str) -> list[str]:
    """Return sorted full paths of existing non-empty chunk_XXXX.mp3 files."""
    if not os.path.isdir(out_dir):
        return []
    matched: list[tuple[int, str]] = []
    for name in os.listdir(out_dir):
        m = CHUNK_PATTERN.match(name)
        if m:
            full = os.path.join(out_dir, name)
            if os.path.isfile(full) and os.path.getsize(full) > 0:
                matched.append((int(m.group(1)), full))
    matched.sort(key=lambda item: item[0])
    return [item[1] for item in matched]


def compute_resume_state(out_dir: str) -> tuple[int, float, int]:
    """Inspect segments.jsonl and chunk_*.mp3 to determine (next_index, offset_sec, existing_count)."""
    segments = read_segments(os.path.join(out_dir, "segments.jsonl"))
    chunks = list_chunk_mp3s(out_dir)

    max_idx = 0
    max_end_sec = 0.0
    for seg in segments:
        idx = int(seg.get("index", 0) or 0)
        end_sec = float(seg.get("end_sec", 0.0) or 0.0)
        if idx >= max_idx:
            max_idx = idx
            max_end_sec = max(max_end_sec, end_sec)

    for path in chunks:
        m = CHUNK_PATTERN.match(os.path.basename(path))
        if m:
            idx = int(m.group(1))
            if idx > max_idx:
                max_idx = idx

    existing_count = max(len(segments), len(chunks))
    return max_idx + 1, max_end_sec, existing_count


def open_wav_writer(path: str) -> wave.Wave_write:
    """Open a 16kHz 16-bit mono WAV file for writing."""
    wf = wave.open(path, "wb")
    wf.setnchannels(CHANNELS)
    wf.setsampwidth(BYTES_PER_SAMPLE)
    wf.setframerate(SAMPLE_RATE)
    return wf


def merge_mp3_chunks(
    ffmpeg_exe: str,
    mp3_files: list[str],
    merged_path: str,
    out_dir: str,
) -> bool:
    """Concatenate recorded MP3 chunks into a single MP3 file."""
    valid_files = [p for p in mp3_files if os.path.isfile(p) and os.path.getsize(p) > 0]
    if not valid_files:
        return False

    os.makedirs(os.path.dirname(os.path.abspath(merged_path)), exist_ok=True)
    list_path = os.path.join(out_dir, "concat_list.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for file_path in valid_files:
            # Forward slashes avoid Windows backslash escaping issues in ffmpeg concat demuxer
            posix_path = os.path.abspath(file_path).replace("\\", "/").replace("'", "'\\''")
            f.write(f"file '{posix_path}'\n")

    cmd = [
        ffmpeg_exe,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        list_path,
        "-c",
        "copy",
        merged_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        cmd_reencode = [
            ffmpeg_exe,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            list_path,
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-b:a",
            "32k",
            merged_path,
        ]
        res = subprocess.run(cmd_reencode, capture_output=True, text=True, encoding="utf-8", errors="replace")

    try:
        os.remove(list_path)
    except OSError:
        pass
    return res.returncode == 0 and os.path.isfile(merged_path) and os.path.getsize(merged_path) > 0


class SegmentSession:
    """Shared WAV chunker, MP3 transcoder, status writer, and final MP3 merger."""

    def __init__(
        self,
        out_dir: str,
        ffmpeg_exe: str,
        merged_mp3_path: str,
        segment_seconds: int,
        start_index: int,
        start_offset_sec: float,
        pre_existing_chunks: int,
        device: int,
        device_name: str,
        backend_name: str,
    ) -> None:
        self.out_dir = out_dir
        self.ffmpeg_exe = ffmpeg_exe
        self.merged_mp3_path = merged_mp3_path
        self.segment_seconds = max(1, segment_seconds)
        self.segment_target_bytes = self.segment_seconds * BYTES_PER_SECOND
        self.pre_existing_chunks = pre_existing_chunks
        self.device = device
        self.device_name = device_name
        self.backend_name = backend_name

        self.status_path = os.path.join(out_dir, "status.json")
        self.segments_path = os.path.join(out_dir, "segments.jsonl")

        self.chunk_index = max(1, start_index)
        self.chunk_bytes = 0
        self.chunk_peak = 0
        self.chunk_rms_sum = 0.0
        self.chunk_rms_count = 0
        self.chunk_start_sec = max(0.0, start_offset_sec)
        self.total_bytes = int(self.chunk_start_sec * BYTES_PER_SECOND)
        self.session_bytes = 0
        self.recent_peak = 0
        self.recent_rms = 0.0

        self.started_dt = datetime.now()
        self.start_monotonic = time.monotonic()

        self.transcode_queue: queue.Queue[dict | None] = queue.Queue()
        self.completed_mp3s: list[str] = []
        self.completed_lock = threading.Lock()
        self.transcode_errors: list[str] = []

        self.current_wav_path = self._make_wav_path(self.chunk_index)
        self.current_wav = open_wav_writer(self.current_wav_path)
        self.finalized = False

        self.worker_thread = threading.Thread(target=self._transcode_worker, daemon=True)
        self.worker_thread.start()

    def _make_wav_path(self, idx: int) -> str:
        return os.path.join(self.out_dir, f"chunk_{idx:04d}.wav")

    def _make_mp3_path(self, idx: int) -> str:
        return os.path.join(self.out_dir, f"chunk_{idx:04d}.mp3")

    def _transcode_worker(self) -> None:
        while True:
            item = self.transcode_queue.get()
            if item is None:
                self.transcode_queue.task_done()
                break
            wav_path = item["wav_path"]
            mp3_path = item["mp3_path"]
            cmd = [
                self.ffmpeg_exe,
                "-y",
                "-loglevel",
                "error",
                "-i",
                wav_path,
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                str(CHANNELS),
                "-b:a",
                "32k",
                mp3_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode == 0 and os.path.isfile(mp3_path):
                try:
                    os.remove(wav_path)
                except OSError:
                    pass
                record = {
                    "index": item["index"],
                    "file": mp3_path,
                    "start_sec": round(item["start_sec"], 2),
                    "end_sec": round(item["end_sec"], 2),
                    "start_time": format_hms(item["start_sec"]),
                    "end_time": format_hms(item["end_sec"]),
                    "duration_sec": round(item["duration_sec"], 2),
                    "peak": item["peak"],
                    "rms": item["rms"],
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                }
                with open(self.segments_path, "a", encoding="utf-8") as sf:
                    sf.write(json.dumps(record, ensure_ascii=False) + "\n")
                with self.completed_lock:
                    self.completed_mp3s.append(mp3_path)
            else:
                self.transcode_errors.append(proc.stderr.strip() or f"ffmpeg exit {proc.returncode}")
            self.transcode_queue.task_done()

    def _enqueue_current_chunk(self, open_next: bool) -> None:
        self.current_wav.close()
        duration_sec = self.chunk_bytes / BYTES_PER_SECOND
        if self.chunk_bytes > 0:
            avg_rms = round(self.chunk_rms_sum / self.chunk_rms_count, 2) if self.chunk_rms_count else 0.0
            self.transcode_queue.put(
                {
                    "index": self.chunk_index,
                    "wav_path": self.current_wav_path,
                    "mp3_path": self._make_mp3_path(self.chunk_index),
                    "start_sec": self.chunk_start_sec,
                    "end_sec": self.chunk_start_sec + duration_sec,
                    "duration_sec": duration_sec,
                    "peak": self.chunk_peak,
                    "rms": avg_rms,
                }
            )
        else:
            try:
                os.remove(self.current_wav_path)
            except OSError:
                pass

        if open_next:
            self.chunk_index += 1
            self.chunk_start_sec += duration_sec
            self.chunk_bytes = 0
            self.chunk_peak = 0
            self.chunk_rms_sum = 0.0
            self.chunk_rms_count = 0
            self.current_wav_path = self._make_wav_path(self.chunk_index)
            self.current_wav = open_wav_writer(self.current_wav_path)

    def feed_pcm(self, pcm_data: bytes) -> None:
        """Feed 16kHz 16-bit mono PCM bytes into the active chunk and rotate when full."""
        if not pcm_data:
            return
        # Ensure sample alignment (2 bytes per sample)
        usable = len(pcm_data) - (len(pcm_data) % BYTES_PER_SAMPLE)
        if usable <= 0:
            return
        aligned = pcm_data[:usable]

        offset = 0
        while offset < usable:
            remaining_in_chunk = self.segment_target_bytes - self.chunk_bytes
            take = min(usable - offset, remaining_in_chunk)
            take -= take % BYTES_PER_SAMPLE
            if take <= 0:
                self._enqueue_current_chunk(open_next=True)
                continue
            piece = aligned[offset : offset + take]
            self.current_wav.writeframesraw(piece)
            peak, rms = compute_pcm_levels(piece)
            self.recent_peak = peak
            self.recent_rms = rms
            if peak > self.chunk_peak:
                self.chunk_peak = peak
            self.chunk_rms_sum += rms
            self.chunk_rms_count += 1
            self.chunk_bytes += take
            self.total_bytes += take
            self.session_bytes += take
            offset += take
            if self.chunk_bytes >= self.segment_target_bytes:
                self._enqueue_current_chunk(open_next=True)

    def write_status(self, state: str, error: str | None = None) -> None:
        """Write current status payload atomically to status.json."""
        with self.completed_lock:
            done_count = len(self.completed_mp3s)
        payload = {
            "state": state,
            "platform": sys.platform,
            "backend": self.backend_name,
            "pid": os.getpid(),
            "device": self.device,
            "device_name": self.device_name,
            "started_at": self.started_dt.isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_sec": round(self.total_bytes / BYTES_PER_SECOND, 2),
            "wall_elapsed_sec": round(time.monotonic() - self.start_monotonic, 2),
            "current_chunk": self.chunk_index,
            "session_completed_chunks": done_count,
            "total_completed_chunks": self.pre_existing_chunks + done_count,
            "recent_peak": self.recent_peak,
            "recent_rms": self.recent_rms,
            "segment_seconds": self.segment_seconds,
            "merged_out": self.merged_mp3_path,
            "transcode_errors": self.transcode_errors[-5:],
        }
        if error:
            payload["error"] = error
        atomic_write_json(self.status_path, payload)

    def finalize(self, final_state: str = "stopped", error: str | None = None) -> None:
        """Flush final WAV chunk, finish transcoding, merge MP3s, and write final status."""
        if self.finalized:
            return
        self.finalized = True
        self.write_status("stopping", error=error)
        self._enqueue_current_chunk(open_next=False)
        self.transcode_queue.put(None)
        self.worker_thread.join(timeout=60)

        all_mp3s = list_chunk_mp3s(self.out_dir)
        if all_mp3s:
            merge_mp3_chunks(self.ffmpeg_exe, all_mp3s, self.merged_mp3_path, self.out_dir)

        self.write_status(final_state, error=error)


def capture_winmm(
    session: SegmentSession,
    device: int,
    stop_requested: threading.Event,
    stop_file: str,
    max_seconds: int,
) -> int:
    """Capture audio on Windows using WinMM ring buffers."""
    winmm = setup_winmm()
    fmt = WAVEFORMATEX(
        wFormatTag=WAVE_FORMAT_PCM,
        nChannels=CHANNELS,
        nSamplesPerSec=SAMPLE_RATE,
        nAvgBytesPerSec=BYTES_PER_SECOND,
        nBlockAlign=CHANNELS * BYTES_PER_SAMPLE,
        wBitsPerSample=BITS_PER_SAMPLE,
        cbSize=0,
    )

    handle = ctypes.c_void_p()
    res = winmm.waveInOpen(ctypes.byref(handle), device, ctypes.byref(fmt), 0, 0, 0)
    if res != MMSYSERR_NOERROR:
        session.finalize(final_state="error", error=f"waveInOpen failed with code {res}")
        return 1

    buffers = [ctypes.create_string_buffer(BUFFER_BYTES) for _ in range(NUM_BUFFERS)]
    headers = [
        WAVEHDR(
            lpData=ctypes.cast(buf, ctypes.c_char_p),
            dwBufferLength=BUFFER_BYTES,
            dwBytesRecorded=0,
            dwUser=0,
            dwFlags=0,
            dwLoops=0,
            lpNext=None,
            reserved=0,
        )
        for buf in buffers
    ]

    for hdr in headers:
        r_prep = winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
        r_add = winmm.waveInAddBuffer(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
        if r_prep != MMSYSERR_NOERROR or r_add != MMSYSERR_NOERROR:
            winmm.waveInClose(handle)
            session.finalize(final_state="error", error=f"Buffer setup failed (prep={r_prep}, add={r_add})")
            return 1

    r_start = winmm.waveInStart(handle)
    if r_start != MMSYSERR_NOERROR:
        winmm.waveInClose(handle)
        session.finalize(final_state="error", error=f"waveInStart failed with code {r_start}")
        return 1

    session.write_status("recording")
    buf_cursor = 0
    last_status_write = 0.0

    try:
        while not stop_requested.is_set():
            if os.path.exists(stop_file):
                stop_requested.set()
                break
            if max_seconds > 0 and (time.monotonic() - session.start_monotonic) >= max_seconds:
                stop_requested.set()
                break

            processed_any = False
            for _ in range(NUM_BUFFERS):
                hdr = headers[buf_cursor]
                if hdr.dwFlags & WHDR_DONE:
                    recorded = hdr.dwBytesRecorded
                    if recorded > 0:
                        session.feed_pcm(buffers[buf_cursor].raw[:recorded])

                    winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    hdr.dwFlags = 0
                    hdr.dwBytesRecorded = 0
                    winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveInAddBuffer(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))

                    buf_cursor = (buf_cursor + 1) % NUM_BUFFERS
                    processed_any = True
                else:
                    break

            now = time.monotonic()
            if now - last_status_write >= 2.0:
                session.write_status("recording")
                last_status_write = now

            if not processed_any:
                time.sleep(0.05)
    finally:
        winmm.waveInStop(handle)
        winmm.waveInReset(handle)

        for offset in range(NUM_BUFFERS):
            idx = (buf_cursor + offset) % NUM_BUFFERS
            hdr = headers[idx]
            recorded = hdr.dwBytesRecorded
            if recorded > 0:
                session.feed_pcm(buffers[idx].raw[:recorded])
            winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))

        winmm.waveInClose(handle)
        session.finalize(final_state="stopped")

    return 0


def _format_avfoundation_error(stderr_text: str, returncode: int | None) -> str:
    """Format a helpful error message for macOS avfoundation capture failures."""
    lower = stderr_text.lower()
    if "not authorized" in lower or "operation not permitted" in lower or "permission" in lower:
        return (
            "macOS Microphone permission denied. Enable microphone access for your Terminal/IDE in "
            "System Settings -> Privacy & Security -> Microphone."
        )
    cleaned = stderr_text.strip()
    if cleaned:
        return cleaned[-500:]
    return f"ffmpeg avfoundation exited unexpectedly (code={returncode})"


def capture_avfoundation(
    session: SegmentSession,
    capture_ffmpeg: str,
    device: int,
    stop_requested: threading.Event,
    stop_file: str,
    max_seconds: int,
) -> int:
    """Capture audio on macOS via `ffmpeg -f avfoundation` streaming s16le PCM."""
    cmd = [
        capture_ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "avfoundation",
        "-i",
        f":{device}",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        str(CHANNELS),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        session.finalize(final_state="error", error=f"Failed to launch ffmpeg avfoundation: {exc}")
        return 1

    pcm_queue: queue.Queue[bytes | None] = queue.Queue()
    stderr_lines: list[str] = []

    def read_stdout() -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(BUFFER_BYTES)
                if not chunk:
                    break
                pcm_queue.put(chunk)
        finally:
            pcm_queue.put(None)

    def read_stderr() -> None:
        assert proc.stderr is not None
        for raw in iter(proc.stderr.readline, b""):
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                stderr_lines.append(text)

    stdout_thread = threading.Thread(target=read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    session.write_status("recording")
    last_status_write = 0.0
    unexpected_eof = False

    try:
        while not stop_requested.is_set():
            if os.path.exists(stop_file):
                stop_requested.set()
                break
            if max_seconds > 0 and (time.monotonic() - session.start_monotonic) >= max_seconds:
                stop_requested.set()
                break

            try:
                item = pcm_queue.get(timeout=0.05)
                if item is None:
                    unexpected_eof = True
                    break
                session.feed_pcm(item)
                while True:
                    try:
                        extra = pcm_queue.get_nowait()
                    except queue.Empty:
                        break
                    if extra is None:
                        unexpected_eof = True
                        break
                    session.feed_pcm(extra)
                if unexpected_eof:
                    break
            except queue.Empty:
                pass

            now = time.monotonic()
            if now - last_status_write >= 2.0:
                session.write_status("recording")
                last_status_write = now
    finally:
        if proc.poll() is None:
            if sys.platform != "win32":
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)

        stdout_thread.join(timeout=3.0)
        stderr_thread.join(timeout=2.0)

        while True:
            try:
                rem = pcm_queue.get_nowait()
            except queue.Empty:
                break
            if rem:
                session.feed_pcm(rem)

        stderr_text = "\n".join(stderr_lines)
        if unexpected_eof and session.session_bytes == 0 and (proc.returncode not in (0, None) or stderr_text):
            err_msg = _format_avfoundation_error(stderr_text, proc.returncode)
            session.finalize(final_state="error", error=err_msg)
            return 1

        session.finalize(final_state="stopped")

    return 0


def capture_sounddevice(
    session: SegmentSession,
    device: int,
    stop_requested: threading.Event,
    stop_file: str,
    max_seconds: int,
) -> int:
    """Optional fallback capture using python-sounddevice."""
    try:
        import sounddevice as sd
    except ImportError as exc:
        session.finalize(final_state="error", error=f"sounddevice not installed: {exc}")
        return 1

    pcm_queue: queue.Queue[bytes] = queue.Queue()

    def audio_callback(indata, _frames, _time_info, _status) -> None:
        pcm_queue.put(bytes(indata))

    session.write_status("recording")
    last_status_write = 0.0

    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            device=device,
            blocksize=SAMPLE_RATE // 4,
            callback=audio_callback,
        ):
            while not stop_requested.is_set():
                if os.path.exists(stop_file):
                    stop_requested.set()
                    break
                if max_seconds > 0 and (time.monotonic() - session.start_monotonic) >= max_seconds:
                    stop_requested.set()
                    break
                try:
                    chunk = pcm_queue.get(timeout=0.05)
                    session.feed_pcm(chunk)
                    while not pcm_queue.empty():
                        session.feed_pcm(pcm_queue.get_nowait())
                except queue.Empty:
                    pass

                now = time.monotonic()
                if now - last_status_write >= 2.0:
                    session.write_status("recording")
                    last_status_write = now
    except Exception as exc:
        session.finalize(final_state="error", error=f"sounddevice error: {exc}")
        return 1
    finally:
        while not pcm_queue.empty():
            session.feed_pcm(pcm_queue.get_nowait())
        if not session.finalized:
            session.finalize(final_state="stopped")

    return 0


def build_status_summary(out_dir: str, merged_out: str | None = None, title: str | None = None) -> dict:
    """Build a unified status dictionary from status.json, segments.jsonl, and live PID check."""
    status_path = os.path.join(out_dir, "status.json")
    segments_path = os.path.join(out_dir, "segments.jsonl")
    status = read_json_safe(status_path)
    segments = read_segments(segments_path)
    chunks = list_chunk_mp3s(out_dir)

    pid = status.get("pid")
    alive = is_pid_alive(pid)
    resolved_merged = resolve_merged_path(out_dir, merged_out, title, status)
    merged_exists = os.path.isfile(resolved_merged) and os.path.getsize(resolved_merged) > 0

    elapsed_sec = status.get("elapsed_sec")
    if elapsed_sec is None and segments:
        elapsed_sec = max(float(s.get("end_sec", 0.0) or 0.0) for s in segments)
    elapsed_sec = round(float(elapsed_sec or 0.0), 2)

    total_completed = status.get("total_completed_chunks")
    if total_completed is None:
        total_completed = max(len(segments), len(chunks))

    return {
        "state": status.get("state", "unknown" if chunks or segments else "not_started"),
        "platform": status.get("platform", sys.platform),
        "backend": status.get("backend"),
        "pid": pid,
        "is_alive": alive,
        "device": status.get("device"),
        "device_name": status.get("device_name"),
        "started_at": status.get("started_at"),
        "updated_at": status.get("updated_at"),
        "elapsed_sec": elapsed_sec,
        "elapsed_hms": format_hms(elapsed_sec),
        "session_completed_chunks": status.get("session_completed_chunks", 0),
        "total_completed_chunks": total_completed,
        "recent_peak": status.get("recent_peak", 0),
        "recent_rms": status.get("recent_rms", 0.0),
        "merged_out": resolved_merged,
        "merged_exists": merged_exists,
        "segment_count": len(segments),
        "chunk_file_count": len(chunks),
        "last_segment": segments[-1] if segments else None,
        "error": status.get("error"),
    }


def cmd_stop(out_dir: str, merged_out: str | None, title: str | None, timeout: float) -> int:
    """Signal a running recorder to stop, wait for completion, and ensure merged MP3 exists."""
    os.makedirs(out_dir, exist_ok=True)
    stop_file = os.path.join(out_dir, "STOP")
    with open(stop_file, "w", encoding="utf-8") as f:
        f.write(datetime.now().isoformat(timespec="seconds"))

    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        summary = build_status_summary(out_dir, merged_out, title)
        if summary["state"] == "stopped" and not summary["is_alive"]:
            break
        if not summary["is_alive"] and summary["state"] != "stopping":
            break
        time.sleep(0.5)

    summary = build_status_summary(out_dir, merged_out, title)
    chunks = list_chunk_mp3s(out_dir)
    target_merged = summary["merged_out"]
    needs_merge = False
    if chunks:
        if not summary["merged_exists"]:
            needs_merge = True
        else:
            latest_chunk_mtime = max(os.path.getmtime(p) for p in chunks)
            if os.path.getmtime(target_merged) < latest_chunk_mtime:
                needs_merge = True

    if needs_merge:
        ffmpeg_exe = resolve_ffmpeg_exe()
        merge_mp3_chunks(ffmpeg_exe, chunks, target_merged, out_dir)
        status_path = os.path.join(out_dir, "status.json")
        status_data = read_json_safe(status_path)
        if status_data:
            status_data["state"] = "stopped"
            status_data["merged_out"] = target_merged
            status_data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            atomic_write_json(status_path, status_data)
        summary = build_status_summary(out_dir, merged_out, title)

    result = {
        "state": "stopped" if not summary["is_alive"] else summary["state"],
        "is_alive": summary["is_alive"],
        "merged_out": summary["merged_out"],
        "merged_exists": summary["merged_exists"],
        "total_chunks": max(summary["chunk_file_count"], summary["segment_count"]),
        "total_duration_sec": summary["elapsed_sec"],
        "total_duration_hms": summary["elapsed_hms"],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not summary["is_alive"] else 1


def cmd_merge_only(out_dir: str, merged_out: str | None, title: str | None) -> int:
    """Merge existing chunk_*.mp3 files into a single MP3 without recording."""
    chunks = list_chunk_mp3s(out_dir)
    if not chunks:
        print(json.dumps({"ok": False, "error": "No chunk_*.mp3 files found."}, ensure_ascii=False, indent=2))
        return 1
    existing_status = read_json_safe(os.path.join(out_dir, "status.json"))
    target_merged = resolve_merged_path(out_dir, merged_out, title, existing_status)
    ffmpeg_exe = resolve_ffmpeg_exe()
    ok = merge_mp3_chunks(ffmpeg_exe, chunks, target_merged, out_dir)
    payload = {
        "ok": ok,
        "chunk_count": len(chunks),
        "merged_out": target_merged,
        "merged_exists": os.path.isfile(target_merged) and os.path.getsize(target_merged) > 0,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def run_recorder(args: argparse.Namespace) -> int:
    """Run the continuous segmented audio recorder on Windows or macOS."""
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    stop_file = os.path.join(out_dir, "STOP")
    status_path = os.path.join(out_dir, "status.json")
    existing_status = read_json_safe(status_path)
    merged_mp3_path = resolve_merged_path(
        out_dir, args.merged_out, args.title, existing_status if args.auto_resume else None
    )

    if os.path.exists(stop_file):
        os.remove(stop_file)

    start_index = max(1, args.start_index)
    start_offset_sec = max(0.0, args.start_offset_sec)
    pre_existing_chunks = 0
    if args.auto_resume:
        resumed_idx, resumed_offset, pre_existing_chunks = compute_resume_state(out_dir)
        start_index = max(start_index, resumed_idx)
        start_offset_sec = max(start_offset_sec, resumed_offset)

    stop_requested = threading.Event()

    def handle_signal(_signum, _frame):
        stop_requested.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        ffmpeg_exe = resolve_ffmpeg_exe()
    except RuntimeError as exc:
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "platform": sys.platform,
                "error": str(exc),
                "pid": os.getpid(),
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        print(str(exc), file=sys.stderr)
        return 1

    try:
        devices = enumerate_devices()
    except RuntimeError as exc:
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "platform": sys.platform,
                "error": str(exc),
                "pid": os.getpid(),
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        print(str(exc), file=sys.stderr)
        return 1

    matched_dev = next((d for d in devices if d["index"] == args.device), None)
    if not devices or matched_dev is None:
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "platform": sys.platform,
                "error": f"Invalid audio input device index {args.device} (available: {len(devices)}).",
                "pid": os.getpid(),
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        return 1

    device_name = matched_dev["name"]
    backend_name = matched_dev["backend"]

    session = SegmentSession(
        out_dir=out_dir,
        ffmpeg_exe=ffmpeg_exe,
        merged_mp3_path=merged_mp3_path,
        segment_seconds=args.segment_seconds,
        start_index=start_index,
        start_offset_sec=start_offset_sec,
        pre_existing_chunks=pre_existing_chunks,
        device=args.device,
        device_name=device_name,
        backend_name=backend_name,
    )

    if sys.platform == "win32":
        return capture_winmm(session, args.device, stop_requested, stop_file, args.max_seconds)

    if backend_name == "avfoundation":
        capture_ffmpeg = resolve_macos_capture_ffmpeg()
        if not capture_ffmpeg:
            session.finalize(final_state="error", error="avfoundation-capable ffmpeg not found.")
            return 1
        return capture_avfoundation(
            session, capture_ffmpeg, args.device, stop_requested, stop_file, args.max_seconds
        )

    return capture_sounddevice(session, args.device, stop_requested, stop_file, args.max_seconds)


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Continuous segmented audio recorder (Windows & macOS).")
    parser.add_argument("--out-dir", help="Directory for audio chunks & metadata.")
    parser.add_argument("--merged-out", help="Output path for the merged MP3 file.")
    parser.add_argument("--title", help="Course or meeting title used in default merged filename.")
    parser.add_argument("--segment-seconds", type=int, default=180, help="Chunk duration in seconds.")
    parser.add_argument("--device", type=int, default=0, help="Audio input device index.")
    parser.add_argument("--max-seconds", type=int, default=0, help="Optional max duration (0=unlimited).")
    parser.add_argument("--start-index", type=int, default=1, help="Starting chunk index.")
    parser.add_argument("--start-offset-sec", type=float, default=0.0, help="Starting elapsed offset in seconds.")
    parser.add_argument("--auto-resume", action="store_true", help="Resume chunk index and offset from existing segments.")
    parser.add_argument("--list-devices", action="store_true", help="List available audio input devices as JSON.")
    parser.add_argument("--status", action="store_true", help="Show recorder status and segment summary as JSON.")
    parser.add_argument("--stop", action="store_true", help="Signal recorder to stop, wait, and ensure merged MP3.")
    parser.add_argument("--stop-timeout", type=float, default=45.0, help="Max seconds to wait during --stop.")
    parser.add_argument("--merge-only", action="store_true", help="Merge existing chunk_*.mp3 files without recording.")
    args = parser.parse_args()

    if args.list_devices:
        try:
            print(json.dumps(enumerate_devices(), ensure_ascii=False, indent=2))
            return 0
        except RuntimeError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1

    if not args.out_dir:
        parser.error("--out-dir is required unless --list-devices is specified.")

    out_dir = os.path.abspath(args.out_dir)

    if args.status:
        print(json.dumps(build_status_summary(out_dir, args.merged_out, args.title), ensure_ascii=False, indent=2))
        return 0

    if args.stop:
        return cmd_stop(out_dir, args.merged_out, args.title, args.stop_timeout)

    if args.merge_only:
        return cmd_merge_only(out_dir, args.merged_out, args.title)

    return run_recorder(args)


if __name__ == "__main__":
    sys.exit(main())
