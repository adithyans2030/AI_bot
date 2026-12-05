import { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { ALINA_POLL_MS } from "../config.js";
import AutopilotPanel from "./AutopilotPanel.jsx";
import "./AlinaPanel.css";

// Alina joins a class as a clearly labelled AI participant. With
// MEETING_BOT_PROVIDER=browser (or recall/attendee) she joins a real Google Meet; with "simulated"
// (the local default) the panel becomes a practice class: you type what the
// teacher says and she reacts exactly as she would in a real one.

// The practice class needs no real link, but the backend checks its format.
const PRACTICE_LINK = "https://meet.google.com/aaa-bbbb-ccc";
const FROM_MOODLE = "moodle";
const LIVE = ["joining", "waiting_room", "in_call"];

const STATUS_LABELS = {
  joining: "Joining the meeting…",
  waiting_room: "Waiting to be let in. Admit Alina in Google Meet.",
  in_call: "In the class, listening",
  ended: "Left the class",
  failed: "Could not stay in the class",
};

const ACTION_LABELS = {
  stay_silent: "Staying silent",
  ask_question: "Asking the teacher",
  ask_the_class: "Asking the class",
  run_wrap_up: "Wrapping up",
};

function fmtTime(epochSeconds) {
  return new Date(epochSeconds * 1000).toLocaleTimeString();
}

// "400 Bad Request: {"detail":"..."}" -> the detail alone.
function plainError(err) {
  const match = err.message.match(/"detail"\s*:\s*"((?:[^"\\]|\\.)*)"/);
  return match ? match[1].replace(/\\"/g, '"') : err.message;
}

// Without a Moodle sign-in (local development) the course can be given in
// the address, e.g. /app?course=2, to use that Moodle course's notes. With
// sign-in on, the signed-in course always wins and the backend refuses others.
function courseFromAddress() {
  const id = new URLSearchParams(window.location.search).get("course");
  return id && /^[A-Za-z0-9_-]{1,64}$/.test(id) ? id : null;
}

