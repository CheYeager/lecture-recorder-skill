# Lecture Recorder Skill (`lecture-recorder`) — v2.0 Cross-Platform (Windows & macOS)

一个**完全免费、零外部语音 API、超低资源占用**的 **Windows + macOS** 课堂与会议记录 AI Agent Skill（兼容 Antigravity 及标准 `SKILL.md` 智能体框架）。

> **核心思路**：不依赖昂贵的云端转写额度，也不在本地跑动辄几 GB 的 Whisper/Llama 模型；而是用 **WinMM（Windows）** 或 **AVFoundation（macOS）** 在后台轻量录制成每 3 分钟一段的 32 kbps MP3，再由具备**原生音频多模态能力**的模型（如 Gemini）直接听写与深度整理，实现**专业术语高精度识别 + 深度结构化笔记**。

---

## 为什么这套方案适合上课与会议？

- **完全免费**：无第三方 STT API 费用、无积分限制、不限录音时长。
- **跨平台开箱即用**：同一套脚本与指令同时支持 **Windows 10/11** 与 **macOS (Apple Silicon / Intel)**。
- **极低耗电与占用**：后台仅运行轻量化分段录音进程，非常适合笔记本在**线下教室**连续上一整上午课。
- **断片保护 + 断点续录**：每 3 分钟自动落盘并转码为 MP3；支持 `--auto-resume` 从已有分段编号与时间偏移无缝续录，下课后自动合并成完整录音。
- **原生听觉对专业课更准**：由多模态模型直接“听” 3 分钟切片音频，中英文混讲、专业名词、公式机制、口误自我纠正都能准确还原。
- **直接产出复习级笔记**：内置课堂记录与会议纪要双模板，自动生成 **Mermaid 知识脉络图、公式链条、概念数据汇总表、期末复习提纲** 或 **会议待办事项表**。

---

## 平台支持矩阵

| 平台 | 音频采集后端 | FFmpeg / 转码依赖 | 备注 |
| :--- | :--- | :--- | :--- |
| **Windows 10 / 11** | 系统原生 `winmm.dll` | `pip install imageio-ffmpeg` | 免配置系统 FFmpeg；内录可选 `立体声混音` |
| **macOS** | `ffmpeg -f avfoundation`（支持 `sounddevice` 备选） | `brew install ffmpeg`（**无需 pip 安装任何包**） | 首次需在系统设置授予终端/IDE 麦克风权限；内录可配合 `BlackHole 2ch` |

---

## 目录结构

```text
lecture-recorder-skill/
├── SKILL.md                       # Skill 主指令（兼容 Windows & macOS）
├── README.md                      # 项目说明文档
├── requirements.txt               # Python 依赖（Windows 必需 imageio-ffmpeg；macOS 可选）
├── LICENSE                        # MIT License
├── .gitignore
├── scripts/
│   └── lecture_recorder.py        # 跨平台分段录音 / 状态监控 / 断点续录 / 合并脚本
├── references/
│   └── note_template.md           # 逐字稿、课堂笔记与会议纪要标准化模板
└── tests/
    └── test_lecture_recorder.py   # 跨平台单元测试与 AVFoundation 模拟流集成测试
```

---

## 安装与环境准备

### 方案 A：Windows（PowerShell）

1. 确保已安装 Python 3.10+，安装依赖：
   ```powershell
   pip install -r requirements.txt
   ```
2. 克隆仓库并将 Skill 复制到全局技能目录 `~/.agents/skills/lecture-recorder/`：
   ```powershell
   git clone https://github.com/CheYeager/lecture-recorder-skill.git
   Set-Location lecture-recorder-skill

   $target = "$env:USERPROFILE\.agents\skills\lecture-recorder"
   New-Item -ItemType Directory -Force -Path "$target\scripts", "$target\references" | Out-Null
   Copy-Item "SKILL.md" "$target\SKILL.md" -Force
   Copy-Item "scripts\lecture_recorder.py" "$target\scripts\lecture_recorder.py" -Force
   Copy-Item "references\note_template.md" "$target\references\note_template.md" -Force
   ```

### 方案 B：macOS（zsh / bash）

1. 通过 Homebrew 安装完整版 `ffmpeg`（内置 `avfoundation` 采集支持，**无需额外 `pip install`**）：
   ```bash
   brew install ffmpeg
   ```
   > 说明：`imageio-ffmpeg` 的 macOS 预编译包通常不含 `avfoundation` 输入设备支持，因此 macOS 推荐使用 `brew install ffmpeg`；脚本会自动优先查找 `/opt/homebrew/bin/ffmpeg` 与 `/usr/local/bin/ffmpeg`。
