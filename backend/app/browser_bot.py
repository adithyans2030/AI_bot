"""Alina's own meeting bot: Google Chrome on this computer, signed in to
Alina's Google account, driven by Playwright (MEETING_BOT_PROVIDER=browser).

Why: Google Meet turns away bots that join as signed-out guests ("You can't
join this video call"). A real Chrome signed in to a real account is let
through like any other person, as long as someone admits her.

How it works:
- One-time setup: `python -m app.browser_bot login` opens a plain Chrome
  window (no automation) on a separate profile; sign in to Alina's Google
  account there and close it. The account's name is what Meet shows, so it
  must contain "AI" (e.g. "Alina AI"). `python -m app.browser_bot check`
  says whether the profile is signed in, and as whom.
- join() starts a thread that opens Chrome on that profile, turns the
  microphone and camera off, clicks "Ask to join" and waits to be admitted.
  The microphone is a silent file, so nothing is ever heard from Alina.
- In the call it turns on Meet's captions and reads them from the page:
  who is speaking and what they say. The meeting host (the teacher, from the
  People panel) is told apart from students. Events go straight to Alina
  (alina.deliver_event), exactly as Attendee's webhooks would.
- send_chat() types the question in the meeting chat; leave() leaves.

Privacy: nothing is recorded. Captions are only read from the page; a
student's words never leave this module except as "someone is speaking"
(alina keeps only the teacher's words). Meeting audio is muted locally.

Meet's page changes from time to time; the page details are kept together
in the SELECTORS / JS sections below so they are easy to update.
"""
from __future__ import annotations

import base64
import concurrent.futures
from concurrent.futures import Future
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import config
from .meeting_bot import CHAT_LIMIT, BotEvent, BotProviderError, Participant

log = logging.getLogger("browser_bot")

# --- Meet's page (update here when Google changes it) ---

JOIN_BUTTON = re.compile(r"^\s*(ask to join|join now|join)\s*$", re.I)
LEAVE_BUTTON = '[aria-label="Leave call" i], [aria-label^="Leave call" i]'
MIC_ON = '[aria-label*="Turn off microphone" i]'
MIC_OFF = '[aria-label*="Turn on microphone" i]'
CAM_ON = '[aria-label*="Turn off camera" i]'
CAPTIONS_OFF = '[aria-label*="Turn on captions" i]'
# The toolbar's own overflow menu. Exact label: each video tile has its own
# "More options for <name>" menu, which has no captions item, and it comes
# first on the page.
MORE_OPTIONS = 'button[aria-label="More options" i]'
CAPTIONS_MENU_ITEM = re.compile(r"captions", re.I)
SELF_SPEAKER = re.compile(r"^\s*you\s*$", re.I)
CAPTIONS_REGION = '[role="region"][aria-label*="aption" i]'
PEOPLE_BUTTON = 'button[aria-label^="People" i], button[aria-label*="Show everyone" i]'
PEOPLE_COUNT = '[role="region"][aria-label*="Call feature" i] [role="button"][aria-haspopup="dialog"]'
SIDE_PANEL_CLOSE = '[aria-label="Side panel"] button[aria-label="Close" i]'
CAPTIONS_MENU_BUTTON = 'button[aria-label="Captions and translation" i]'
# Inside that button's panel the switch reads "Turn on captions" while they
# are off (Dec 2026) and "Turn off live captions" once they are on.
LIVE_CAPTIONS_OFF = '[aria-label*="Turn on live captions" i], [role="dialog"] [aria-label*="Turn on captions" i]'
LIVE_CAPTIONS_ON = '[aria-label*="Turn off live captions" i]'
# Meet lays its toolbar out for the page width: below about 1300px it moves
# Captions and People into "More options". The page is always laid out at
# this size, whatever the size of the screen the window is on.
MEET_VIEWPORT = {"width": 1440, "height": 900}
CHAT_BUTTON = 'button[aria-label*="Chat with everyone" i], button[aria-label^="Chat" i]'
CHAT_INPUT = 'textarea[aria-label*="message" i], textarea'
DISMISS_BUTTONS = re.compile(r"^\s*(got it|dismiss|close|continue without microphone and camera|no thanks)\s*$", re.I)
NAME_INPUT = 'input[aria-label*="Your name" i], input[placeholder*="Your name" i]'

# Text on the page -> why Alina couldn't get in / is out of the call.
REFUSED = [
    (re.compile(r"can.t join this (video )?call", re.I), "Google Meet would not let Alina join this call."),
    (re.compile(r"denied your request|asked you to leave|you.ve been removed", re.I),
     "Someone in the meeting declined or removed Alina."),
    (re.compile(r"no one responded to your request", re.I), "Nobody let Alina in."),
    (re.compile(r"check your meeting code|meeting code is invalid|isn.t valid", re.I),
     "That Google Meet link doesn't lead to a meeting."),
]
OUT_OF_CALL_BUTTONS = re.compile(r"^\s*(rejoin|return to home screen)\s*$", re.I)

