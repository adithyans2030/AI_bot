# AI Co-host: Development and Production Requirements

Based on commit `20d1241` plus the uncommitted changes of 1 December 2026 (question quality, Alina screen, Attendee).

**Must** = the app will not work, or must not go live, without it. **Should** = strongly recommended.

Each figure that has not been measured is marked *(estimate)*.

**Contents:** [1. System overview](#1-system-overview) · [2. Development](#2-development-requirements) · [3. Production](#3-production-requirements) · [4. Fixes before go-live](#4-fixes-required-before-go-live) · [5. Go-live checklist](#5-go-live-checklist) · [6. Open questions](#6-open-questions) · [7. Sources](#7-sources)

## 1. System overview

| Part | What it is | Where it runs |
|---|---|---|
| Backend | Python, FastAPI; also serves the built frontend | App server |
| Frontend | React 18 + Vite 5, built to static files | Teacher's browser |
| Embeddings | `all-MiniLM-L6-v2` | Inside the backend; no GPU needed |
| AI model | Any server with an OpenAI-compatible API | Ollama on a laptop; vLLM on a GPU server |
| Meeting bot | Self-hosted Attendee, Recall.ai, or a built-in simulator | Attendee: the university's own server. Recall.ai: its cloud (outside India) |
| Course notes and sign-in | Moodle web services and LTI 1.3 | University Moodle |
| Storage | JSON files in `backend/data/`; no database | App server disk |

There are two ways to run a class:

- **Browser mode:** the teacher opens the app, which listens through the microphone. Slide reading works only in this mode.
- **Meeting bot mode ("Alina"):** Attendee or Recall.ai joins Google Meet. Setup for Attendee is in [ATTENDEE_SETUP.md](ATTENDEE_SETUP.md).

## 2. Development requirements

### 2.1 Developer machine

| Item | Minimum | Recommended |
|---|---|---|
| OS | Windows 10/11, macOS or Linux | Same; WSL2 or Docker if running vLLM on Windows |
| CPU / RAM | 4 cores / 8 GB *(estimate)* | 8 cores / 16 GB *(estimate)* |
| Free disk | 15 GB *(estimate)* | 100 GB if the 27B model is stored locally *(estimate)* |
| GPU | None, if using a remote model | See 2.3 |
| Browser | Chrome or Edge (speech recognition) | Chrome |

Keep the working copy outside OneDrive or any other synced folder. File locks there have already caused save errors.

### 2.2 Software

| Software | Version | Notes |
|---|---|---|
| Python | 3.12 | Tests pass on 3.12.7 |
| Node.js | A current LTS release | Project machine has 24.18.0 |
| Git | Any recent version | |
| Ollama | Current | Only for small local models |
| Docker | Any recent version | Only for vLLM or a local Moodle |

Python packages (pinned in `backend/requirements.txt`):

| Package | Version | Package | Version |
|---|---|---|---|
| fastapi | 0.115.0 | PyJWT[crypto] | 2.15.1 |
| uvicorn[standard] | 0.32.0 | cryptography | 50.0.2 |
| pydantic | 2.9.2 | python-multipart | 0.0.34 |
| python-dotenv | 1.0.1 | pypdf | 7.2.0 |
| sentence-transformers | 3.2.1 | python-pptx | 1.0.2 |
| numpy | 1.26.4 | python-docx | 1.2.0 |
| openai | 1.54.0 | httpx | 0.27.2 |
| Pillow | 12.3.0 | pytest (development only) | 8.3.3 |

Frontend packages: react and react-dom ^18.3.1, react-router-dom ^7.18.4, vite ^5.4.8, @vitejs/plugin-react ^4.3.1.

### 2.3 AI model for development

| Option | Hardware | Use it for |
|---|---|---|
| `gemma2:2b` + `moondream` on Ollama | 4 GB GPU | Features and UI. Not for judging question quality |
| Qwen3.6-27B FP8 on a DGX Spark (128 GB) | Arm64 processor | Question quality. Roughly 10 tokens/s *(estimate)*, so not for speed or load tests |
| Qwen3.6-27B FP8 on a rented 48 GB GPU | Linux | Speed and load tests; matches production |

- The project laptop's GTX 1650 (4 GB) **cannot** run a 27B model. Point `LLM_BASE_URL` at the Spark or a rented GPU instead.
- vLLM runs on Linux only and needs Python 3.11 to 3.14. Run it in its own container or environment, separate from the backend.
- Images must match the processor: `aarch64` on the Spark, `x86_64` on AWS.
- Attendee runs on Intel/AMD only, so **not on the Spark**. Use the `simulated` provider there.

### 2.4 Setup

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
cp .env.example .env             # Windows PowerShell: Copy-Item .env.example .env
python -m pytest                 # expected: 310 passed
uvicorn app.main:app --reload --port 8000

# second terminal
cd frontend
npm ci
npm run dev                      # http://localhost:5173
```

The first run downloads the embedding model, so it needs internet access.

### 2.5 Development settings

| Setting | Value |
|---|---|
| `AUTH_REQUIRED` | `false` |
| `MEETING_BOT_PROVIDER` | `simulated` |
| `LLM_BASE_URL` | `http://localhost:11434/v1`, or the remote vLLM address |
| `LLM_MODEL`, `CONTROLLER_MODEL`, `LLM_VISION_MODEL` | Set all three. `.env.example` sets each one separately |

Use made-up notes and transcripts in development, never real student data.

## 3. Production requirements

### 3.1 Servers

| Item | Pilot: one server | Larger scale: separate servers |
|---|---|---|
| Example | AWS g6e.2xlarge, Mumbai | GPU server, plus a separate app server |
| GPU | 1 × L40S (48 GB class; AWS exposes about 45 GiB) | 1 per 15 to 30 simultaneous classes *(estimate)*, plus a standby |
| CPU / RAM | 8 vCPU / 64 GiB | App server: 4 vCPU / 16 GB *(estimate)* |
| Disk | 200 GB SSD, encrypted *(estimate)* | GPU: 200 GB; app: 50 GB *(estimate)* |
| OS | Linux (Ubuntu LTS) | Same |

- g6e.xlarge has only 4 vCPU and 32 GiB. Do not use it to run the model and the backend together.
- A university server can replace the GPU server if it has 48 GB or more of GPU memory, or the app server if it has no GPU.
- **Must:** run the backend as **one process** (`--workers 1`) on one server. Live classes and sign-in state are kept in memory, so a second worker would not see them.

- **Must (Attendee):** a separate Intel/AMD server or cluster for the bots, plus Postgres and Redis. Attendee asks for 4 vCPU and 4 GiB per simultaneous class by default, each in its own container. See [ATTENDEE_SETUP.md](ATTENDEE_SETUP.md).

### 3.2 AI model server

- **Must:** vLLM serving Qwen3.6-27B at FP8. FP8 needs a single 40 GB-class GPU.
- **Must:** turn thinking off. Every model call is limited to 120 to 220 output tokens, which thinking would use up:
  `--default-chat-template-kwargs '{"enable_thinking": false}'`
- **Must:** be unreachable from the internet, and be started with an API key that matches `LLM_API_KEY`.
- **Should:** pin the exact vLLM image version and model revision.

### 3.3 Network

| Direction | Connection | Needed for |
|---|---|---|
| In | HTTPS 443 from teachers' browsers | The app |
| In | HTTPS 443 from Moodle | `/lti/jwks` |
| In | HTTPS 443 from Attendee or Recall.ai | `/bot/webhook` |
| Out | HTTPS to Moodle | Course notes, sign-in keys |
| Out | HTTPS to Attendee, or to `<region>.recall.ai` | Sending the bot to a meeting |
| Out (Attendee server) | Google Meet | The bot's Chrome joins the class |
| Internal only | Backend to vLLM (port 8000 by default) | AI model |
| Blocked | All other inbound traffic; SSH only through VPN or AWS SSM | |

Also required: a public domain name, a valid TLS certificate, and a reverse proxy (Nginx or Caddy) in front of the backend. vLLM and the backend both default to port 8000, so change one if they share a server. The proxy must not log the webhook's `token` value.

### 3.4 Accounts and access

| What | Who provides it |
|---|---|
| Moodle LTI 1.3 registration (the values to enter are at `/lti/setup`) | Moodle administrator |
| Moodle web-services token with `core_course_get_contents` and file download, limited to pilot courses | Moodle administrator |
| Attendee: API key and webhook secret | University IT |
| Recall.ai only: account, API key, region, and the status webhook in its dashboard | Project owner |
| Google Meet admission: teachers admit the bot, or a signed-in bot account is set up (paid Google Workspace). No setup guarantees automatic admission | Workspace administrator and teachers |
| AWS account with a G-instance quota in Mumbai (8 vCPUs for one g6e.2xlarge) | University IT |

### 3.5 Production settings

| Setting | Value |
|---|---|
| `AUTH_REQUIRED` | `true`. The default is `false`, which leaves the app open to anyone |
| `TOOL_BASE_URL` | Public https address, no trailing slash |
| `LLM_BASE_URL`, `LLM_API_KEY` | Private vLLM address and its key |
| `LLM_MODEL`, `CONTROLLER_MODEL`, `LLM_VISION_MODEL` | All set to the model name vLLM serves |
| `LTI_PLATFORM_ISSUER`, `LTI_CLIENT_ID`, `LTI_DEPLOYMENT_IDS` | From Moodle |
| `MOODLE_URL`, `MOODLE_WS_TOKEN` | From Moodle |
| `MEETING_BOT_PROVIDER` | `attendee` (or `recall`) |
| `ATTENDEE_BASE_URL`, `ATTENDEE_API_KEY`, `ATTENDEE_WEBHOOK_SECRET` | From your Attendee server |
| `RECALL_API_KEY`, `RECALL_REGION` | Recall.ai only; the region must match the key |
| `APP_SECRET`, `BOT_WEBHOOK_TOKEN` | Long random values from a secrets manager |
| `ALINA_NAME` | Must contain "AI"; the app refuses to start a meeting otherwise |
| `MIN_GROUNDING_SCORE` | Recalibrate on real lectures (default 0.30) |

### 3.6 Security and privacy

- **Must:** legal and IT approval **before** any real class, including the pilot. With Recall.ai, class audio goes to the US, EU or Japan. With Attendee, the bot runs on your server and uses Google Meet's own captions.
- **Must:** tell teachers and students before the class that an AI listens, and where the audio or captions are processed.
- **Must (Attendee):** apply the privacy settings in [ATTENDEE_SETUP.md](ATTENDEE_SETUP.md), and alert when `bot_data` is `not_found` or stays `pending`.
- **Must (Recall.ai):** agree and configure how long it keeps recordings. The app does not set this, and the default intro message ("I don't ... keep what students say") is not accurate for it. Its pricing page lists 7 days of free storage.
- **Must:** set a retention period for `backend/data/`. Teacher transcripts are stored there, and nothing deletes them today.
- **Must:** keep secrets out of Git, use encrypted disks, and restrict access to `backend/data/`.
- **Should:** review browser mode separately. Chrome's speech recognition may send audio to Google, and the microphone can pick up other voices.

Already enforced by the code: the bot's name must contain "AI"; in meeting bot mode the app does not save student speech; no attendance is recorded; only teachers can sign in when `AUTH_REQUIRED=true`.

### 3.7 Reliability and operations

| Area | Requirement |
|---|---|
| Process control | Must: backend and vLLM restart automatically (systemd or Docker) |
| Start-up | Must: GPU server started and model check passed before the first class |
| Deployments | Must: never during a class. A restart loses the live session |
| Backups | Must: daily encrypted backup of `backend/data/`, including `lti/`, with a tested restore |
| Monitoring | Must: alerts for backend, model, GPU memory, disk space and webhook failures. `/health` does not check the model |
| Cost control | Should: budget alert, and scheduled stop outside class hours |
| Response time | Should: 95% of controller decisions within 3 s and questions within 5 s *(proposed targets)* |

## 4. Fixes required before go-live

| # | Problem | Evidence | Required change |
|---|---|---|---|
| 1 | **No questions when the model is down.** The error is now handled and shown, but the model still writes every question | Tested with the model unreachable: 0 questions asked | Prepare backup questions or a second model server |
| 2 | **A hung model can hold up a turn for 90 s** | `LLM_TIMEOUT_SECONDS` defaults to 90, with no retries | Set it to about 10 s in production |
| 3 | **Recall.ai only: it may reject the webhook address** | Recall.ai's docs require `/` before `?token=`; the app sends `/bot/webhook?token=`, and answers 405 if the slash is added | Accept and send `/bot/webhook/?token=`; confirm with a real call |
| 4 | **Recall.ai only: webhook requests are not signature-checked** (Attendee's are) | Only a token in the URL is checked; Recall.ai recommends signatures | Verify Recall.ai's signature |
| 5 | **Webhook work blocks the server** | The async handler saves the whole session file for every teacher transcript line | Move the work to a background queue |
| 6 | **A restart ends live meetings** | With Attendee, the bot now leaves and its data is deleted. With Recall.ai, the bot stays in the call | Deploy outside class hours; Recall.ai: make the bot leave at startup |
| 7 | **Attendee is untested in a real Google Meet** | Tested against its source code and a simulated server only | Complete the checklist in ATTENDEE_SETUP.md |
| 8 | **Stored transcripts are never deleted** | No deletion code | Add a retention job |
| 9 | **Deployment is not packaged** | No Dockerfile, CI or complete Python lock file | Add all three |

## 5. Go-live checklist

- [ ] Legal and IT approval recorded; students and teachers informed
- [ ] Fixes 1 to 9 complete, and all automated tests pass
- [ ] Real Moodle sign-in and note sync tested
- [ ] Real Google Meet class tested through the chosen bot service, including admission, leaving and data deletion
- [ ] Question quality reviewed by teachers on real lecture material
- [ ] Load test at 1.5 times the expected peak, for at least 60 minutes
- [ ] Failure test: model stopped, backend restarted and Moodle offline during a test class
- [ ] Backup restored successfully on a clean server
- [ ] Security review complete, with `AUTH_REQUIRED=true` confirmed
- [ ] Support contact and a way to switch the bot off agreed

## 6. Open questions

| Question | Who can answer | Why it matters |
|---|---|---|
| How many classes run at the same time at peak? | Academic office | Number of GPUs |
| How many class-hours per month? | Academic office | Meeting-bot cost |
| What GPU, memory, RAM and OS does the university server have? | University IT | Whether AWS is needed |
| Can that server accept public HTTPS? | University IT | Moodle and Recall.ai must reach it |
| How long may transcripts and recordings be kept? | Legal | Retention settings |
| Are classes only in English? | Academic office | Recall.ai is fixed to English; Attendee uses `ATTENDEE_CAPTION_LANGUAGE` |

## 7. Sources

Project facts come from the code, the test run and a test with the model unreachable. External facts:

- [vLLM recipe for Qwen3.6-27B](https://recipes.vllm.ai/Qwen/Qwen3.6-27B): FP8 memory and turning thinking off
- [vLLM GPU installation](https://docs.vllm.ai/en/latest/getting_started/installation/gpu.html): Linux and Python versions (developer preview docs)
- [AWS g6e.xlarge](https://sparecores.com/server/aws/g6e.xlarge) and [g6e.2xlarge](https://sparecores.com/server/aws/g6e.2xlarge): third-party listings; confirm with AWS
- [Recall.ai real-time webhooks](https://docs.recall.ai/docs/real-time-webhook-endpoints): address format and verification
- [Attendee source](https://github.com/attendee-labs/attendee), commit `82203d3`: behaviour, settings and licence
- [Recall.ai pricing](https://www.recall.ai/pricing): storage period
- [Recall.ai Google Meet: skip the waiting room](https://docs.recall.ai/docs/google-meet-skip-the-waiting-room): admission; read as a search summary only
- [NVIDIA forum on Qwen3.6-27B speed](https://forums.developer.nvidia.com/t/whats-the-best-speed-we-can-get-with-qwen-3-6-27b-without-quantizing/367561): DGX Spark speed; read as a search summary only
