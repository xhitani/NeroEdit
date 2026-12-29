# 🎬 NeroEdit

**AI-powered video clipping studio for turning long videos into short-form vertical content.**

NeroEdit is a self-hosted video processing platform that automatically finds interesting moments in podcasts, football matches, livestreams, and gameplay, then turns them into **9:16 vertical clips**.

---

## ✨ Features

### 🎙️ Podcast Clips

Turn long podcasts and interviews into short-form content.

- AI-assisted clip selection
- Whisper transcription
- Automatic speaker/framing analysis
- Dynamic vertical reframing
- 9:16 output
- Configurable clip count and duration
- Editorial guidance for controlling clip selection
- Captions and audio processing

### ⚽ Football Goals

Automatically find and create football goal clips.

- Scoreboard-based goal detection
- Commentary and audio signals
- Player and ball detection
- Automatic camera/reframing
- Build-up before the goal
- Celebration after the goal
- Multiple detection presets
- Automatic vertical 9:16 rendering
- AI-assisted goal clip timing

Example:

```text
Match
  ↓
Scoreboard analysis
  ↓
Goal detected
  ↓
Build-up + goal + celebration
  ↓
Camera / ball tracking
  ↓
9:16 vertical clip
```

### 📡 Stream Clips

Create highlights from livestreams and long streams.

- Automatic moment detection
- Audio and motion analysis
- AI clip selection
- 9:16 vertical rendering
- Recent-job management

### 🎮 Game Clips

Create short highlights from gameplay recordings and streams.

- AI-assisted highlight detection
- Motion and audio analysis
- Automatic clip extraction
- Vertical rendering
- Trim and export tools

---

# 🖥️ Interface

NeroEdit provides a unified web interface with:

- Dark / light mode
- Recent jobs
- Projects
- Job history
- User accounts
- Per-user API keys
- Job status and pipeline monitoring
- Video previews
- Clip management

---

## 📸 Screenshots

### Football Goals

The football pipeline shows goal detection progress and generated clips directly in the interface.

<img width="1867" height="920" alt="Capture d&#39;écran 2026-12-29 203131" src="https://github.com/user-attachments/assets/a5d277c4-0952-40cc-9e81-7d294741a7bf" />


### Podcast Clips

Podcast and interview clipping provides configurable clip selection, Whisper transcription, AI selection, and framing controls.

<img width="1863" height="912" alt="Capture d&#39;écran 2026-12-29 203232" src="https://github.com/user-attachments/assets/a52f3773-8749-4b87-8da0-6da61c052b57" />


### Stream Clips

Create vertical highlights from livestreams.

<img width="1862" height="921" alt="Capture d&#39;écran 2026-12-29 203313" src="https://github.com/user-attachments/assets/22daea9d-948a-4009-971b-608d935f7d86" />


### Game Clips

Automatically generate short gameplay highlights.

<img width="1863" height="921" alt="Capture d&#39;écran 2026-12-29 203330" src="https://github.com/user-attachments/assets/190b2875-cea7-4ca3-900c-154f024a4580" />


### Recent Jobs

NeroEdit keeps generated jobs organized with previews, status, dates, and clip counts.

<img width="1862" height="925" alt="Capture d&#39;écran 2026-12-29 203425" src="https://github.com/user-attachments/assets/9173dd42-03c1-4e52-93bc-0b8f5a0822e9" />


### Job Management

Jobs can be opened, renamed, pinned, added to projects, removed from recents, or deleted.

<img width="1861" height="836" alt="Capture d&#39;écran 2026-12-29 203943" src="https://github.com/user-attachments/assets/1f9891de-996b-4ee5-b77d-94d5c8c3c8cb" />


### Docker Deployment

NeroEdit can run as a Docker container for an isolated and reproducible processing environment.
<img width="1521" height="100" alt="Capture d&#39;écran 2026-12-29 203604" src="https://github.com/user-attachments/assets/bffe761e-5d6d-43a3-a76f-3e4a5a73e784" />

---

# 🏗️ Architecture