2. 克隆仓库并安装到全局技能目录 `~/.agents/skills/lecture-recorder/`：
   ```bash
   git clone https://github.com/CheYeager/lecture-recorder-skill.git
   cd lecture-recorder-skill

   TARGET="$HOME/.agents/skills/lecture-recorder"
   mkdir -p "$TARGET/scripts" "$TARGET/references"
   cp SKILL.md "$TARGET/SKILL.md"
   cp scripts/lecture_recorder.py "$TARGET/scripts/lecture_recorder.py"
   cp references/note_template.md "$TARGET/references/note_template.md"
   ```
3. **授权麦克风权限**：首次录音时，前往 **系统设置 → 隐私与安全性 → 麦克风**，允许你使用的终端或 IDE（如 Terminal、iTerm2、VS Code、Antigravity）访问麦克风。
4. **（可选）macOS 录制线上网课系统声音**：安装虚拟声卡 [BlackHole 2ch](https://existential.audio/blackhole/)（`brew install blackhole-2ch`），运行 `--list-devices` 查看其序号并传入 `--device <index>` 即可。

---

## 使用方式

### 对话触发（推荐）
安装后，只需在对话中像平时一样对 AI 说：
- **开始上课 / 开会**：`“我要上《现代生物学》了，开启记录”` 或 `“帮我开启会议记录”`
- **课中查看进度**：`“同步一下现在的录音状态和转写进度”`
- **故障恢复**：`“电脑刚休眠断了，帮我恢复录音”`
- **下课 / 散会总结**：`“下课了，停止记录并生成完整课堂笔记和复习提纲”`

### 独立命令行用法（`lecture_recorder.py`）
脚本也可单独作为跨平台轻量化分段录音工具使用（macOS 请使用 `python3`）：

```bash
# 1. 查看可用音频输入设备（自动识别 WinMM / AVFoundation）
python scripts/lecture_recorder.py --list-devices

# 2. 开始分段录音（每 180 秒切一段 MP3）
python scripts/lecture_recorder.py --out-dir "./session/audio" --title "课程主题" --segment-seconds 180 --device 0

# 3. 查询实时状态（含跨平台 PID 存活检测、峰值音量、已完成段数）
python scripts/lecture_recorder.py --out-dir "./session/audio" --status

# 4. 中断后无缝续录（自动接续段号与时间轴）
python scripts/lecture_recorder.py --out-dir "./session/audio" --title "课程主题" --auto-resume

# 5. 优雅停止并自动合并完整 MP3
python scripts/lecture_recorder.py --out-dir "./session/audio" --stop

# 6. 仅合并已有分段 MP3
python scripts/lecture_recorder.py --out-dir "./session/audio" --title "课程主题" --merge-only
```

---

## 每次课程 / 会议生成的文件

```text
<会话目录>/
├── audio/
│   ├── chunk_0001.mp3             # 每 3 分钟一个 32kbps MP3 切片（约 700 KB/段）
│   ├── chunk_0002.mp3
│   ├── segments.jsonl             # 每段起止时间与音量元数据
│   └── status.json                # 实时状态与进程信息
├── 完整录音_<主题>_<YYYYMMDD>.mp3   # 自动合并后的完整录音
├── 逐字稿_原始转写.md              # 按时间分段的高精度逐字稿
└── 课程记录_<主题>.md              # 含 Mermaid 脉络图、案例数据表与复习提纲的深度笔记
```

---

## English Summary

**Lecture Recorder Skill (v2.0)** is a free, zero-API-cost **Windows & macOS** audio recording and note-taking skill for AI agents with native multimodal audio support:

- **Windows**: captures 16 kHz mono PCM via native `winmm.dll` and encodes 3-minute 32 kbps MP3 segments with `imageio-ffmpeg`.
- **macOS**: captures via Homebrew `ffmpeg -f avfoundation` (zero pip dependencies required, with optional `sounddevice` fallback) and POSIX PID tracking.
- Supports `--list-devices`, `--status`, `--auto-resume`, `--stop`, and `--merge-only`, and guides the agent to transcribe every chunk directly with `read_file` into structured Markdown lecture notes or meeting minutes.

---

## License

[MIT](./LICENSE)
