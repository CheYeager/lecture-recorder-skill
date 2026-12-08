"""Continuous segmented audio recorder using Windows WinMM and ffmpeg."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import math
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import wave

import imageio_ffmpeg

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


def configure_stdio() -> None:
    """Ensure UTF-8 stdout/stderr on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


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


def is_pid_alive(pid: int | None) -> bool:
    """Return True if a Windows process with the given PID is still active."""
    if not pid or pid <= 0:
        return False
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


def enumerate_devices() -> list[dict]:
    """List all available WinMM waveIn devices."""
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
        devices.append({"index": idx, "name": name, "channels": channels})
    return devices


def sanitize_filename(name: str) -> str:
    """Strip Windows-illegal filename characters and collapse whitespace."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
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
    """Atomically write JSON status to disk with Windows file-lock retries."""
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
    res = subprocess.run(cmd, capture_output=True, text=True)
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
        res = subprocess.run(cmd_reencode, capture_output=True, text=True)

    try:
        os.remove(list_path)
    except OSError:
        pass
    return res.returncode == 0 and os.path.isfile(merged_path) and os.path.getsize(merged_path) > 0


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
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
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
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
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
    """Run the continuous WinMM segmented audio recorder."""
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    stop_file = os.path.join(out_dir, "STOP")
    status_path = os.path.join(out_dir, "status.json")
    segments_path = os.path.join(out_dir, "segments.jsonl")

    existing_status = read_json_safe(status_path)
    merged_mp3_path = resolve_merged_path(out_dir, args.merged_out, args.title, existing_status if args.auto_resume else None)

    if os.path.exists(stop_file):
        os.remove(stop_file)

    start_index = max(1, args.start_index)
    start_offset_sec = max(0.0, args.start_offset_sec)
    pre_existing_chunks = 0
    if args.auto_resume:
        resumed_idx, resumed_offset, pre_existing_chunks = compute_resume_state(out_dir)
        start_index = max(start_index, resumed_idx)
        start_offset_sec = max(start_offset_sec, resumed_offset)

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    winmm = setup_winmm()

    num_devs = winmm.waveInGetNumDevs()
    if num_devs == 0 or args.device >= num_devs:
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "error": f"Invalid audio input device index {args.device} (available: {num_devs}).",
                "pid": os.getpid(),
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        return 1

    caps = WAVEINCAPSW()
    device_name = f"Device {args.device}"
    if winmm.waveInGetDevCapsW(args.device, ctypes.byref(caps), ctypes.sizeof(caps)) == MMSYSERR_NOERROR:
        device_name = caps.szPname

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
    res = winmm.waveInOpen(ctypes.byref(handle), args.device, ctypes.byref(fmt), 0, 0, 0)
    if res != MMSYSERR_NOERROR:
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "error": f"waveInOpen failed with code {res}",
                "pid": os.getpid(),
                "device_name": device_name,
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        return 1

    stop_requested = threading.Event()

    def handle_signal(_signum, _frame):
        stop_requested.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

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
            atomic_write_json(
                status_path,
                {
                    "state": "error",
                    "error": f"Buffer setup failed (prep={r_prep}, add={r_add})",
                    "pid": os.getpid(),
                    "merged_out": merged_mp3_path,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                },
            )
            return 1

    transcode_queue: queue.Queue[dict | None] = queue.Queue()
    completed_mp3s: list[str] = []
    completed_lock = threading.Lock()
    transcode_errors: list[str] = []

    def transcode_worker() -> None:
        while True:
            item = transcode_queue.get()
            if item is None:
                transcode_queue.task_done()
                break
            wav_path = item["wav_path"]
            mp3_path = item["mp3_path"]
            cmd = [
                ffmpeg_exe,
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
            proc = subprocess.run(cmd, capture_output=True, text=True)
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
                with open(segments_path, "a", encoding="utf-8") as sf:
                    sf.write(json.dumps(record, ensure_ascii=False) + "\n")
                with completed_lock:
                    completed_mp3s.append(mp3_path)
            else:
                transcode_errors.append(proc.stderr.strip() or f"ffmpeg exit {proc.returncode}")
            transcode_queue.task_done()

    worker_thread = threading.Thread(target=transcode_worker, daemon=True)
    worker_thread.start()

    segment_target_bytes = max(1, args.segment_seconds) * BYTES_PER_SECOND
    chunk_index = start_index
    chunk_bytes = 0
    chunk_peak = 0
    chunk_rms_sum = 0.0
    chunk_rms_count = 0
    total_bytes = int(start_offset_sec * BYTES_PER_SECOND)
    recent_peak = 0
    recent_rms = 0.0

    def make_wav_path(idx: int) -> str:
        return os.path.join(out_dir, f"chunk_{idx:04d}.wav")

    def make_mp3_path(idx: int) -> str:
        return os.path.join(out_dir, f"chunk_{idx:04d}.mp3")

    current_wav_path = make_wav_path(chunk_index)
    current_wav = open_wav_writer(current_wav_path)
    chunk_start_sec = start_offset_sec

    started_dt = datetime.now()
    start_monotonic = time.monotonic()
    last_status_write = 0.0

    def enqueue_current_chunk() -> None:
        nonlocal chunk_index, chunk_bytes, chunk_peak, chunk_rms_sum, chunk_rms_count, chunk_start_sec
        nonlocal current_wav_path, current_wav
        current_wav.close()
        duration_sec = chunk_bytes / BYTES_PER_SECOND
        if chunk_bytes > 0:
            avg_rms = round(chunk_rms_sum / chunk_rms_count, 2) if chunk_rms_count else 0.0
            transcode_queue.put(
                {
                    "index": chunk_index,
                    "wav_path": current_wav_path,
                    "mp3_path": make_mp3_path(chunk_index),
                    "start_sec": chunk_start_sec,
                    "end_sec": chunk_start_sec + duration_sec,
                    "duration_sec": duration_sec,
                    "peak": chunk_peak,
                    "rms": avg_rms,
                }
            )
        else:
            try:
                os.remove(current_wav_path)
            except OSError:
                pass
        chunk_index += 1
        chunk_start_sec += duration_sec
        chunk_bytes = 0
        chunk_peak = 0
        chunk_rms_sum = 0.0
        chunk_rms_count = 0
        current_wav_path = make_wav_path(chunk_index)
        current_wav = open_wav_writer(current_wav_path)

    def write_status(state: str) -> None:
        with completed_lock:
            done_count = len(completed_mp3s)
        payload = {
            "state": state,
            "pid": os.getpid(),
            "device": args.device,
            "device_name": device_name,
            "started_at": started_dt.isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_sec": round(total_bytes / BYTES_PER_SECOND, 2),
            "wall_elapsed_sec": round(time.monotonic() - start_monotonic, 2),
            "current_chunk": chunk_index,
            "session_completed_chunks": done_count,
            "total_completed_chunks": pre_existing_chunks + done_count,
            "recent_peak": recent_peak,
            "recent_rms": recent_rms,
            "segment_seconds": args.segment_seconds,
            "merged_out": merged_mp3_path,
            "transcode_errors": transcode_errors[-5:],
        }
        atomic_write_json(status_path, payload)

    r_start = winmm.waveInStart(handle)
    if r_start != MMSYSERR_NOERROR:
        current_wav.close()
        winmm.waveInClose(handle)
        atomic_write_json(
            status_path,
            {
                "state": "error",
                "error": f"waveInStart failed with code {r_start}",
                "pid": os.getpid(),
                "merged_out": merged_mp3_path,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
        )
        return 1

    write_status("recording")
    buf_cursor = 0

    try:
        while not stop_requested.is_set():
            if os.path.exists(stop_file):
                stop_requested.set()
                break
            if args.max_seconds > 0 and (time.monotonic() - start_monotonic) >= args.max_seconds:
                stop_requested.set()
                break

            processed_any = False
            for _ in range(NUM_BUFFERS):
                hdr = headers[buf_cursor]
                if hdr.dwFlags & WHDR_DONE:
                    recorded = hdr.dwBytesRecorded
                    if recorded > 0:
                        pcm_data = buffers[buf_cursor].raw[:recorded]
                        current_wav.writeframesraw(pcm_data)
                        peak, rms = compute_pcm_levels(pcm_data)
                        recent_peak = peak
                        recent_rms = rms
                        if peak > chunk_peak:
                            chunk_peak = peak
                        chunk_rms_sum += rms
                        chunk_rms_count += 1
                        chunk_bytes += recorded
                        total_bytes += recorded

                    winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    hdr.dwFlags = 0
                    hdr.dwBytesRecorded = 0
                    winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveInAddBuffer(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))

                    if chunk_bytes >= segment_target_bytes:
                        enqueue_current_chunk()

                    buf_cursor = (buf_cursor + 1) % NUM_BUFFERS
                    processed_any = True
                else:
                    break

            now = time.monotonic()
            if now - last_status_write >= 2.0:
                write_status("recording")
                last_status_write = now

            if not processed_any:
                time.sleep(0.05)
    finally:
        write_status("stopping")
        winmm.waveInStop(handle)
        winmm.waveInReset(handle)

        for offset in range(NUM_BUFFERS):
            idx = (buf_cursor + offset) % NUM_BUFFERS
            hdr = headers[idx]
            recorded = hdr.dwBytesRecorded
            if recorded > 0:
                pcm_data = buffers[idx].raw[:recorded]
                current_wav.writeframesraw(pcm_data)
                peak, rms = compute_pcm_levels(pcm_data)
                recent_peak = peak
                recent_rms = rms
                if peak > chunk_peak:
                    chunk_peak = peak
                chunk_rms_sum += rms
                chunk_rms_count += 1
                chunk_bytes += recorded
                total_bytes += recorded
            winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))

        winmm.waveInClose(handle)

        current_wav.close()
        final_duration = chunk_bytes / BYTES_PER_SECOND
        if chunk_bytes > 0:
            avg_rms = round(chunk_rms_sum / chunk_rms_count, 2) if chunk_rms_count else 0.0
            transcode_queue.put(
                {
                    "index": chunk_index,
                    "wav_path": current_wav_path,
                    "mp3_path": make_mp3_path(chunk_index),
                    "start_sec": chunk_start_sec,
                    "end_sec": chunk_start_sec + final_duration,
                    "duration_sec": final_duration,
                    "peak": chunk_peak,
                    "rms": avg_rms,
                }
            )
        else:
            try:
                os.remove(current_wav_path)
            except OSError:
                pass

        transcode_queue.put(None)
        worker_thread.join(timeout=60)

        all_mp3s = list_chunk_mp3s(out_dir)
        if all_mp3s:
            merge_mp3_chunks(ffmpeg_exe, all_mp3s, merged_mp3_path, out_dir)

        write_status("stopped")

    return 0


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Continuous segmented WinMM recorder.")
    parser.add_argument("--out-dir", help="Directory for audio chunks & metadata.")
    parser.add_argument("--merged-out", help="Output path for the merged MP3 file.")
    parser.add_argument("--title", help="Course or meeting title used in default merged filename.")
    parser.add_argument("--segment-seconds", type=int, default=180, help="Chunk duration in seconds.")
    parser.add_argument("--device", type=int, default=0, help="WinMM waveIn device index.")
    parser.add_argument("--max-seconds", type=int, default=0, help="Optional max duration (0=unlimited).")
    parser.add_argument("--start-index", type=int, default=1, help="Starting chunk index.")
    parser.add_argument("--start-offset-sec", type=float, default=0.0, help="Starting elapsed offset in seconds.")
    parser.add_argument("--auto-resume", action="store_true", help="Resume chunk index and offset from existing segments.")
    parser.add_argument("--list-devices", action="store_true", help="List available WinMM input devices as JSON.")
    parser.add_argument("--status", action="store_true", help="Show recorder status and segment summary as JSON.")
    parser.add_argument("--stop", action="store_true", help="Signal recorder to stop, wait, and ensure merged MP3.")
    parser.add_argument("--stop-timeout", type=float, default=45.0, help="Max seconds to wait during --stop.")
    parser.add_argument("--merge-only", action="store_true", help="Merge existing chunk_*.mp3 files without recording.")
    args = parser.parse_args()

    if args.list_devices:
        print(json.dumps(enumerate_devices(), ensure_ascii=False, indent=2))
        return 0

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