export default function AlinaPanel({ auth, units, selectedUnitId, browserSessionRunning }) {
  const courseId = (auth && auth.course_id) || courseFromAddress() || "local";

  const [page, setPage] = useState(null); // the course page: settings, provider, ...
  const [meeting, setMeeting] = useState(null);
  const [source, setSource] = useState("");
  const [meetUrl, setMeetUrl] = useState("");
  const [minutes, setMinutes] = useState(60);
  const [speech, setSpeech] = useState("");
  const [said, setSaid] = useState([]); // practice class: what "the class" said, this tab only
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const feedRef = useRef(null);

  const practice = page && page.meeting_bot_provider === "simulated";
  const live = !!meeting && LIVE.includes(meeting.status);
  const meetingId = live ? meeting.id : null;

  // The course page also says whether Alina is already in a class, so a
  // page refresh picks the running class up again.
  async function loadPage() {
    try {
      const data = await api.coursePage(courseId);
      setPage(data);
      setError("");
      if (data.settings.meet_url && data.settings.meet_url !== PRACTICE_LINK) setMeetUrl(data.settings.meet_url);
      if (data.settings.class_minutes) setMinutes(data.settings.class_minutes);
      if (data.active_meeting) setMeeting(data.active_meeting);
    } catch (err) {
      setError(`Could not reach the server: ${plainError(err)}`);
    }
  }

  useEffect(() => {
    if (auth) loadPage();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth, courseId]);

  useEffect(() => {
    if (!meetingId) return undefined;
    let stale = false;
    const timer = setInterval(async () => {
      try {
        const latest = await api.meetingStatus(meetingId);
        if (!stale) setMeeting(latest);
      } catch (err) {
        // 404: the server was restarted and no longer knows this class.
        if (!stale) setError(`Lost contact with Alina: ${plainError(err)}`);
      }
    }, ALINA_POLL_MS);
    return () => {
      stale = true;
      clearInterval(timer);
    };
  }, [meetingId]);

  // Which notes: an explicit choice wins, then Moodle if it's set up, then
  // the unit picked in the workspace, then the first saved unit.
  const notesChoice =
    source ||
    (page && page.moodle_configured && courseId !== "local" ? FROM_MOODLE : "") ||
    selectedUnitId ||
    (units.length ? units[0].id : "");

  async function run(name, action) {
    setBusy(name);
    setError("");
    try {
      await action();
    } catch (err) {
      setError(plainError(err));
    } finally {
      setBusy("");
    }
  }

  const start = () =>
    run("start", async () => {
      const length = Number(minutes);
      const started = await api.startMeeting(courseId, {
        meet_url: practice ? PRACTICE_LINK : meetUrl.trim(),
        ...(notesChoice && notesChoice !== FROM_MOODLE ? { unit_id: notesChoice } : {}),
        ...(length >= 10 && length <= 300 ? { class_minutes: length } : {}),
      });
      setSaid([]);
      setMeeting(started);
    });

  const stop = () => run("stop", async () => setMeeting(await api.stopMeeting(meeting.id)));

  const askNow = () => run("ask", async () => setMeeting(await api.askNow(meeting.id)));

  const togglePause = () =>
    run("pause", async () => {
      await api.setPaused(meeting.session_id, !meeting.paused);
      setMeeting(await api.meetingStatus(meeting.id));
    });

  const speak = (speaker) =>
    run("speak", async () => {
      const text = speaker === "teacher" ? speech.trim() : "";
      if (speaker === "teacher" && !text) return;
      await api.simulateSpeech(meeting.id, speaker, text);
      setSaid((prev) => [
        ...prev,
        { timestamp: Date.now() / 1000, who: speaker, text: text || "A student is speaking (words are never kept)." },
      ]);
      if (speaker === "teacher") setSpeech("");
    });

  const feed = meeting
    ? [
        ...said,
        ...meeting.questions.map((q) => ({ ...q, who: "alina", text: q.question })),
      ].sort((a, b) => a.timestamp - b.timestamp)
    : [];

  useEffect(() => {
    if (feedRef.current) feedRef.current.scrollTop = feedRef.current.scrollHeight;
  }, [feed.length]);

  const decision = meeting && meeting.last_decision;
  const missingLink = page && !practice && !meetUrl.trim();

  return (
    <section className="panel alina-panel" id="alina-panel" aria-label="Alina, AI student">
      <div className="alina-head">
        <h2>{(page && page.alina_name) || "Alina (AI student)"}</h2>
        {meeting && (
          <span className={`status-pill ${meeting.status === "in_call" ? "listening" : ""}`} role="status">
            {meeting.status === "in_call" && <span className="pulse-dot" />}
            {meeting.paused && live ? "In the class, paused" : STATUS_LABELS[meeting.status] || meeting.status}
          </span>
        )}
      </div>

      {error && (
        <div className="alina-error" role="alert">
          {error}
          {!page && (
            <button className="secondary" onClick={loadPage}>
              Try again
            </button>
          )}
        </div>
      )}

      {page && !live && (
        <>
          <p className="muted">
            {practice
              ? "Practice class: no real meeting is joined. Type what the teacher says and Alina listens, decides and asks, as in a real class."
              : "Alina joins your Google Meet as a labelled AI participant, listens to the teacher and asks questions in the meeting chat."}
          </p>
          <div className="alina-form">
            <div>
              <label htmlFor="alina-notes">Notes</label>
              <select id="alina-notes" value={notesChoice} onChange={(e) => setSource(e.target.value)}>
                {page.moodle_configured && courseId !== "local" && (
                  <option value={FROM_MOODLE}>From the Moodle course page (course {courseId})</option>
                )}
                {!page.moodle_configured && units.length === 0 && <option value="">Save a unit below first</option>}
                {units.map((u) => (
                  <option key={u.id} value={u.id}>
                    {u.name} ({u.num_chunks} parts)
                  </option>
                ))}
              </select>
            </div>
            {!practice && (
              <div>
                <label htmlFor="alina-link">Google Meet link</label>
                <input
                  id="alina-link"
                  type="text"
                  placeholder="https://meet.google.com/..."
                  value={meetUrl}
                  onChange={(e) => setMeetUrl(e.target.value)}
                />
              </div>
            )}
            <div>
              <label htmlFor="alina-minutes">Class length (minutes)</label>
              <input
                id="alina-minutes"
                type="number"
                min={10}
                max={300}
                value={minutes}
                onChange={(e) => setMinutes(e.target.value)}
              />
            </div>
          </div>
          <div className="row">
            <button onClick={start} disabled={!!busy || !notesChoice || missingLink || browserSessionRunning}>
              {busy === "start" ? "Starting…" : practice ? "Start practice class" : "Start meeting with Alina"}
            </button>
            {browserSessionRunning && <span className="status-line">End the running session first.</span>}
          </div>
          {!practice && (
            <AutopilotPanel courseId={courseId} settings={page.settings} meetUrl={meetUrl} onSaved={loadPage} />
          )}
        </>
      )}

      {meeting && (
        <>
          <div className="scroll-box alina-feed" ref={feedRef} aria-live="polite">
            {feed.length === 0 && (
              <div className="empty-hint">
                {live && practice
                  ? "Type something the teacher would say, below. Alina waits for a pause before asking."
                  : "No questions from Alina yet."}
              </div>
            )}
            {feed.map((item, i) => (
              <div className={`alina-line alina-line--${item.who}`} key={i}>
                <span className="alina-who">
                  {item.who === "alina" ? meeting.alina_name : item.who === "teacher" ? "Teacher" : "Student"}
                  <span className="ts">{fmtTime(item.timestamp)}</span>
                </span>
                <span>{item.text}</span>
                {item.who === "alina" && (
                  <span className="status-line">
                    {item.audience === "class" ? "To the class. " : ""}
                    {item.why ? `Why now: ${item.why}` : "You asked for this one."}
                    {item.delivered === false ? ` Not delivered: ${item.error}` : ""}
                  </span>
                )}
              </div>
            ))}
          </div>

          {live && (
            <>
              <div className="status-line" role="status">
                {busy === "ask"
                  ? "Alina is thinking of a question…"
                  : meeting.notice ||
                    (decision
                      ? `${ACTION_LABELS[decision.action] || decision.action}: ${decision.reason}`
                      : "Listening and waiting for a good moment.")}
              </div>

              {practice && (
                <form
                  className="row"
                  onSubmit={(e) => {
                    e.preventDefault();
                    speak("teacher");
                  }}
                >
                  <input
                    type="text"
                    className="alina-speech"
                    aria-label="What the teacher says"
                    placeholder="What the teacher says…"
                    value={speech}
                    onChange={(e) => setSpeech(e.target.value)}
                  />
                  <button type="submit" disabled={!!busy || !speech.trim()}>
                    Say as teacher
                  </button>
                  <button type="button" className="secondary" onClick={() => speak("student")} disabled={!!busy}>
                    A student speaks
                  </button>
                </form>
              )}

              <div className="row">
                <button onClick={askNow} disabled={!!busy || meeting.status !== "in_call"}>
                  {busy === "ask" ? "Thinking…" : "Ask now"}
                </button>
                <button className="secondary" onClick={togglePause} disabled={!!busy}>
                  {meeting.paused ? "Resume Alina" : "Pause Alina"}
                </button>
                <button className="secondary" onClick={stop} disabled={!!busy}>
                  {busy === "stop" ? "Leaving…" : "Stop Alina"}
                </button>
              </div>
            </>
          )}

          {meeting.notes && meeting.notes.warning && <div className="status-line">{meeting.notes.warning}</div>}
          {meeting.error && <div className="alina-error">{meeting.error}</div>}
          {!live && meeting.report && (
            <div className="status-line">
              Class ended after {Math.round(meeting.report.duration_minutes)} min. Alina asked {meeting.report.questions}{" "}
              question{meeting.report.questions === 1 ? "" : "s"}, covering {meeting.report.topics_covered} of{" "}
              {meeting.report.topics_total} parts of the notes.
            </div>
          )}
        </>
      )}

      <div className="ai-disclaimer">AI assistant · not a student · students' words are never kept</div>
    </section>
  );
}