# Caption entries: each speaker turn has an avatar <img>, the speaker's name
# and the words. Every entry gets a stable id (data-alina-id) so its text can
# be followed as Meet writes and corrects it.
CAPTIONS_JS = """
(selector) => {
  const region = document.querySelector(selector);
  if (!region) return null;
  window.__alinaSeq = window.__alinaSeq || 0;
  const entries = new Set();
  for (const img of region.querySelectorAll('img')) {
    let node = img;
    while (node.parentElement && node.parentElement !== region &&
           node.parentElement.querySelectorAll('img').length === 1) {
      node = node.parentElement;
    }
    entries.add(node);
  }
  const out = [];
  for (const entry of entries) {
    const lines = (entry.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
    if (lines.length < 2) continue;
    if (!entry.dataset.alinaId) entry.dataset.alinaId = String(++window.__alinaSeq);
    out.push({id: entry.dataset.alinaId, speaker: lines[0], text: lines.slice(1).join(' ')});
  }
  return out;
}
"""

# Alina's voice. Runs before Meet's own code: the microphone Meet gets is a
# silent audio line that only window.__alinaSay() puts sound on (a spoken
# question, as a WAV file in base64). Nothing from the computer's real
# microphone is ever used.
VOICE_JS = """
(() => {
  const media = navigator.mediaDevices;
  if (!media || media.__alina) return;
  media.__alina = true;
  const original = media.getUserMedia.bind(media);
  let ctx = null, line = null;
  const ensure = () => {
    if (!ctx) { ctx = new AudioContext(); line = ctx.createMediaStreamDestination(); }
    return line;
  };
  media.getUserMedia = async (constraints) => {
    const stream = await original(constraints);
    if (constraints && constraints.audio) {
      const out = ensure();
      for (const track of stream.getAudioTracks()) { stream.removeTrack(track); track.stop(); }
      stream.addTrack(out.stream.getAudioTracks()[0].clone());
    }
    return stream;
  };
  window.__alinaSay = async (b64) => {
    const out = ensure();
    if (ctx.state !== 'running') await ctx.resume();
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
    const buffer = await ctx.decodeAudioData(bytes.buffer);
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(out);
    source.start();
    return buffer.duration;
  };
})();
"""

# What the page looks like, for fixing the selectors above. Text is cut short.
PAGE_REPORT_JS = r"""
() => {
  const short = (s, n) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const buttons = [...document.querySelectorAll('button, [role="button"], [role="menuitem"]')]
    .map(b => short(b.getAttribute('aria-label') || b.innerText, 60)).filter(Boolean);
  const captionish = [...document.querySelectorAll('[aria-label], [jsname]')]
    .filter(e => /caption|subtit/i.test(e.getAttribute('aria-label') || ''))
    .map(e => ({tag: e.tagName, role: e.getAttribute('role'), label: e.getAttribute('aria-label'),
                pressed: e.getAttribute('aria-pressed'), text: short(e.innerText, 80)}));
  const regions = [...document.querySelectorAll('[role="region"], [aria-live]')]
    .map(e => ({tag: e.tagName, role: e.getAttribute('role'), label: e.getAttribute('aria-label'),
                live: e.getAttribute('aria-live'), imgs: e.querySelectorAll('img').length, text: short(e.innerText, 100)}));
  return {url: location.href.split('?')[0], width: innerWidth, buttons: [...new Set(buttons)], captionish, regions};
}
"""

# People panel: who is in the call, who is a meeting host, which one is us.
PEOPLE_JS = """
() => {
  const out = [];
  for (const item of document.querySelectorAll('[role="listitem"]')) {
    const text = item.innerText || '';
    const name = (item.getAttribute('aria-label') || text.split('\\n')[0] || '').trim();
    if (!name) continue;
    out.push({name, host: /meeting host/i.test(text), me: /\\(you\\)/i.test(text)});
  }
  return out;
}
"""


# --- Captions -> events (no browser needed; unit-tested) ---


# Meet keeps one caption block for as long as the same person talks, which
# can be minutes. Alina needs each part of it stamped with when it was said,
# so a long block is cut into pieces at sentence ends.
PIECE_WORDS = 30  # a finished sentence after this many open words closes a piece
PIECE_MAX_WORDS = 70  # a piece is closed here even without a full stop
EDITABLE_TAIL = 4  # Meet still corrects the last few words: never cut inside them


@dataclass
class _Entry:
    speaker: str
    text: str
    changed_at: float
    sent_text: str = ""
    sent_at: float = 0.0
    closed_text: str = ""  # words already sent as finished pieces
    piece: int = 0  # number of the piece still growing


