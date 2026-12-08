# Lecture Recorder Skill (`lecture-recorder`)

一个**完全免费、零外部语音 API、超低资源占用**的 Windows 课堂与会议记录 AI Agent Skill（兼容 Antigravity 及标准 `SKILL.md` 智能体框架）。

> **核心思路**：不依赖昂贵的云端转写额度，也不在本地跑动辄几 GB 的 Whisper/Llama 模型；而是用 **WinMM + `imageio-ffmpeg`** 在后台轻量录制成每 3 分钟一段的 32 kbps MP3，再由具备**原生音频多模态能力**的模型（如 Gemini）直接听写与深度整理，实现**专业术语高精度识别 + 深度结构化笔记**。

---

## 为什么这套方案适合上课与会议？

- **完全免费**：无第三方 STT API 费用、无积分限制、不限录音时长。
- **极低耗电与占用**：后台仅运行一个轻量化 Python WinMM 录音进程，非常适合笔记本在**线下教室**连续上一整上午课。
- **断片保护 + 断点续录**：每 3 分钟自动落盘并转码为 MP3；支持 `--auto-resume` 从已有分段编号与时间偏移无缝续录，下课后自动合并成完整录音。
- **原生听觉对专业课更准**：由多模态模型直接“听” 3 分钟切片音频，中英文混讲、专业名词、公式机制、口误自我纠正都能准确还原，避免传统 ASR 错字导致后续总结失真。
- **直接产出复习级笔记**：内置课堂记录与会议纪要双模板，自动生成 **Mermaid 知识脉络图、公式链条、概念数据汇总表、期末复习提纲** 或 **会议待办事项表**。

---

## 目录结构

```text
lecture-recorder-skill/
├── SKILL.md                       # Skill 主指令（支持 Antigravity 等兼容 Agent）
├── README.md                      # 项目说明文档
├── requirements.txt               # Python 依赖（仅 imageio-ffmpeg）
├── LICENSE                        # MIT License
├── .gitignore
├── scripts/
│   └── lecture_recorder.py        # Windows WinMM 分段录音 / 状态监控 / 断点续录 / 合并脚本
└── references/
    └── note_template.md           # 逐字稿、课堂笔记与会议纪要标准化模板
```

---

## 环境要求与安装

### 1. 环境依赖
- **操作系统**：Windows 10 / 11（基于系统自带 `winmm.dll` 与 `kernel32.dll`）
- **Python**：3.10+
- **Python 包**：仅需 `imageio-ffmpeg`（内置精简版 `ffmpeg` 二进制，无需单独配置系统环境变量）：

```bash
pip install -r requirements.txt
```

### 2. 安装到 Antigravity（全局 Skill）
先克隆本仓库，再将核心 Skill 文件复制到你的用户技能目录 `~/.agents/skills/lecture-recorder/`（即 `C:\Users\<你的用户名>\.agents\skills\lecture-recorder\`）：

```powershell
git clone https://github.com/CheYeager/lecture-recorder-skill.git
Set-Location lecture-recorder-skill

$target = "$env:USERPROFILE\.agents\skills\lecture-recorder"
New-Item -ItemType Directory -Force -Path "$target\scripts", "$target\references" | Out-Null
Copy-Item "SKILL.md" "$target\SKILL.md" -Force
Copy-Item "scripts\lecture_recorder.py" "$target\scripts\lecture_recorder.py" -Force
Copy-Item "references\note_template.md" "$target\references\note_template.md" -Force
```

---

## 使用方式

### 对话触发（推荐）
安装后，只需在对话中像平时一样对 AI 说：
- **开始上课 / 开会**：`“我要上《现代生物学》了，开启记录”` 或 `“帮我开启会议记录”`
- **课中查看进度**：`“同步一下现在的录音状态和转写进度”`
- **故障恢复**：`“电脑刚休眠断了，帮我恢复录音”`
- **下课 / 散会总结**：`“下课了，停止记录并生成完整课堂笔记和复习提纲”`

### 独立命令行用法（`lecture_recorder.py`）
脚本也可单独作为轻量化 Windows 分段录音工具使用：

```powershell
# 1. 查看可用音频输入设备
python scripts/lecture_recorder.py --list-devices

# 2. 开始分段录音（每 180 秒切一段 MP3）
python scripts/lecture_recorder.py --out-dir ".\session\audio" --title "课程主题" --segment-seconds 180 --device 0

# 3. 查询实时状态（含 PID 存活检测、峰值音量、已完成段数）
python scripts/lecture_recorder.py --out-dir ".\session\audio" --status

# 4. 中断后无缝续录（自动接续段号与时间轴）
python scripts/lecture_recorder.py --out-dir ".\session\audio" --title "课程主题" --auto-resume

# 5. 优雅停止并自动合并完整 MP3
python scripts/lecture_recorder.py --out-dir ".\session\audio" --stop

# 6. 仅合并已有分段 MP3
python scripts/lecture_recorder.py --out-dir ".\session\audio" --title "课程主题" --merge-only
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

**Lecture Recorder Skill** is a free, zero-API-cost Windows audio recording and note-taking skill for AI agents with native multimodal audio support. It captures microphone input via Windows `winmm.dll`, encodes 3-minute 32 kbps MP3 segments in the background via `imageio-ffmpeg`, supports `--list-devices`, `--status`, `--auto-resume`, `--stop`, and `--merge-only`, and guides the agent to transcribe every chunk directly with `read_file` into polished Markdown lecture notes or meeting minutes.

---

## License

[MIT](./LICENSE)