```text
                         ┌─────────────────────┐
                         │      NeroEdit       │
                         │      Web UI         │
                         └──────────┬──────────┘
                                    │
             ┌──────────────────────┼──────────────────────┐
             │                      │                      │
             ▼                      ▼                      ▼
      ┌─────────────┐       ┌─────────────┐       ┌─────────────┐
      │   Podcast   │       │  Football   │       │    Game /   │
      │   Pipeline  │       │   Pipeline  │       │    Stream   │
      └──────┬──────┘       └──────┬──────┘       └──────┬──────┘
             │                     │                       │
             ▼                     ▼                       ▼
       Whisper / AI          Scoreboard / AI        Audio / Motion
       Speaker analysis      Player / Ball           Analysis
             │               Detection                    │
             └───────────────────┬────────────────────────┘
                                 ▼
                         ┌───────────────┐
                         │ Clip Selection│
                         └───────┬───────┘
                                 ▼
                         ┌───────────────┐
                         │ 9:16 Reframe  │
                         └───────┬───────┘
                                 ▼
                         ┌───────────────┐
                         │    FFmpeg     │
                         │    Rendering  │
                         └───────┬───────┘
                                 ▼
                         ┌───────────────┐
                         │ Vertical MP4  │
                         └───────────────┘
```

---

# 📁 Project Structure

```text
NeroEdit/
│
├── accounts.py
├── api_keys.py
├── auth.py
├── camera_runner.py
├── football.py
├── goal_fix.py
├── goal_timing.py
├── home_ui.py
├── podcast_app_directed.py
├── recents_ui.py
├── scoreboard.py
├── user_keys.py
│
├── Dockerfile
├── .gitignore
├── LICENSE
└── README.md
```

### Main Components

| File | Purpose |
|---|---|
| `football.py` | Football goal detection and processing |
| `scoreboard.py` | Scoreboard detection and score-change analysis |
| `goal_timing.py` | Goal clip timing and selection |
| `camera_runner.py` | Vertical camera and reframing pipeline |
| `goal_fix.py` | Football detection and pitch filtering |
| `podcast_app_directed.py` | Podcast/interview clipping pipeline |
| `auth.py` | Authentication and sessions |
| `accounts.py` | User and job ownership |
| `api_keys.py` | API-key management interface |
| `user_keys.py` | Per-user API-key storage |
| `home_ui.py` | Main interface |
| `recents_ui.py` | Recent jobs and project management |

---

# 🐳 Docker

Build the image:

```bash
docker build -t neroedit .
```

Run NeroEdit:

```bash
docker run -d \
  --name neroedit-server \
  -p 5000:5000 \
  -p 2222:2222 \
  -v neroedit-data:/data \
  neroedit
```

Open:

```text
http://localhost:5000
```

---

# 🔑 API Keys

NeroEdit supports Groq-compatible AI processing.

**Never hard-code API keys into the source code.**

Use the application's API-key interface or environment/secret configuration.

Sensitive files should remain outside Git:

```text
.env
.groq_key
users.json
.session_key
```

These are excluded through `.gitignore`.

---

# 🎞️ Output Format

NeroEdit is designed around vertical short-form video:

```text
Aspect Ratio: 9:16
Format: MP4
```

The generated clips can be used for platforms such as:

- TikTok
- Instagram Reels
- YouTube Shorts

---

# 🧠 AI Processing

Depending on the pipeline, NeroEdit can combine:

- Large language models
- Whisper transcription
- Computer vision
- Object detection
- Scoreboard analysis
- Audio analysis
- Motion analysis
- FFmpeg video processing

AI is used where it adds value, while deterministic video-processing components handle rendering and other pipeline operations.

---

# 🔐 Security

NeroEdit includes account and job isolation features.

Security considerations include:

- Password hashing
- User sessions
- Per-user API keys
- Job ownership
- Secret files excluded from Git
- Runtime data stored separately from source code

Before deploying publicly, always verify that API keys, credentials, personal information, and generated media are not present in the Git history.

---

# 🚀 Getting Started

Clone the repository:

```bash
git clone https://github.com/xhitani/NeroEdit.git
cd NeroEdit
```

Build the Docker image:

```bash
docker build -t neroedit .
```

Start the container:

```bash
docker run -d \
  --name neroedit-server \
  -p 5000:5000 \
  -p 2222:2222 \
  -v neroedit-data:/data \
  neroedit
```

Then open:

```text
http://localhost:5000
```

---

# 🛠️ Development

NeroEdit is designed to run in a containerized environment.

The application uses FFmpeg and computer-vision / AI components for video analysis and rendering.

For development, keep generated videos, downloaded source media, model weights, API keys, and user data outside the Git repository.

---

# 📜 License

NeroEdit is released under the **MIT License**.

See [`LICENSE`](LICENSE) for the complete license.

---

# ⚠️ Disclaimer

NeroEdit is provided for development and research purposes.

Users are responsible for ensuring that the videos they process, download, edit, and redistribute comply with applicable copyright laws, privacy requirements, and platform policies.

---

## 🎬 NeroEdit

**Long videos → AI analysis → Smart clips → 9:16 vertical content**