@dataclass
class CaptionTracker:
    """Turns successive readings of Meet's caption area into Alina's events:
    speech_start / speech_stop (pacing) and transcript (the words, in pieces
    of a sentence or a few; a piece is sent again under the same utterance id
    while it grows and as Meet corrects it)."""

    bot_id: str
    is_host: Callable[[str], bool]
    quiet_seconds: float = 1.5  # no new words for this long = stopped speaking
    resend_seconds: float = 3.0  # a growing piece is sent this often
    entries: Dict[str, _Entry] = field(default_factory=dict)
    speaking: Dict[str, float] = field(default_factory=dict)  # speaker -> last new words

    def _participant(self, speaker: str) -> Participant:
        return Participant(id=speaker, name=speaker, is_host=self.is_host(speaker))

    def _piece(self, key: str, entry: _Entry, words: List[str]) -> BotEvent:
        return BotEvent(
            "transcript", self.bot_id, self._participant(entry.speaker), text=" ".join(words),
            extra={"utterance_id": f"{self.bot_id}:{key}:{entry.piece}"},
        )

    @staticmethod
    def _open_words(entry: _Entry) -> List[str]:
        """The words after the closed pieces. Meet may drop the start of a very
        long block, so the closed part is found again by its last words."""
        words, closed = entry.text.split(), entry.closed_text.split()
        if words[: len(closed)] == closed:
            return words[len(closed):]
        anchor = closed[-6:]
        for i in range(len(words) - len(anchor), -1, -1):
            if words[i: i + len(anchor)] == anchor:
                return words[i + len(anchor):]
        return words

    def _send(self, key: str, entry: _Entry, now: float) -> List[BotEvent]:
        events: List[BotEvent] = []
        open_words = self._open_words(entry)
        while len(open_words) >= PIECE_WORDS + EDITABLE_TAIL:
            closable = open_words[:-EDITABLE_TAIL]
            ends = [i + 1 for i, w in enumerate(closable) if w[-1:] in ".?!" and i + 1 >= PIECE_WORDS // 3]
            cut = ends[-1] if ends else (PIECE_MAX_WORDS if len(closable) >= PIECE_MAX_WORDS else 0)
            if not cut:
                break
            events.append(self._piece(key, entry, open_words[:cut]))
            entry.closed_text = " ".join(entry.closed_text.split() + open_words[:cut])
            entry.piece += 1
            open_words = open_words[cut:]
        if open_words:
            events.append(self._piece(key, entry, open_words))
        entry.sent_text, entry.sent_at = entry.text, now
        return events

    def update(self, readings: List[Dict[str, str]], now: float) -> List[BotEvent]:
        events: List[BotEvent] = []
        for item in readings:
            key, speaker, text = str(item["id"]), item["speaker"].strip(), " ".join(item["text"].split())
            if not speaker or not text or SELF_SPEAKER.match(speaker):
                continue  # Meet captions Alina's own voice as "You"
            entry = self.entries.get(key)
            if entry is None:
                entry = self.entries[key] = _Entry(speaker, text, now)
            elif entry.text != text:
                entry.text, entry.changed_at = text, now
            else:
                continue
            if speaker not in self.speaking:
                events.append(BotEvent("speech_start", self.bot_id, self._participant(speaker)))
            self.speaking[speaker] = now

        for key, entry in self.entries.items():
            if entry.text == entry.sent_text:
                continue
            settled = now - entry.changed_at >= self.quiet_seconds
            if settled or now - entry.sent_at >= self.resend_seconds:
                events.extend(self._send(key, entry, now))

        for speaker, last in list(self.speaking.items()):
            if now - last >= self.quiet_seconds:
                del self.speaking[speaker]
                events.append(BotEvent("speech_stop", self.bot_id, self._participant(speaker)))

        # Meet drops old entries from the page; forget ones long settled.
        for key in [k for k, e in self.entries.items() if e.text == e.sent_text and now - e.changed_at > 120]:
            del self.entries[key]
        return events


# --- Helpers ---


def _deliver(event: BotEvent) -> None:
    from . import alina  # here, not at the top: alina imports this module's caller

    try:
        alina.deliver_event(event)
    except Exception:
        log.exception("Alina could not take an event from the browser bot")


def _status(bot_id: str, status: str, message: str = "") -> None:
    _deliver(BotEvent("status", bot_id, status=status, extra={"message": message} if message else {}))


def _media_files(folder: Path) -> Dict[str, Path]:
    """A silent microphone and a black camera, so even if Meet turned them
    on, nothing would be heard or seen."""
    folder.mkdir(parents=True, exist_ok=True)
    audio, video = folder / "silence.wav", folder / "black.y4m"
    if not audio.exists():
        with wave.open(str(audio), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)
    if not video.exists():
        width, height = 320, 240
        frame = b"FRAME\n" + bytes([16]) * (width * height) + bytes([128]) * (width * height // 2)
        video.write_bytes(f"YUV4MPEG2 W{width} H{height} F1:1 Ip A1:1 C420jpeg\n".encode() + frame)
    return {"audio": audio, "video": video}


def chrome_args(media: Dict[str, Path]) -> List[str]:
    return [
        "--use-fake-ui-for-media-stream",  # no permission prompts
        "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={media['audio']}",
        f"--use-file-for-fake-video-capture={media['video']}",
        "--mute-audio",  # the class isn't played through this computer's speakers
        "--disable-blink-features=AutomationControlled",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--autoplay-policy=no-user-gesture-required",  # Alina's voice can play
        "--no-first-run",
        "--no-default-browser-check",
        # The window's size only; Meet's layout width is fixed by
        # MEET_VIEWPORT, since a small screen clamps the window.
        "--window-size=1366,850",
    ] + ([f"--remote-debugging-port={config.BROWSER_BOT_DEBUG_PORT}"] if config.BROWSER_BOT_DEBUG_PORT else [])


def synthesize(text: str, path: Path) -> None:
    """Text -> WAV with Windows' built-in voices (System.Speech), on this
    computer. The text goes in through an environment variable, never into
    the command line."""
    if sys.platform != "win32":
        raise BotProviderError("Speaking out loud needs Windows' built-in voices.")
    script = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "try { $s.SelectVoice($env:ALINA_TTS_VOICE) } catch {};"
        "$s.SetOutputToWaveFile($env:ALINA_TTS_PATH);"
        "$s.Speak($env:ALINA_TTS_TEXT);"
        "$s.Dispose()"
    )
    env = {**os.environ, "ALINA_TTS_TEXT": text, "ALINA_TTS_PATH": str(path), "ALINA_TTS_VOICE": config.BROWSER_BOT_VOICE}
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, check=True, timeout=60, capture_output=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BotProviderError(f"Text-to-speech failed: {exc}") from exc
    if not path.exists() or path.stat().st_size < 100:
        raise BotProviderError("Text-to-speech produced no audio.")


# --- The bot ---


def _voice(message: str) -> str:
    """A question as speech: base64 WAV. Safe to call from any thread."""
    wav = config.BROWSER_BOT_PROFILE_DIR.parent / "media" / f"say-{uuid.uuid4().hex[:8]}.wav"
    try:
        synthesize(clean_chat(message), wav)
        return base64.b64encode(wav.read_bytes()).decode("ascii")
    finally:
        wav.unlink(missing_ok=True)


class BrowserBot(threading.Thread):
    def __init__(self, bot_id: str, meeting_url: str, intro_message: str):
        super().__init__(name=f"alina-{bot_id}", daemon=True)
        self.bot_id = bot_id
        self.meeting_url = meeting_url
        self.intro_message = intro_message
        self.commands: "queue.Queue[tuple]" = queue.Queue()
        self.in_call = False
        self.done = threading.Event()
        self.hosts: set = set()
        self.known_people: set = set()
        self.people_checked_at = 0.0
        self.page = None
        self.reports_saved: set = set()
        self.captions_item_clicked = False

    # Called from other threads.
    def call(self, name: str, *args: Any, timeout: float = 30) -> Any:
        if self.done.is_set():
            raise BotProviderError("Alina is no longer in the meeting.")
        future: concurrent.futures.Future = concurrent.futures.Future()
        self.commands.put((name, args, future))
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            raise BotProviderError(f"The browser bot did not answer ({name}).") from exc

    def run(self) -> None:
        try:
            self._wait_until_registered()
            self._run()
        except _Stop:
            pass
        except Exception as exc:  # anything unexpected ends the bot, visibly
            log.exception("Browser bot %s failed", self.bot_id)
            _status(self.bot_id, "fatal", f"Alina's browser failed: {exc}")
        finally:
            self.done.set()
            while not self.commands.empty():
                _, _, future = self.commands.get_nowait()
                future.set_exception(BotProviderError("Alina is no longer in the meeting."))

    def _wait_until_registered(self) -> None:
        from . import alina

        deadline = time.time() + 20
        while self.bot_id not in alina.BOT_INDEX and time.time() < deadline:
            time.sleep(0.2)

    def _run(self) -> None:
        from playwright.sync_api import sync_playwright

        profile = config.BROWSER_BOT_PROFILE_DIR
        if not profile.exists():
            _status(self.bot_id, "fatal", "Alina's Chrome isn't set up. Run: python -m app.browser_bot login")
            return
        media = _media_files(profile.parent / "media")
        with sync_playwright() as pw:
            try:
                context = pw.chromium.launch_persistent_context(
                    str(profile),
                    channel=config.BROWSER_BOT_CHANNEL,
                    headless=False,
                    args=chrome_args(media),
                    ignore_default_args=["--enable-automation"],
                    permissions=["microphone", "camera"],
                    viewport=MEET_VIEWPORT,
                )
            except Exception as exc:
                in_use = "existing browser session" in str(exc) or "already in use" in str(exc)
                _status(self.bot_id, "fatal", (
                    "Alina's Chrome profile is already open in another window (probably the sign-in "
                    "window). Close that Chrome window and start again."
                ) if in_use else f"Alina's Chrome could not start: {str(exc).splitlines()[0]}")
                return
            try:
                context.add_init_script(VOICE_JS)
                self.page = context.pages[0] if context.pages else context.new_page()
                self._join()
                self._in_call()
            except _Fatal as exc:
                _status(self.bot_id, "fatal", str(exc))
            finally:
                self._leave_quietly()
                context.close()

    # --- Joining ---

    def _join(self) -> None:
        page = self.page
        _status(self.bot_id, "joining_call")
        page.goto(self.meeting_url, wait_until="domcontentloaded", timeout=60000)
        deadline = time.time() + 90
        while time.time() < deadline:
            self._commands()
            self._check_refused()
            if page.locator(NAME_INPUT).count():
                raise _Fatal(
                    "Alina's Chrome is not signed in to her Google account. "
                    "Run: python -m app.browser_bot login"
                )
            self._dismiss_dialogs()
            self._click_all(MIC_ON)
            self._click_all(CAM_ON)
            join = page.get_by_role("button", name=JOIN_BUTTON)
            if join.count():
                join.first.click()
                break
            page.wait_for_timeout(1000)
        else:
            raise _Fatal("Couldn't find Meet's join button. Is the meeting link right?")

        _status(self.bot_id, "in_waiting_room")
        deadline = time.time() + config.BROWSER_BOT_ADMIT_TIMEOUT_SECONDS
        while time.time() < deadline:
            self._commands()
            if self._visible(LEAVE_BUTTON):
                self.in_call = True
                _status(self.bot_id, "in_call_recording")
                return
            self._check_refused()
            page.wait_for_timeout(1000)
        raise _Fatal(f"Nobody let Alina in within {int(config.BROWSER_BOT_ADMIT_TIMEOUT_SECONDS // 60)} minutes.")

    # --- In the call ---

    def _in_call(self) -> None:
        page = self.page
        page.wait_for_timeout(2000)
        self._dismiss_dialogs()
        self._click_all(MIC_ON)
        self._click_all(CAM_ON)
        self._read_people(force=True)
        self._captions_on()
        if self.intro_message:
            try:
                self._send_chat(self.intro_message)
            except BotProviderError as exc:
                log.warning("Intro message not sent: %s", exc)

        tracker = CaptionTracker(self.bot_id, self._is_host)
        gone_since: Optional[float] = None
        alone_since: Optional[float] = None
        last_captions_check = last_count_check = time.time()
        in_call_since = time.time()
        heard_anything = False
        while True:
            self._commands()
            now = time.time()
            readings = page.evaluate(CAPTIONS_JS, CAPTIONS_REGION)
            if readings and not heard_anything:
                heard_anything = True
                log.warning("Alina is reading the captions (first words from %s)", readings[0]["speaker"])
            elif not heard_anything and now - in_call_since > 90:
                # Captions should be on by now; if someone has spoken, Meet's
                # caption area has moved. Saved once, while still in the call.
                self._save_page_report("no-caption-text")
            if readings is None and now - last_captions_check > 30:
                self._captions_on()  # checks first, so it never turns them off
                last_captions_check = now
            for item in readings or []:
                if item["speaker"] not in self.known_people:
                    self._read_people()
            for event in tracker.update(readings or [], now):
                _deliver(event)

            # Everyone else has gone (the teacher left without ending the call).
            if now - last_count_check >= 10:
                last_count_check = now
                count = self._participant_count()
                if count == 1:
                    alone_since = alone_since or now
                elif count is not None:
                    alone_since = None
                if alone_since and now - alone_since >= config.BROWSER_BOT_LEAVE_WHEN_ALONE_SECONDS:
                    log.warning("Alina was left alone in the call, so she leaves")
                    self.in_call = False
                    _status(self.bot_id, "call_ended")
                    raise _Stop()

            # Meet keeps a hidden "Leave call" button after the call, so only a
            # visible one counts; "Rejoin" means she is out.
            if self._visible(LEAVE_BUTTON) and not self._visible_button(OUT_OF_CALL_BUTTONS):
                gone_since = None
            else:
                gone_since = gone_since or now
                if now - gone_since > 5 or self._visible_button(OUT_OF_CALL_BUTTONS):
                    self.in_call = False
                    _status(self.bot_id, "call_ended")
                    raise _Stop()
            page.wait_for_timeout(700)

    def _captions_on(self) -> bool:
        """Makes sure Meet's live captions are on. Checks the state first and
        only switches them on if they are off: never a blind toggle, which
        would turn them off again. (Meet only shows the caption area once
        someone speaks, so a missing area alone doesn't mean "off".)"""
        page = self.page
        if page.locator(CAPTIONS_REGION).count():
            return True
        for attempt in (self._captions_from_cc_menu, self._captions_from_toolbar, self._captions_from_more_menu):
            try:
                state = attempt()
            except Exception as exc:
                log.warning("Turning captions on (%s) failed: %s", attempt.__name__, exc)
                continue
            if state:
                return True
        log.warning("Captions did not turn on yet")
        self._save_page_report("captions")
        return False

    def _captions_from_cc_menu(self) -> bool:
        """Meet (Dec 2026): toolbar "Captions and translation" opens a panel
        whose first switch says "Turn on captions" / "Turn off live captions"."""
        page = self.page
        menu = page.locator(CAPTIONS_MENU_BUTTON)
        if not menu.count():
            return False
        menu.first.click(timeout=3000)
        page.wait_for_timeout(800)
        try:
            switch_on = page.locator(LIVE_CAPTIONS_OFF)
            if switch_on.count():
                switch_on.first.click(timeout=3000)
                page.wait_for_timeout(800)
                on = bool(page.locator(LIVE_CAPTIONS_ON).count() or page.locator(CAPTIONS_REGION).count())
                log.warning("Live captions switched on" if on else "Clicked 'Turn on captions' but they are not on yet")
                return on
            return bool(page.locator(LIVE_CAPTIONS_ON).count())
        finally:
            page.keyboard.press("Escape")

    def _captions_from_toolbar(self) -> bool:
        """Older Meet: a "Turn on captions" button on the toolbar."""
        button = self.page.locator(CAPTIONS_OFF)
        if not button.count():
            return False
        button.first.click(timeout=3000)
        return True

    def _captions_from_more_menu(self) -> bool:
        """Narrow layouts: the toolbar's "More options" menu holds captions,
        either as a switch ("Turn on captions") or as an item that opens the
        "Captions and translation" submenu ("Turn on live captions"). Reads
        the state first; an item that names no state is clicked only once
        per meeting, so a repeat check can never switch captions off."""
        page = self.page
        more = page.locator(MORE_OPTIONS)
        if not more.count():
            return False
        more.first.click(timeout=3000)
        page.wait_for_timeout(800)
        try:
            if page.locator(LIVE_CAPTIONS_ON).count():
                return True
            item = page.get_by_role("menuitem", name=CAPTIONS_MENU_ITEM)
            if not item.count():
                return False
            label = " ".join(
                filter(None, [item.first.get_attribute("aria-label"), item.first.text_content()])
            ).lower()
            if "turn off" in label:
                return True
            explicit = "turn on" in label
            if not explicit and self.captions_item_clicked:
                return False
            item.first.click(timeout=3000)
            self.captions_item_clicked = True
            page.wait_for_timeout(800)
            submenu_on = page.locator(LIVE_CAPTIONS_OFF)
            if submenu_on.count():
                submenu_on.first.click(timeout=3000)
                page.wait_for_timeout(500)
                log.warning("Live captions switched on (from More options)")
                return True
            if page.locator(LIVE_CAPTIONS_ON).count():
                return True
            if explicit:
                log.warning("Captions switched on (from More options)")
            return explicit
        finally:
            page.keyboard.press("Escape")

    def _people_button(self):
        """Older Meet: a "People" button. Meet (Dec 2026): the participant
        count at the top right ("2"), which opens the People panel."""
        page = self.page
        button = page.locator(PEOPLE_BUTTON)
        if button.count():
            return button.first
        for element in page.locator(PEOPLE_COUNT).all():
            try:
                if element.is_visible() and re.fullmatch(r"\s*\d+\s*", element.inner_text(timeout=1000)):
                    return element
            except Exception:
                continue
        return None

    def _participant_count(self) -> Optional[int]:
        """The number on Meet's participant button (Alina included), or None."""
        for element in self.page.locator(PEOPLE_COUNT).all():
            try:
                if element.is_visible():
                    text = element.inner_text(timeout=1000).strip()
                    if re.fullmatch(r"\d+", text):
                        return int(text)
            except Exception:
                continue
        return None

    def _read_people(self, force: bool = False) -> None:
        """Who is the meeting host (the teacher). Read at the start and when
        someone new speaks, at most every 30 s. If Meet shows no host label,
        the one other person in a two-person call is taken as the teacher."""
        now = time.time()
        if not force and now - self.people_checked_at < 30:
            return
        self.people_checked_at = now
        page = self.page
        button = self._people_button()
        if button is None:
            log.warning("Couldn't find Meet's participant list")
            self._save_page_report("people")
            return
        button.click(timeout=3000)
        page.wait_for_timeout(1500)
        people = page.evaluate(PEOPLE_JS) or []
        self._close_side_panel()
        others = []
        for person in people:
            name = _clean_name(person["name"])
            self.known_people.add(name)
            if person["me"]:
                if not re.search(r"\bAI\b", name):
                    raise _Fatal(
                        f"Alina's Google account is named \"{name}\". It must say she is an AI "
                        '(e.g. "Alina AI"): change the name in her Google account.'
                    )
                continue
            others.append(name)
            if person["host"]:
                self.hosts.add(name)
        if not self.hosts and len(others) == 1:
            self.hosts.add(others[0])
        if people and not self.hosts:
            log.warning("No meeting host found among %d people", len(others))

    def _close_side_panel(self) -> None:
        for close in self.page.locator(SIDE_PANEL_CLOSE).all():
            try:
                if close.is_visible():
                    close.click(timeout=3000)
                    return
            except Exception:
                continue
        self.page.keyboard.press("Escape")

    def _is_host(self, speaker: str) -> bool:
        return _clean_name(speaker) in self.hosts

    def _send_chat(self, message: str) -> None:
        page = self.page
        text = clean_chat(message)
        if not text:
            raise BotProviderError("There was nothing to send.")
        # Meet keeps the chat's textarea on the page while the chat panel is
        # closed (or replaced by People), so only a visible box will do.
        box = page.locator(CHAT_INPUT).filter(visible=True)
        if not box.count():
            button = page.locator(CHAT_BUTTON).filter(visible=True)
            if not button.count():
                self._save_page_report("chat-button")
                raise BotProviderError("Couldn't find Meet's chat button.")
            button.first.click(timeout=3000)
            try:
                box.first.wait_for(state="visible", timeout=5000)
            except Exception:
                self._save_page_report("chat-input")
                raise BotProviderError("Couldn't open the meeting chat (the host may have turned chat off).")
        box.first.fill(text, timeout=5000)
        box.first.press("Enter")

    def _say(self, message: str) -> None:
        """Unmute, say the question, mute again. Her microphone carries only
        this voice (VOICE_JS), never the computer's real microphone."""
        self._play(_voice(message))

    def _play(self, audio: str) -> None:
        """Play a spoken question (base64 WAV) into the meeting."""
        page = self.page
        unmute = page.locator(MIC_OFF)
        if unmute.count():
            unmute.first.click(timeout=3000)
            page.wait_for_timeout(400)
        try:
            seconds = page.evaluate("(b64) => window.__alinaSay ? window.__alinaSay(b64) : -1", audio)
            if seconds is None or seconds < 0:
                raise BotProviderError("Alina's voice isn't set up on this page.")
            page.wait_for_timeout(int(seconds * 1000) + 600)
        finally:
            self._click_all(MIC_ON)

    # --- Commands from other threads ---

    def _commands(self) -> None:
        while True:
            try:
                name, args, future = self.commands.get_nowait()
            except queue.Empty:
                return
            if name == "leave":
                future.set_result(None)
                raise _Stop()
            try:
                if name == "send_chat":
                    if not self.in_call:
                        raise BotProviderError("Alina hasn't been let into the meeting yet.")
                    self._deliver_question(*args, done=future)
                if not future.done():
                    future.set_result(None)
            except Exception as exc:
                future.set_exception(exc if isinstance(exc, BotProviderError) else BotProviderError(str(exc)))

    def _deliver_question(self, message: str, done: Future) -> None:
        """Type the question in the chat while its voice is being made (a
        couple of seconds), then say it. The caller hears back as soon as
        the chat has it; the voice follows."""
        voice: Optional[Future] = None
        if config.BROWSER_BOT_SPEAK:
            voice = Future()

            def make_voice() -> None:
                try:
                    voice.set_result(_voice(message))
                except Exception as exc:
                    voice.set_exception(exc)

            threading.Thread(target=make_voice, daemon=True).start()
        try:
            self._send_chat(message)
            done.set_result(None)
        except Exception as exc:  # the voice may still reach the class
            done.set_exception(exc if isinstance(exc, BotProviderError) else BotProviderError(str(exc)))
        if voice is not None:
            try:
                self._play(voice.result(timeout=60))
            except Exception as exc:
                log.warning("Alina could not say the question out loud: %s", exc)

    def _save_page_report(self, why: str) -> None:
        """Once per problem per meeting: Meet's button labels and anything
        caption-like, saved on this computer only (next to Alina's profile),
        so the page details above can be updated when Meet changes."""
        if why in self.reports_saved:
            return
        self.reports_saved.add(why)
        try:
            report = self.page.evaluate(PAGE_REPORT_JS)
            folder = config.BROWSER_BOT_PROFILE_DIR.parent / "reports"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{why}-{time.strftime('%Y%m%d-%H%M%S')}.json"
            path.write_text(json.dumps(report, indent=1), encoding="utf-8")
            log.warning("Saved a page report for the developers: %s", path)
        except Exception as exc:
            log.warning("Could not save a page report: %s", exc)

    # --- Small page helpers ---

    def _visible(self, selector: str) -> bool:
        return self.page.locator(selector).filter(visible=True).count() > 0

    def _visible_button(self, name: "re.Pattern[str]") -> bool:
        return self.page.get_by_role("button", name=name).filter(visible=True).count() > 0

    def _page_text(self) -> str:
        try:
            return self.page.locator("body").inner_text(timeout=2000)
        except Exception:
            return ""

    def _check_refused(self) -> None:
        text = self._page_text()
        for pattern, message in REFUSED:
            if pattern.search(text):
                raise _Fatal(message)

    def _click_all(self, selector: str) -> None:
        for element in self.page.locator(selector).all():
            try:
                element.click(timeout=2000)
            except Exception:
                pass

    def _dismiss_dialogs(self) -> None:
        buttons = self.page.get_by_role("button", name=DISMISS_BUTTONS)
        for element in buttons.all():
            try:
                element.click(timeout=1000)
            except Exception:
                pass

    def _leave_quietly(self) -> None:
        if self.page is None:
            return
        try:
            leave = self.page.locator(LEAVE_BUTTON)
            if leave.count():
                leave.first.click(timeout=3000)
                self.page.wait_for_timeout(1000)
        except Exception:
            pass


class _Stop(Exception):
    """The bot is done (asked to leave, or the call ended)."""


class _Fatal(Exception):
    """Alina can't be (or stay) in the call; the message says why."""


def _clean_name(name: str) -> str:
    return re.sub(r"\s*\((you|presentation)\)\s*$", "", name.strip(), flags=re.I)


def clean_chat(message: str) -> str:
    """One line (Enter sends) within Meet's limit."""
    return " ".join(message.split())[:CHAT_LIMIT].rstrip()


# --- Provider ---


class BrowserBotProvider:
    name = "browser"
    confirms_chat = False
    holds_class_data = False  # nothing is stored anywhere but in the app

    def __init__(self):
        self.bots: Dict[str, BrowserBot] = {}

    def join(self, meeting_url: str, bot_name: str, intro_message: str, webhook_url: str) -> str:
        try:
            import playwright  # noqa: F401
        except ImportError as exc:
            raise BotProviderError("Playwright is not installed: pip install playwright") from exc
        if not config.BROWSER_BOT_PROFILE_DIR.exists():
            raise BotProviderError("Alina's Chrome isn't set up yet. Run: python -m app.browser_bot login")
        if any(not bot.done.is_set() for bot in self.bots.values()):
            raise BotProviderError("Alina is already in a meeting on this computer.")
        bot_id = f"browser-{uuid.uuid4().hex[:12]}"
        bot = BrowserBot(bot_id, meeting_url, intro_message)
        self.bots[bot_id] = bot
        bot.start()
        return bot_id

    def _bot(self, bot_id: str) -> BrowserBot:
        bot = self.bots.get(bot_id)
        if bot is None or bot.done.is_set():
            raise BotProviderError("Alina is no longer in the meeting.")
        return bot

    def send_chat(self, bot_id: str, message: str) -> None:
        self._bot(bot_id).call("send_chat", message, timeout=90)

    def leave(self, bot_id: str) -> None:
        bot = self.bots.get(bot_id)
        if bot is None or bot.done.is_set():
            return
        try:
            bot.call("leave", timeout=15)
        except BotProviderError:
            pass
        bot.join(timeout=20)


# --- One-time setup from the command line ---


def _chrome_path() -> Optional[str]:
    candidates = {
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "google-chrome",
        ],
        "msedge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "microsoft-edge"],
    }[config.BROWSER_BOT_CHANNEL]
    for path in candidates:
        if Path(path).exists() or shutil.which(path):
            return path
    return None


