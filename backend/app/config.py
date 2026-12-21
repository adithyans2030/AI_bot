"""Single source of truth for API keys, model names, and tunable thresholds.

Nothing outside this module should read os.environ directly or hardcode a
model name / threshold value.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")

# --- Local LLM, via Ollama's OpenAI-compatible endpoint ---
# Runs fully on this machine: no API key, no credits, no account, no rate
# limits from a provider. Any other OpenAI-compatible local server (LM
# Studio, etc.) works too — just change LLM_BASE_URL.
# Ollama doesn't check the key at all; the OpenAI client just requires the
# field to be a non-empty string.
LLM_API_KEY = os.environ.get("LLM_API_KEY", "ollama")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1")
# Defaults to a small model on purpose: on a 4GB-VRAM GPU, a model that
# doesn't fit in VRAM spills into CPU/GPU split inference and gets ~15x
# slower (163s vs 11s, measured). Pick a bigger model here only if your
# hardware can actually hold it in VRAM.
LLM_MODEL = os.environ.get("LLM_MODEL", "gemma2:2b")

# --- Slide vision (optional, only used when the teacher shares a slide) ---
# A separate, smaller model than LLM_MODEL — vision models are heavier
# per-parameter, and this call happens far more often (every ~10s of
# sharing vs. once per question), so it needs to be small enough to stay
# fast on the same GPU. moondream (~1.7GB) fits comfortably in 4GB VRAM;
# a 7B+ vision model like llava would spill into slow CPU/GPU split
# inference the same way llama3.1 did for text generation (see LLM_MODEL
# above) — verified that failure mode already, don't repeat it here.
LLM_VISION_MODEL = os.environ.get("LLM_VISION_MODEL", "moondream")

# How often the frontend samples a frame while a slide is being shared.
SLIDE_CAPTURE_INTERVAL_SECONDS = int(os.environ.get("SLIDE_CAPTURE_INTERVAL_SECONDS", "10"))
# A slide read older than this is considered stale (sharing likely
# stopped, or the frontend stopped sending frames) and topic matching
# falls back to transcript-only, exactly as if slide capture was never
# turned on.
SLIDE_STALENESS_SECONDS = int(os.environ.get("SLIDE_STALENESS_SECONDS", "30"))
# Skip the (comparatively expensive) vision call when the new frame's
# downscaled thumbnail is nearly identical to the last processed one —
# i.e. the slide hasn't visibly changed. 0.0 = identical thumbnails,
# larger = more different. This is a mean-pixel-difference on a 16x16
# grayscale thumbnail, normalized to [0, 1]; empirically, an actual slide
# change lands well above 0.05, minor re-encode/cursor noise stays well
# below it.
SLIDE_FRAME_DIFF_THRESHOLD = float(os.environ.get("SLIDE_FRAME_DIFF_THRESHOLD", "0.05"))

# --- Embeddings ---
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "all-MiniLM-L6-v2")

# --- Unit material chunking ---
CHUNK_MIN_WORDS = int(os.environ.get("CHUNK_MIN_WORDS", "150"))
CHUNK_MAX_WORDS = int(os.environ.get("CHUNK_MAX_WORDS", "300"))

# --- Retrieval ---
RETRIEVAL_TOP_K = int(os.environ.get("RETRIEVAL_TOP_K", "3"))
MATCH_WINDOW_SECONDS = int(os.environ.get("MATCH_WINDOW_SECONDS", "90"))
# Coverage tracking: soft score penalty applied to a chunk already used for
# a fired question this session, so repeated pacing triggers on similar
# content don't just re-surface the same chunk (see SessionRuntime.asked_chunk_ids
# and retrieval.top_k_chunks in session_manager.py / retrieval.py).
COVERAGE_REPEAT_PENALTY = float(os.environ.get("COVERAGE_REPEAT_PENALTY", "0.15"))
# Above this fraction of unit chunks already covered, /wrap-up treats the
# session as sufficiently covered and returns a status line instead of
# generating more questions (session_manager.wrap_up).
COVERAGE_WRAP_UP_THRESHOLD = float(os.environ.get("COVERAGE_WRAP_UP_THRESHOLD", "0.8"))

# --- Pacing gate ---
PACING_SILENCE_SECONDS = int(os.environ.get("PACING_SILENCE_SECONDS", "12"))
PACING_MAX_INTERVAL_SECONDS = int(os.environ.get("PACING_MAX_INTERVAL_SECONDS", "240"))

# Human priority: when anyone in the class (not the teacher) is heard in the
# shared Meet tab's audio, hold off on firing a question for this many
# seconds — the agent only fills genuine silence, it never talks over a
# real student. Also discards a question that finished generating after a
# student started speaking. Participant activity is held in memory only and
# never logged or reported (no participation data, same guardrail as
# attendance).
PARTICIPANT_HOLD_SECONDS = int(os.environ.get("PARTICIPANT_HOLD_SECONDS", "15"))


# --- AI controller (agentic mode) ---
# "agent": an LLM decides each moment what to do (stay silent, ask a
#          question, ask the class, run wrap-up) and code checks every
#          choice against the hard limits below before anything happens.
# "rules": the original fixed pacing gate (silence / interval) decides.
CONTROLLER_MODE = os.environ.get("CONTROLLER_MODE", "agent").strip().lower()
# Model that makes the decisions. Defaults to the question model; a small,
# fast model is fine here because it only returns a one-line JSON choice.
CONTROLLER_MODEL = os.environ.get("CONTROLLER_MODEL", LLM_MODEL)
# The AI is only consulted after at least this much quiet...
CONTROLLER_MIN_SILENCE_SECONDS = int(os.environ.get("CONTROLLER_MIN_SILENCE_SECONDS", "6"))
# ...and at most this often (it is not called on every 5 s poll).
CONTROLLER_RECONSULT_SECONDS = int(os.environ.get("CONTROLLER_RECONSULT_SECONDS", "20"))
# When the teacher invites questions ("any questions?"), Alina answers the
# invitation once they have stopped for this long, without consulting the
# AI first: the class is waiting, so every second counts.
INVITED_MIN_SILENCE_SECONDS = int(os.environ.get("INVITED_MIN_SILENCE_SECONDS", "2"))
# After this long without a question, Alina asks at the next point the
# teacher finishes, without waiting for a pause or an invitation.
QUESTION_DUE_SECONDS = int(os.environ.get("QUESTION_DUE_SECONDS", "180"))
# Hard limits the AI can never override.
MAX_QUESTIONS_PER_HOUR = int(os.environ.get("MAX_QUESTIONS_PER_HOUR", "6"))
MIN_SECONDS_BETWEEN_QUESTIONS = int(os.environ.get("MIN_SECONDS_BETWEEN_QUESTIONS", "90"))

# --- Follow-ups (doubts.py): did the teacher's answer clear up Alina's
# question? If only partly, she may ask ONE follow-up. Agent mode only.
FOLLOW_UPS_ENABLED = os.environ.get("FOLLOW_UPS", "on").strip().lower() not in ("off", "false", "0", "no")
# The answer is checked (one model call) once the teacher has said at least
# this many words after the question...
ANSWER_MIN_WORDS = int(os.environ.get("ANSWER_MIN_WORDS", "15"))
# ...and then paused this long, or after this long anyway. If they have said
# almost nothing by then, the question counts as not yet addressed (no call).
ANSWER_PAUSE_SECONDS = int(os.environ.get("ANSWER_PAUSE_SECONDS", "4"))
ANSWER_MAX_WAIT_SECONDS = int(os.environ.get("ANSWER_MAX_WAIT_SECONDS", "150"))
# Model calls per question at most: a failed check is retried once (after
# ANSWER_RETRY_SECONDS), and "not yet addressed" is re-checked once after the
# teacher has said ANSWER_RECHECK_WORDS more. Then the doubt is let go.
ANSWER_CHECK_ATTEMPTS = int(os.environ.get("ANSWER_CHECK_ATTEMPTS", "2"))
ANSWER_RETRY_SECONDS = int(os.environ.get("ANSWER_RETRY_SECONDS", "15"))
ANSWER_RECHECK_WORDS = int(os.environ.get("ANSWER_RECHECK_WORDS", "60"))
# Follow-ups have their own timing instead of MIN_SECONDS_BETWEEN_QUESTIONS:
# no sooner than this after the question...
FOLLOW_UP_MIN_SECONDS = int(os.environ.get("FOLLOW_UP_MIN_SECONDS", "20"))
# ...no later than this after the answer was checked...
FOLLOW_UP_WINDOW_SECONDS = int(os.environ.get("FOLLOW_UP_WINDOW_SECONDS", "120"))
# ...and not once the teacher has said this many more words since the check
# (the drafted follow-up may be out of date). Follow-ups still count in
# MAX_QUESTIONS_PER_HOUR.
FOLLOW_UP_STALE_WORDS = int(os.environ.get("FOLLOW_UP_STALE_WORDS", "60"))

# --- What Alina understands (student_model.py). Agent mode only. ---
# The unit's key concepts, each not covered / confused / understood. Listed
# by one model call per unit (cached until the notes change), then updated
# by code from the teacher's words and the answer checks above.
CONCEPTS_ENABLED = os.environ.get("CONCEPTS", "on").strip().lower() not in ("off", "false", "0", "no")
CONCEPT_MAX = int(os.environ.get("CONCEPT_MAX", "12"))
# How much of the notes the listing call reads (words, shared by the parts).
CONCEPT_NOTES_MAX_WORDS = int(os.environ.get("CONCEPT_NOTES_MAX_WORDS", "6000"))
# A sentence the teacher says counts towards the concept it is closest to,
# if at least this similar (cosine, local embeddings)...
CONCEPT_MATCH_SIMILARITY = float(os.environ.get("CONCEPT_MATCH_SIMILARITY", "0.45"))
# ...and a concept taught for this many words is understood.
CONCEPT_TAUGHT_WORDS = int(os.environ.get("CONCEPT_TAUGHT_WORDS", "40"))
# A question of Alina's is about a concept if at least this similar to it.
CONCEPT_QUESTION_SIMILARITY = float(os.environ.get("CONCEPT_QUESTION_SIMILARITY", "0.45"))
# How often the teacher's words are read for concepts (seconds), and how
# long a caption must have settled before it is read.
CONCEPT_UPDATE_SECONDS = int(os.environ.get("CONCEPT_UPDATE_SECONDS", "10"))
CONCEPT_SETTLE_SECONDS = int(os.environ.get("CONCEPT_SETTLE_SECONDS", "5"))
# An open doubt (still confused after the answer) is asked about again at
# most once: no sooner than this after it arose, and only when the teacher
# is back on the topic (at least this similar: a 90 s stretch of teaching scored
# 0.69-0.70 against its own concept and up to 0.49 against the next) or
# invites questions.
OPEN_DOUBT_MIN_SECONDS = int(os.environ.get("OPEN_DOUBT_MIN_SECONDS", "180"))
OPEN_DOUBT_RELEVANCE = float(os.environ.get("OPEN_DOUBT_RELEVANCE", "0.55"))
# --- Memory across classes (course_memory.py). With the concept list only. ---
# At the end of a class Alina saves a short summary of her own state, per
# course and notes: which concepts she understood and her open doubts. The
# next class on those notes starts from it. Nothing about students, and no
# model calls. MEMORY=off turns it off.
MEMORY_ENABLED = os.environ.get("MEMORY", "on").strip().lower() not in ("off", "false", "0", "no")
# At most this many open doubts are kept...
MEMORY_MAX_DOUBTS = int(os.environ.get("MEMORY_MAX_DOUBTS", "5"))
# ...each carried to at most this many later classes, then let go.
MEMORY_DOUBT_CLASSES = int(os.environ.get("MEMORY_DOUBT_CLASSES", "2"))
# A remembered concept is matched to this class's by name, or, if the notes
# changed and the concepts were listed again, if its name and summary are at
# least this similar (own concept 0.53-0.94, any other at most 0.69).
MEMORY_MATCH_SIMILARITY = float(os.environ.get("MEMORY_MATCH_SIMILARITY", "0.75"))
# Notes (units) remembered per course; the oldest is dropped first.
MEMORY_MAX_UNITS = int(os.environ.get("MEMORY_MAX_UNITS", "5"))
# --- Common-mistake checks (misconception questions). Off by default. ---
# Now and then Alina says what she thinks she understood, with a common
# student mistake in it, always as a question ("Professor, I think ..., is
# that right?"), so the teacher can correct it for the whole class. The
# teacher switches it on per course in Alina's panel; this is the default for
# courses that haven't chosen, and for the Live class page.
MISCONCEPTION_QUESTIONS = os.environ.get("MISCONCEPTION_QUESTIONS", "off").strip().lower() in ("on", "true", "1", "yes")
# At most one in every this many of her questions to the teacher...
MISCONCEPTION_EVERY = int(os.environ.get("MISCONCEPTION_EVERY", "3"))
# ...and at most this many per class.
MISCONCEPTION_MAX_PER_CLASS = int(os.environ.get("MISCONCEPTION_MAX_PER_CLASS", "2"))
# Before the first question, the wait is this instead (from the start of the
# session). Must be well under MATCH_WINDOW_SECONDS, or what the teacher
# opened with is forgotten before a question about it is allowed.
FIRST_QUESTION_AFTER_SECONDS = int(os.environ.get("FIRST_QUESTION_AFTER_SECONDS", "30"))
# A generated question must be at least this similar (cosine, local
# embedding model) to the course chunks it was based on, or it is dropped
# as off-topic. Calibrate on real lectures before relying on the number.
MIN_GROUNDING_SCORE = float(os.environ.get("MIN_GROUNDING_SCORE", "0.30"))
# --- Question quality ---
# Several candidate questions are written per moment and the best one that
# passes every check in question_quality.py is asked (or none is).
QUESTION_MIN_WORDS = int(os.environ.get("QUESTION_MIN_WORDS", "6"))
QUESTION_MAX_WORDS = int(os.environ.get("QUESTION_MAX_WORDS", "32"))
# Cosine similarity to an earlier question at or above this = a repeat.
QUESTION_REPEAT_SIMILARITY = float(os.environ.get("QUESTION_REPEAT_SIMILARITY", "0.80"))
# Cosine similarity to one sentence the teacher just said at or above this =
# the teacher's own words turned into a question.
QUESTION_ECHO_SIMILARITY = float(os.environ.get("QUESTION_ECHO_SIMILARITY", "0.92"))
# A fact from the notes counts as already said when it is at least this
# similar to a sentence the teacher just said; no question is asked about it.
QUESTION_COVERED_SIMILARITY = float(os.environ.get("QUESTION_COVERED_SIMILARITY", "0.80"))
# What questions are about.
# "on": what the teacher has just taught in the meeting. The course notes
#       matching it are given to the model as background, to understand
#       the lesson, never as something to ask about.
# "off": a fact from the notes the teacher hasn't said yet (the old way).
# End-of-class wrap-up questions always come from the notes.
LIVE_QUESTIONS = os.environ.get("LIVE_QUESTIONS", "on").strip().lower() != "off"
# How much of the matching notes goes in as background (words).
LIVE_BACKGROUND_WORDS = int(os.environ.get("LIVE_BACKGROUND_WORDS", "150"))
# A question closer to the notes than to what was taught (by more than
# this) is about something not taught yet, and is dropped. Measured on a TCP
# lesson: taught -0.22 to -0.06, not yet taught +0.08 to +0.15.
LIVE_NOTES_MARGIN = float(os.environ.get("LIVE_NOTES_MARGIN", "0.0"))
# ...and so is one using this many words that the notes have but the teacher
# hasn't said in the meeting ("slow start" in a lesson so far only about
# the handshake). One such word is allowed: notes share everyday words too.
LIVE_NOTES_ONLY_TERMS = int(os.environ.get("LIVE_NOTES_ONLY_TERMS", "2"))
# A lesson-based question needs at least this many words of recent teacher
# speech to be about...
LIVE_MIN_WORDS = int(os.environ.get("LIVE_MIN_WORDS", "25"))
# ...and must be at least this similar (cosine, local embeddings) to what
# the teacher said in the last MATCH_WINDOW_SECONDS, or it is off-topic.
# On a TCP lecture, questions about it scored 0.44-0.64, off-topic ones ~0.
LIVE_MIN_RELEVANCE = float(os.environ.get("LIVE_MIN_RELEVANCE", "0.35"))
# How much is sent to the model. Short and focused beats long: small models
# lose the thread, and reading the prompt is most of the waiting time.
QUESTION_TRANSCRIPT_WORDS = int(os.environ.get("QUESTION_TRANSCRIPT_WORDS", "200"))
# A model call that takes longer than this is given up on, so a stuck model
# can't freeze the class. Generous by default: a laptop model that has just
# been loaded can need about a minute.
LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "90"))

# Planned class length, used to judge "near the end" for wrap-up. Can be
# set per session when it starts.
CLASS_LENGTH_MINUTES = int(os.environ.get("CLASS_LENGTH_MINUTES", "60"))
# Wrap-up is allowed only in the last this-many minutes of the class.
WRAP_UP_WINDOW_MINUTES = int(os.environ.get("WRAP_UP_WINDOW_MINUTES", "10"))


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


# --- Storage ---
DATA_DIR = BACKEND_DIR / "data"
UNITS_DIR = DATA_DIR / "units"
SESSIONS_DIR = DATA_DIR / "sessions"
LTI_DIR = DATA_DIR / "lti"
COURSES_DIR = DATA_DIR / "courses"
MEETINGS_DIR = DATA_DIR / "meetings"
# Each unit's concept list (student_model.py), cached until its notes change.
CONCEPTS_DIR = DATA_DIR / "concepts"
# Alina's own state at the end of each class, per course (course_memory.py).
MEMORY_DIR = DATA_DIR / "memory"

# --- Authentication (Moodle LTI 1.3) ---
# Off by default so local development and the test suite work without a
# Moodle. Turn on for any real deployment: every /units and /sessions route
# then requires a token issued by a successful Moodle LTI launch, and only
# teachers (Instructor / Administrator roles) get one.
AUTH_REQUIRED = _env_bool("AUTH_REQUIRED", False)
# Public base URL of this tool, exactly as Moodle reaches it (used to build
# the LTI redirect_uri). No trailing slash.
TOOL_BASE_URL = os.environ.get("TOOL_BASE_URL", "http://localhost:8000").rstrip("/")
# The Moodle site's wwwroot, e.g. https://onlinecourses.example.edu — this
# is the LTI "Platform ID" (issuer) Moodle shows after registering the tool.
LTI_PLATFORM_ISSUER = os.environ.get("LTI_PLATFORM_ISSUER", "").rstrip("/")
LTI_CLIENT_ID = os.environ.get("LTI_CLIENT_ID", "")
# Comma-separated: one tool registration can have several deployments.
LTI_DEPLOYMENT_IDS = [d.strip() for d in os.environ.get("LTI_DEPLOYMENT_IDS", "").split(",") if d.strip()]
# Moodle's standard LTI 1.3 endpoints, derived from the issuer unless overridden.
LTI_AUTH_LOGIN_URL = os.environ.get("LTI_AUTH_LOGIN_URL", f"{LTI_PLATFORM_ISSUER}/mod/lti/auth.php")
LTI_PLATFORM_KEYSET_URL = os.environ.get("LTI_PLATFORM_KEYSET_URL", f"{LTI_PLATFORM_ISSUER}/mod/lti/certs.php")
# The tool's own RSA key (served at /lti/jwks). Generated on first use if
# the file doesn't exist. Keep it out of git — it lives under data/lti/.
LTI_TOOL_PRIVATE_KEY_PATH = Path(os.environ.get("LTI_TOOL_PRIVATE_KEY_PATH", str(LTI_DIR / "tool_private_key.pem")))
# Secret for signing the app's own session tokens after a launch. If unset,
# one is generated and persisted under data/lti/ on first use.
APP_SECRET = os.environ.get("APP_SECRET", "")
# How long a teacher stays signed in after launching from Moodle.
APP_TOKEN_TTL_SECONDS = int(os.environ.get("APP_TOKEN_TTL_SECONDS", str(8 * 3600)))

# --- Moodle course notes (RAG source) ---
# Course files are pulled straight from Moodle through its web services
# (core_course_get_contents + file download). Needs a web-services token
# for a service user who can see the courses. Site administration >
# Server > Web services > Manage tokens.
MOODLE_URL = os.environ.get("MOODLE_URL", LTI_PLATFORM_ISSUER).rstrip("/")
MOODLE_WS_TOKEN = os.environ.get("MOODLE_WS_TOKEN", "")
# Files bigger than this are skipped (and listed as skipped).
MOODLE_MAX_FILE_MB = int(os.environ.get("MOODLE_MAX_FILE_MB", "25"))

# --- Alina, the meeting agent ---
# Display name in the meeting. Must contain "AI": Alina is always a
# clearly labelled AI participant, never passed off as a real student.
ALINA_NAME = os.environ.get("ALINA_NAME", "Alina (AI student)")
# Posted in the meeting chat as soon as Alina joins.
ALINA_INTRO_MESSAGE = os.environ.get(
    "ALINA_INTRO_MESSAGE",
    "Hi everyone, I'm Alina, an AI assistant (not a real student). I'll ask the odd question "
    "about today's topic. I don't record attendance or keep what students say.",
)
ALINA_INTRO_IS_CUSTOM = bool(os.environ.get("ALINA_INTRO_MESSAGE", "").strip())
# Used with Attendee unless ALINA_INTRO_MESSAGE is set: our own server holds
# the captions during class, so the text above would not be accurate.
ALINA_INTRO_MESSAGE_ATTENDEE = (
    "Hi everyone, I'm Alina, an AI assistant (not a real student). I'll ask the odd question "
    "about today's topic. I follow the class through captions and don't report attendance. "
    "The meeting bot's copy of captions and chat is deleted after class."
)
# Which meeting-bot service puts Alina into the call:
#   "simulated": no real meeting; for development and tests (feed speech
#                through POST /lms/meetings/{id}/simulate).
#   "recall":    Recall.ai joins the real Google Meet (needs RECALL_API_KEY).
#   "attendee":  a self-hosted Attendee server joins it (needs ATTENDEE_*).
#   "browser":   Chrome on this computer joins it, signed in to Alina's own
#                Google account (browser_bot.py; needs Playwright).
MEETING_BOT_PROVIDER = os.environ.get("MEETING_BOT_PROVIDER", "simulated").strip().lower()
# --- The "browser" provider ---
# Chrome profile signed in to Alina's Google account. Outside the project
# (and outside OneDrive) on purpose: it holds the account's sign-in cookies.
# Sign in once with:  python -m app.browser_bot login
BROWSER_BOT_PROFILE_DIR = Path(
    os.environ.get("BROWSER_BOT_PROFILE_DIR")
    or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AICohost" / "alina-chrome"
)
# Which browser: "chrome" (installed Google Chrome) or "msedge".
BROWSER_BOT_CHANNEL = os.environ.get("BROWSER_BOT_CHANNEL", "chrome").strip()
# Give up if nobody admits Alina within this long.
BROWSER_BOT_ADMIT_TIMEOUT_SECONDS = float(os.environ.get("BROWSER_BOT_ADMIT_TIMEOUT_SECONDS", "600"))
# Alina says her questions out loud (Windows' built-in text-to-speech, on
# this computer), as well as posting them in the chat.
BROWSER_BOT_SPEAK = _env_bool("BROWSER_BOT_SPEAK", True)
BROWSER_BOT_VOICE = os.environ.get("BROWSER_BOT_VOICE", "Microsoft Zira Desktop").strip()
# Development only: lets a developer inspect Alina's Chrome on this port
# (localhost). Leave empty normally.
BROWSER_BOT_DEBUG_PORT = os.environ.get("BROWSER_BOT_DEBUG_PORT", "").strip()
RECALL_API_KEY = os.environ.get("RECALL_API_KEY", "")
# Recall region your API key belongs to: us-west-2, us-east-1, eu-central-1, ap-northeast-1.
RECALL_REGION = os.environ.get("RECALL_REGION", "us-west-2")
# Attendee (self-hosted). The base URL has no default on purpose: class data
# must never go to someone else's server by accident.
ATTENDEE_BASE_URL = os.environ.get("ATTENDEE_BASE_URL", "").strip().rstrip("/")
ATTENDEE_API_KEY = os.environ.get("ATTENDEE_API_KEY", "").strip()
# From Attendee's Settings > Webhooks page. Events without a valid signature
# are refused.
ATTENDEE_WEBHOOK_SECRET = os.environ.get("ATTENDEE_WEBHOOK_SECRET", "").strip()
ATTENDEE_CAPTION_LANGUAGE = os.environ.get("ATTENDEE_CAPTION_LANGUAGE", "en-IN").strip()
# Join with Alina's own Google account (needed if Meet only admits signed-in
# users). Meet then shows the account's name: it must equal ALINA_NAME.
ATTENDEE_USE_LOGIN = _env_bool("ATTENDEE_USE_LOGIN", False)
ATTENDEE_LOGIN_GROUP = os.environ.get("ATTENDEE_LOGIN_GROUP", "").strip()
# Someone who started speaking is taken to have stopped after this long
# without any sign of them, in case the "stopped" event got lost.
SPEAKING_MAX_SECONDS = float(os.environ.get("SPEAKING_MAX_SECONDS", "120"))
# How long to wait to see a sent question appear in the Meet chat.
CHAT_CONFIRM_SECONDS = float(os.environ.get("CHAT_CONFIRM_SECONDS", "20"))
# Shared secret in the webhook URL Recall calls (?token=...). Generated
# under data/lti/ if left empty.
BOT_WEBHOOK_TOKEN = os.environ.get("BOT_WEBHOOK_TOKEN", "")
# Where the meeting bot sends its events, if not TOOL_BASE_URL. For a local
# Attendee in Docker this is http://host.docker.internal:8000, because
# "localhost" inside its containers is the container itself.
BOT_WEBHOOK_BASE_URL = os.environ.get("BOT_WEBHOOK_BASE_URL", "").strip().rstrip("/") or TOOL_BASE_URL
# Only meeting links on these hosts are accepted.
ALLOWED_MEETING_HOSTS = [
    h.strip().lower() for h in os.environ.get("ALLOWED_MEETING_HOSTS", "meet.google.com").split(",") if h.strip()
]
# How often Alina's agent loop runs during a meeting (seconds).
# Cheap when nothing happens (code checks only), so it runs often: a
# question is never more than this late.
AGENT_TICK_SECONDS = float(os.environ.get("AGENT_TICK_SECONDS", "2"))
# Background loop on by default; tests turn it off and step it by hand.
AGENT_RUNNER_ENABLED = _env_bool("AGENT_RUNNER_ENABLED", True)

# --- Identity guardrail ---
# Always use this label for the AI in UI copy, prompts, and logs. Never
# "Student", never a human name.
AI_LABEL = "AI Co-host (assistant, not a student)"

# --- Alina's autopilot (autopilot.py): joins classes with nobody clicking Start ---
AUTOPILOT_ENABLED = _env_bool("AUTOPILOT_ENABLED", False)
# Alina's Google Calendar, as its "Secret address in iCal format" (Calendar
# settings > the calendar > Integrate calendar). A secret: keep it in .env.
ALINA_CALENDAR_ICS_URL = os.environ.get("ALINA_CALENDAR_ICS_URL", "").strip()
# Course for calendar events that name none (no "[course 2]" tag or keyword).
AUTOPILOT_DEFAULT_COURSE = os.environ.get("AUTOPILOT_DEFAULT_COURSE", "").strip()
# Time zone of course timetables, e.g. Asia/Kolkata (default: this computer's).
AUTOPILOT_TIMEZONE = os.environ.get("AUTOPILOT_TIMEZONE", "").strip()
AUTOPILOT_POLL_SECONDS = float(os.environ.get("AUTOPILOT_POLL_SECONDS", "30"))
AUTOPILOT_CALENDAR_REFRESH_SECONDS = float(os.environ.get("AUTOPILOT_CALENDAR_REFRESH_SECONDS", "120"))
# She asks to join this long before a class starts.
AUTOPILOT_JOIN_EARLY_SECONDS = float(os.environ.get("AUTOPILOT_JOIN_EARLY_SECONDS", "60"))
# If she couldn't get in, she tries again this much later, this many times.
AUTOPILOT_RETRY_SECONDS = float(os.environ.get("AUTOPILOT_RETRY_SECONDS", "120"))
AUTOPILOT_MAX_ATTEMPTS = int(os.environ.get("AUTOPILOT_MAX_ATTEMPTS", "3"))
# She leaves this long after the class's scheduled end, if still there.
AUTOPILOT_LEAVE_AFTER_END_MINUTES = float(os.environ.get("AUTOPILOT_LEAVE_AFTER_END_MINUTES", "5"))
# She leaves a call once she has been the only one in it for this long.
BROWSER_BOT_LEAVE_WHEN_ALONE_SECONDS = float(os.environ.get("BROWSER_BOT_LEAVE_WHEN_ALONE_SECONDS", "120"))
