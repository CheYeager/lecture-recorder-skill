---
name: lecture-recorder
description: >-
  100% free, local Windows & macOS classroom and meeting audio recorder with
  native AI transcription and structured note generation. Use when the user asks
  to start, check, resume, stop, or summarize a lecture or meeting recording
  (e.g. "我要上课了，开启记录", "开始录音", "开启会议记录", "同步一下进度",
  "恢复录音", "下课了", "停止记录", "结束录音并总结", "lecture recording",
  "meeting minutes").
---

# Lecture & Meeting Recorder (Free Local Cross-Platform Workflow)

Records classroom or meeting audio locally on **Windows** (`winmm.dll` + `imageio-ffmpeg`) and **macOS** (`ffmpeg` `avfoundation`, or `sounddevice` fallback) into 3-minute 16 kHz mono 32 kbps MP3 segments, then uses the agent's native audio understanding (`read_file`) to produce accurate transcripts and structured study notes or meeting minutes—with zero paid STT APIs and minimal CPU/RAM overhead.

> Resolve all relative script and template paths (`scripts/lecture_recorder.py`, `references/note_template.md`) against the directory containing this `SKILL.md`.

## Prerequisites

- **Windows**: Python 3.10+ and `pip install imageio-ffmpeg`.
- **macOS**: Python 3.10+ and Homebrew FFmpeg (`brew install ffmpeg` — zero pip packages required). Grant microphone permission to your Terminal/IDE in **System Settings → Privacy & Security → Microphone**.
- Inspect available audio input devices before starting:
  `python3 "<skill_dir>/scripts/lecture_recorder.py" --list-devices` *(use `python` on Windows)*

## Step 1: Start Recording (开始记录)

1. **Choose the session directory** without delaying capture:
   - If the user provided a target path or has an active workspace folder for the course/project, use `<target_dir>/<类型>_<主题>_<YYYYMMDD>` (e.g. `课程记录_<主题>_20261208` or `会议记录_<主题>_20261208`).
   - Otherwise default to `~/.gemini/antigravity/scratch/<类型>_<主题>_<YYYYMMDD>`.
   - If the user has not yet named the course or topic, start immediately using a timestamped placeholder (e.g. `课程记录_未命名_YYYYMMDD_HHMM`) so zero lecture audio is missed; update metadata later.
2. **Start the background recorder daemon** using `run_command` with `IsDaemon: true` and `WaitMsBeforeAsync: 5000`:
   - Windows:
     ```powershell
     python "<skill_dir>\scripts\lecture_recorder.py" --out-dir "<session_dir>\audio" --title "<主题>" --segment-seconds 180 --device 0
     ```
   - macOS:
     ```bash
     python3 "<skill_dir>/scripts/lecture_recorder.py" --out-dir "<session_dir>/audio" --title "<主题>" --segment-seconds 180 --device 0
     ```
   *(Pass `--merged-out "<custom_path>"` if a specific MP3 filename is needed.)*
3. **Verify startup**: wait 2–3 seconds, then run `--status` on `<session_dir>/audio`:
   Confirm `state == "recording"` and `is_alive == true`. Check `recent_peak` and `recent_rms`: if `recent_peak == 0`, warn the user immediately (microphone muted, macOS mic permission not granted, or wrong `--device` index).
4. **Initialize output files**: create `<session_dir>/逐字稿_原始转写.md` and `<session_dir>/课程记录_<主题>.md` (or `会议纪要_<主题>.md`) using [note_template.md](./references/note_template.md), and report the active recording status and clickable `file:///` links to the user.

## Step 2: Monitor, Auto-Resume & Incremental Transcription (课中监控)

- **Default quiet mode**: leave the daemon running silently in the background to save context and battery until the user asks for a progress sync or says class/meeting has ended.
- **Live sync mode (only if requested)**: use `schedule` (every 6–9 minutes, `IsDaemon: false`) to check `--status` and read newly completed chunks from `<session_dir>/audio/segments.jsonl`. Call `read_file` on each finished `chunk_XXXX.mp3` and append clean transcript paragraphs to `逐字稿_原始转写.md`.
- **Automatic crash / sleep recovery**: whenever checking `--status`, if `is_alive == false` and `state != "stopped"`, immediately relaunch the daemon with `--auto-resume` (same `--out-dir`, `--title`, `--device`) and note the gap window in the final document header if audio was interrupted.

## Step 3: Stop, Merge & Summarize (下课 / 结束并总结)

1. **Gracefully stop & merge**: cancel any active `schedule` task via `manage_task`, then run `--stop` on `--out-dir`:
   Confirm `is_alive == false`, `merged_exists == true`, and note `total_chunks` and `total_duration_hms`.
2. **Complete verbatim transcription**:
   - Read `<session_dir>/audio/segments.jsonl` to get every chunk's index, time range (`start_time`–`end_time`), and `file` path.
   - For all chunks not yet written to `逐字稿_原始转写.md`, read them directly with `read_file` (in small chronological batches of 3–4 chunks at a time so no detail is dropped) and append `## 分段 XX（HH:MM:SS - HH:MM:SS）` entries to `逐字稿_原始转写.md`.
   - Do not fabricate or skip technical terms, formulas, case names, or quantitative numbers; leverage audio context + domain knowledge to spell specialist terms accurately.
3. **Generate structured notes**:
   - Read [note_template.md](./references/note_template.md).
   - Write the complete `<session_dir>/课程记录_<主题>.md` (or `会议纪要_<主题>.md`), including:
     - Metadata table with clickable `file:///` links to both the merged MP3 and raw transcript;
     - Mermaid `flowchart LR` knowledge map;
     - Structured sections with bolded concepts, LaTeX formulas/mechanisms, and real lecture cases;
     - Summary table of concepts/cases/data;
     - Exam review & high-score outline (or meeting Action Items table).
4. **Final report**: share recording stats, clickable `file:///` links to all generated files, and a concise executive summary.

## Troubleshooting

- **Merged MP3 missing after unexpected termination**: run `--merge-only` on `--out-dir` to concatenate all `chunk_*.mp3` files without re-recording.
- **Zero audio signal (`recent_peak == 0`)**:
  - Windows: check microphone privacy permissions or hardware mute switch, or run `--list-devices` to pick another `--device`.
  - macOS: confirm Terminal/IDE has microphone access in **System Settings → Privacy & Security → Microphone**, and verify `--device` with `--list-devices`.
- **macOS `avfoundation` not found**: install Homebrew FFmpeg (`brew install ffmpeg`) — the bundled `imageio-ffmpeg` binary on macOS often omits `avfoundation` device capture.
- **Recording online classes / system audio**:
  - Windows: enable `Stereo Mix` (立体声混音) in Sound settings and pass its `--device` index.
  - macOS: install [BlackHole 2ch](https://existential.audio/blackhole/) (`brew install blackhole-2ch`), configure a Multi-Output Device if needed, and pass BlackHole's `--device` index from `--list-devices`.