def login() -> None:
    """Opens a plain Chrome (not automated, so Google's sign-in works) on
    Alina's profile."""
    chrome = _chrome_path()
    if chrome is None:
        sys.exit("Google Chrome was not found.")
    config.BROWSER_BOT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Opening Chrome with Alina's profile ({config.BROWSER_BOT_PROFILE_DIR}).")
    print('Sign in to Alina\'s Google account (its name must contain "AI"), then close that Chrome window.')
    subprocess.run([chrome, f"--user-data-dir={config.BROWSER_BOT_PROFILE_DIR}", "--no-first-run",
                    "https://accounts.google.com/"])


def check() -> None:
    """Says whether Alina's profile is signed in, and under which name."""
    from playwright.sync_api import sync_playwright

    if not config.BROWSER_BOT_PROFILE_DIR.exists():
        sys.exit("Not set up yet. Run: python -m app.browser_bot login")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            str(config.BROWSER_BOT_PROFILE_DIR), channel=config.BROWSER_BOT_CHANNEL, headless=False,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://myaccount.google.com/personal-info", wait_until="domcontentloaded")
        page.wait_for_timeout(5000)
        if "accounts.google.com" in page.url:
            print("NOT signed in. Run: python -m app.browser_bot login")
        else:
            match = re.search(r"\bName\s*\n\s*(.+)", page.locator("body").inner_text())
            name = match.group(1).strip() if match else "(name not found)"
            ok = bool(re.search(r"\bAI\b", name))
            print(f"Signed in as: {name}")
            print("Name is fine." if ok else 'The name must contain "AI" (e.g. "Alina AI"). Change it in the Google account.')
        context.close()


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "login":
        login()
    elif command == "check":
        check()
    else:
        sys.exit("Usage: python -m app.browser_bot login | check")
