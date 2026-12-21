import { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { ALINA_POLL_MS } from "../config.js";
import { courseIdFor, fmtTime, plainError } from "../course.js";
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

export default function AlinaPanel({ auth, units, selectedUnitId, browserSessionRunning, onLiveChange, refreshKey }) {
  const courseId = courseIdFor(auth);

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

  useEffect(() => {
    if (onLiveChange) onLiveChange(live);
  }, [live, onLiveChange]);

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
  }, [auth, courseId, refreshKey]);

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

  // Common-mistake checks: the course's choice, else the server's default (off).
  const mistakeChecks = !!(
    page && (page.settings.misconception_questions ?? page.misconception_questions_default)
  );
  const toggleMistakeChecks = (on) =>
    run("mistakes", async () => {
      const settings = await api.saveCourseSettings(courseId, { misconception_questions: on });
      setPage((prev) => ({ ...prev, settings }));
    });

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
  const alinaName = (meeting && meeting.alina_name) || (page && page.alina_name) || "Alina";

  let startBlocker = "";
  if (browserSessionRunning) startBlocker = "End the live class session first.";
  else if (!notesChoice) startBlocker = "Save a unit first, on the Units view.";
  else if (missingLink) startBlocker = "Paste the class's Google Meet link.";

  const statusText = meeting
    ? meeting.paused && live
      ? "In the class, paused"
      : STATUS_LABELS[meeting.status] || meeting.status
    : "Not in a class";

  const mistakeToggle = page && (
    <label className="check-field">
      <input
        type="checkbox"
        checked={mistakeChecks}
        disabled={!!busy}
        onChange={(e) => toggleMistakeChecks(e.target.checked)}
      />
      <span>
        Common-mistake checks
        <span className="hint">
          Now and then {alinaName} suggests a mistake students often make, always as a question ("Professor, I
          think …, is that right?"), for you to correct for the class. Off unless you switch it on; the report
          lists each one and whether it was corrected.
        </span>
      </span>
    </label>
  );

  return (
    <>
      <header className="view-head">
        <div>
          <h1>{practice ? "Practice class with Alina" : "Alina in Google Meet"}</h1>
          <p className="view-sub">
            {practice
              ? "No real meeting is joined. Type what the teacher says and Alina listens, decides and asks, as in a real class."
              : `${alinaName} joins your Meet as a labelled AI participant and asks questions in the meeting chat.`}
          </p>
        </div>
        <div className="view-actions">
          <span className={`status-pill${meeting && meeting.status === "in_call" && !meeting.paused ? " is-live" : ""}`} role="status">
            {meeting && meeting.status === "in_call" && !meeting.paused && <span className="state-dot" aria-hidden="true" />}
            {statusText}
          </span>
        </div>
      </header>

      {error && (
        <div className="alert" role="alert">
          <span>{error}</span>
          {!page && (
            <button className="secondary small" onClick={loadPage}>
              Try again
            </button>
          )}
        </div>
      )}

      <div className="grid-main grid-main--stretch">
        <section className="card chat-card grow" id="alina-panel" aria-labelledby="h-chat">
          <div className="card-head">
            <h2 id="h-chat">{practice ? "Practice class" : "Meeting chat"}</h2>
            <span className="meta">
              {meeting ? `${meeting.questions.length} question${meeting.questions.length === 1 ? "" : "s"} from ${alinaName}` : ""}
            </span>
          </div>

          <div className={`log alina-feed${live ? " is-live" : ""}`} ref={feedRef} aria-live="polite">
            {feed.length === 0 ? (
              <p className="empty">
                {live && practice
                  ? "Type something the teacher would say, below. Alina waits for a pause before asking."
                  : live
                    ? `No questions from ${alinaName} yet.`
                    : `${alinaName}'s questions appear here once she is in a class.`}
              </p>
            ) : (
              feed.map((item, i) => (
                <div className={`bubble bubble--${item.who}`} key={i}>
                  <span className="bubble-who">
                    {item.who === "alina" ? alinaName : item.who === "teacher" ? "Teacher" : "Student"}
                    <span className="feed-time num">{fmtTime(item.timestamp)}</span>
                  </span>
                  <span>{item.text}</span>
                  {item.who === "alina" && (
                    <span className="meta">
                      {item.follow_up ? "Follow-up: the answer left part of her question open. " : ""}
                      {item.source === "misconception" ? "Common-mistake check: for you to correct. " : ""}
                      {item.audience === "class" ? "To the class. " : ""}
                      {item.why ? `Why now: ${item.why}` : "You asked for this one."}
                      {item.delivered === false ? ` Not delivered: ${item.error}` : ""}
                    </span>
                  )}
                </div>
              ))
            )}
          </div>

          {live && practice && (
            <form
              className="composer"
              onSubmit={(e) => {
                e.preventDefault();
                speak("teacher");
              }}
            >
              <input
                type="text"
                aria-label="What the teacher says"
                placeholder="What the teacher says…"
                value={speech}
                onChange={(e) => setSpeech(e.target.value)}
              />
              <button type="submit" className="primary" disabled={!!busy || !speech.trim()}>
                Say as teacher
              </button>
              <button type="button" className="secondary" onClick={() => speak("student")} disabled={!!busy}>
                A student speaks
              </button>
            </form>
          )}

          <p className="meta">AI assistant · not a student · students&apos; words are never kept</p>
        </section>

        {live ? (
          <section className="card" aria-labelledby="h-alina-now">
            <div className="card-head">
              <h2 id="h-alina-now">{alinaName} now</h2>
            </div>
            <p className="agent-line" role="status">
              {busy === "ask"
                ? `${alinaName} is thinking of a question…`
                : meeting.notice ||
                  (decision
                    ? `${ACTION_LABELS[decision.action] || decision.action}: ${decision.reason}`
                    : "Listening and waiting for a good moment.")}
            </p>
            <div className="toolbar">
              <button className="primary" onClick={askNow} disabled={!!busy || meeting.status !== "in_call"}>
                {busy === "ask" ? "Thinking…" : "Ask now"}
              </button>
              <button className="secondary" onClick={togglePause} disabled={!!busy}>
                {meeting.paused ? `Resume ${alinaName}` : `Pause ${alinaName}`}
              </button>
              <button className="secondary" onClick={stop} disabled={!!busy}>
                {busy === "stop" ? "Leaving…" : "Leave the class"}
              </button>
            </div>
            {mistakeToggle}
            {meeting.notes && meeting.notes.warning && <p className="status-line">{meeting.notes.warning}</p>}
            {meeting.error && <div className="alert">{meeting.error}</div>}
          </section>
        ) : (
          <section className="card" aria-labelledby="h-alina-start">
            <div className="card-head">
              <h2 id="h-alina-start">{practice ? "Start a practice class" : "Send Alina to a class"}</h2>
            </div>

            {meeting && meeting.report && (
              <p className="last-class">
                Last class: {Math.round(meeting.report.duration_minutes)} min, {meeting.report.questions} question
                {meeting.report.questions === 1 ? "" : "s"}, {meeting.report.topics_covered} of{" "}
                {meeting.report.topics_total} parts of the notes covered.
              </p>
            )}
            {meeting && meeting.error && <div className="alert">{meeting.error}</div>}

            {page && (
              <>
                <div className="field">
                  <label htmlFor="alina-notes">Notes</label>
                  <select id="alina-notes" value={notesChoice} onChange={(e) => setSource(e.target.value)}>
                    {page.moodle_configured && courseId !== "local" && (
                      <option value={FROM_MOODLE}>From the Moodle course page (course {courseId})</option>
                    )}
                    {!page.moodle_configured && units.length === 0 && <option value="">Save a unit first</option>}
                    {units.map((u) => (
                      <option key={u.id} value={u.id}>
                        {u.name} ({u.num_chunks} parts)
                      </option>
                    ))}
                  </select>
                </div>
                {!practice && (
                  <div className="field">
                    <label htmlFor="alina-link">Google Meet link</label>
                    <input
                      id="alina-link"
                      type="text"
                      placeholder="https://meet.google.com/…"
                      value={meetUrl}
                      onChange={(e) => setMeetUrl(e.target.value)}
                    />
                  </div>
                )}
                <div className="field field--narrow">
                  <label htmlFor="alina-minutes">Class length</label>
                  <div className="input-suffix">
                    <input
                      id="alina-minutes"
                      type="number"
                      min={10}
                      max={300}
                      value={minutes}
                      onChange={(e) => setMinutes(e.target.value)}
                    />
                    <span aria-hidden="true">min</span>
                  </div>
                </div>
                {mistakeToggle}
                <div className="toolbar">
                  <button className="primary" onClick={start} disabled={!!busy || !!startBlocker}>
                    {busy === "start" ? "Starting…" : practice ? "Start practice class" : "Send Alina"}
                  </button>
                </div>
                {startBlocker && <p className="hint">{startBlocker}</p>}
              </>
            )}
            {!page && !error && <p className="empty">Loading the course…</p>}
          </section>
        )}
      </div>
    </>
  );
}
