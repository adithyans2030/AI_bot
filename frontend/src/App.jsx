import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { TICK_POLL_MS } from "./config.js";
import AlinaPanel from "./components/AlinaPanel.jsx";
import SchedulePage from "./components/SchedulePage.jsx";
import UnitPanel from "./components/UnitPanel.jsx";
import SessionPanel from "./components/SessionPanel.jsx";
import ClassClock from "./components/ClassClock.jsx";
import TranscriptPanel from "./components/TranscriptPanel.jsx";
import CohostPanel, { QuestionLog } from "./components/CohostPanel.jsx";
import NotesPanel from "./components/NotesPanel.jsx";
import ReportPanel from "./components/ReportPanel.jsx";
import { IconClass, IconMeet, IconSchedule, IconUnits } from "./components/Icons.jsx";

// The workspace is four views behind one sidebar. Every view stays mounted
// and is only hidden when another is open: the transcript keeps the mic and
// screen share running, and Alina keeps polling her meeting, while the
// teacher looks at another view.
const VIEWS = [
  { id: "class", label: "Live class", short: "Class", Icon: IconClass },
  { id: "alina", label: "Alina in Meet", short: "Alina", Icon: IconMeet },
  { id: "schedule", label: "Schedule", short: "Schedule", Icon: IconSchedule },
  { id: "units", label: "Units", short: "Units", Icon: IconUnits },
];

function viewFromHash() {
  const id = window.location.hash.replace(/^#/, "");
  return VIEWS.some((v) => v.id === id) ? id : "class";
}

export default function App() {
  // {auth_required, authenticated, name, course_title} from /auth/me; null while loading.
  const [auth, setAuth] = useState(null);
  const [units, setUnits] = useState([]);
  const [selectedUnitId, setSelectedUnitId] = useState("");
  const [view, setView] = useState(viewFromHash);

  // {sessionId, unitId, unitName, startedAt, aiLabel, classMinutes}
  const [session, setSession] = useState(null);
  const [sessionStatus, setSessionStatus] = useState("No session running.");

  const [transcriptEntries, setTranscriptEntries] = useState([]);
  const [questionEntries, setQuestionEntries] = useState([]);
  const [notesEntries, setNotesEntries] = useState([]);
  const [currentTopic, setCurrentTopic] = useState("");
  const [currentQuestion, setCurrentQuestion] = useState("");
  const [report, setReport] = useState(null);

  const [wrapUpResult, setWrapUpResult] = useState(null);
  const [wrapUpPending, setWrapUpPending] = useState(false);

  // AI controller: planned class length, the teacher's pause switch, and
  // the latest decision ({action, reason, source}) shown for transparency.
  const [classMinutes, setClassMinutes] = useState(60);
  const [paused, setPaused] = useState(false);
  const [agentStatus, setAgentStatus] = useState(null);

  // Alina's state, reported up for the sidebar, and a counter that tells
  // Alina to re-read the course page after the schedule saves a Meet link.
  const [alinaLive, setAlinaLive] = useState(false);
  const [coursePageVersion, setCoursePageVersion] = useState(0);

  // Purely a display clock for the class clock — doesn't touch
  // session/report state or the backend.
  const [nowTick, setNowTick] = useState(() => Date.now() / 1000);

  // A real local LLM call routinely takes longer than TICK_POLL_MS, so the
  // 5s poll can easily fire again before the previous tick() request has
  // even resolved. The backend now guards against this too (a per-session
  // lock), but skipping here avoids piling up redundant in-flight requests
  // at the source.
  const tickInFlightRef = useRef(false);

  async function reloadUnits() {
    setUnits(await api.listUnits());
  }

  useEffect(() => {
    (async () => {
      let me;
      try {
        me = await api.me();
      } catch (err) {
        me = { auth_required: false, authenticated: false };
        setSessionStatus(`Could not reach the server: ${err.message}`);
      }
      setAuth(me);
      if (me.auth_required && !me.authenticated) return;
      try {
        await reloadUnits();
      } catch (err) {
        setSessionStatus(`Could not load units: ${err.message}`);
      }
    })();
  }, []);

  useEffect(() => {
    document.title = "MimeBot | Session workspace";
  }, []);

  useEffect(() => {
    const onHash = () => setView(viewFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // Pick the first saved unit for the live class if none is picked yet, so
  // "Start session" works without an extra step.
  useEffect(() => {
    if (!selectedUnitId && units.length) setSelectedUnitId(units[0].id);
  }, [units, selectedUnitId]);

  // Pacing-gate poll: only fires a question when the backend's pacing gate
  // (silence / max-interval trigger) actually allows it.
  useEffect(() => {
    if (!session) return undefined;
    const timer = setInterval(() => tick(false), TICK_POLL_MS);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session]);

  useEffect(() => {
    if (!session) return undefined;
    const timer = setInterval(() => setNowTick(Date.now() / 1000), 1000);
    return () => clearInterval(timer);
  }, [session]);

  function openView(id) {
    setView(id);
    window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#${id}`);
    window.scrollTo(0, 0);
  }

  async function startSession() {
    if (!selectedUnitId) {
      setSessionStatus("Save or select a unit first.");
      return;
    }
    try {
      const minutes = Number(classMinutes);
      const valid = minutes >= 10 && minutes <= 300;
      const s = await api.startSession(selectedUnitId, valid ? minutes : undefined);
      setSession({
        sessionId: s.session_id,
        unitId: selectedUnitId,
        unitName: s.unit_name,
        startedAt: s.started_at,
        aiLabel: s.ai_label,
        // The response doesn't echo the length; keep the one we asked for.
        classMinutes: valid ? minutes : null,
      });
      setNowTick(Date.now() / 1000);
      setSessionStatus(`Session running — unit "${s.unit_name}". ${s.ai_label}.`);
      setTranscriptEntries([]);
      setQuestionEntries([]);
      setNotesEntries([]);
      setCurrentTopic("");
      setCurrentQuestion("");
      setReport(null);
      setWrapUpResult(null);
      setPaused(false);
      setAgentStatus(null);
    } catch (err) {
      setSessionStatus(`Error starting session: ${err.message}`);
    }
  }

  async function endSession() {
    if (!session) return;
    try {
      const finalReport = await api.endSession(session.sessionId);
      setReport(finalReport);
      setSessionStatus("Session ended.");
      setSession(null);
    } catch (err) {
      setSessionStatus(`Error ending session: ${err.message}`);
    }
  }

  async function sendTranscriptChunk(text) {
    if (!session || !text.trim()) return;
    const timestamp = Date.now() / 1000;
    setTranscriptEntries((prev) => [...prev, { timestamp, text }]);
    try {
      await api.postTranscript(session.sessionId, text, timestamp);
    } catch (err) {
      setTranscriptEntries((prev) => [
        ...prev,
        { timestamp, text: `[error sending to backend: ${err.message}]` },
      ]);
    }
  }

  async function tick(force) {
    if (!session || tickInFlightRef.current) return;
    tickInFlightRef.current = true;
    try {
      const result = await api.tick(session.sessionId, force);
      if (result.agent) setAgentStatus(result.agent);
      if (result.triggered) {
        setCurrentQuestion(result.question);
        if (result.topic_chunks && result.topic_chunks.length > 0) {
          setCurrentTopic(result.topic_chunks.map((c) => c.preview).join(" | "));
        }
        setQuestionEntries((prev) => [
          ...prev,
          {
            timestamp: result.timestamp,
            text: result.question,
            reason: result.reason,
            audience: result.audience,
            why: result.agent ? result.agent.reason : null,
          },
        ]);
      } else if (force && result.message) {
        setSessionStatus(result.message);
      }
    } catch (err) {
      setSessionStatus(`Tick error: ${err.message}`);
    } finally {
      tickInFlightRef.current = false;
    }
  }

  async function togglePause() {
    if (!session) return;
    try {
      const res = await api.setPaused(session.sessionId, !paused);
      setPaused(res.paused);
      setAgentStatus(
        res.paused
          ? { action: "stay_silent", reason: "Paused by the teacher.", source: "guardrail" }
          : null
      );
    } catch (err) {
      setSessionStatus(`Pause error: ${err.message}`);
    }
  }

  async function addNote(text) {
    if (!session) return;
    try {
      const res = await api.addNote(session.sessionId, text);
      setNotesEntries((prev) => [...prev, { timestamp: res.timestamp, text }]);
    } catch (err) {
      setSessionStatus(`Note error: ${err.message}`);
    }
  }

  async function handleWrapUp() {
    if (!session) return;
    setWrapUpPending(true);
    try {
      const result = await api.wrapUp(session.sessionId);
      setWrapUpResult(result);
      if (result.generated) {
        // Reuse the exact same questionEntries shape/rendering tick()
        // already uses — "reason" already supports arbitrary trigger
        // labels, so a wrap-up question just becomes another one.
        setQuestionEntries((prev) => [
          ...prev,
          ...result.questions.map((q) => ({ timestamp: q.timestamp, text: q.question, reason: "wrap_up" })),
        ]);
        const last = result.questions[result.questions.length - 1];
        setCurrentQuestion(last.question);
      }
    } catch (err) {
      setSessionStatus(`Wrap-up error: ${err.message}`);
    } finally {
      setWrapUpPending(false);
    }
  }

  const courseTitle = (auth && auth.course_title) || "Local course";

  if (auth && auth.auth_required && !auth.authenticated) {
    return (
      <div className="app-shell app-shell--gate">
        <section className="card gate-card">
          <div className="brand">
            <img className="brand-crest" src="/christ-university-logo.png" alt="" />
            <div>
              <div className="brand-name">MimeBot</div>
              <div className="brand-org">CHRIST University</div>
            </div>
          </div>
          <h1>Open AI Co-host from Moodle</h1>
          <p className="muted">
            AI Co-host signs you in through your Moodle course. Go to your course, open the AI Co-host
            activity, and it will open here, signed in. If you just did that, your sign-in may have
            expired. Open it from Moodle again.
          </p>
        </section>
      </div>
    );
  }

  const liveFlags = { class: !!session, alina: alinaLive };

  return (
    <div className="app-shell">
      <aside className="sidebar" aria-label="Workspace">
        <div className="brand">
          <img className="brand-crest" src="/christ-university-logo.png" alt="CHRIST University crest" />
          <div>
            <div className="brand-name">MimeBot</div>
            <div className="brand-org">CHRIST University</div>
          </div>
        </div>

        <div className="scope" title="The Moodle course this workspace belongs to">
          <span className="scope-label">Course</span>
          <span className="scope-name">{courseTitle}</span>
        </div>

        <nav className="nav" aria-label="Views">
          {VIEWS.map(({ id, label, short, Icon }) => (
            <a
              key={id}
              href={`#${id}`}
              className={`nav-item${view === id ? " is-active" : ""}`}
              aria-current={view === id ? "page" : undefined}
              onClick={(e) => {
                e.preventDefault();
                openView(id);
              }}
            >
              <Icon />
              <span className="nav-label">{label}</span>
              <span className="nav-short">{short}</span>
              {liveFlags[id] && <span className="nav-live" title="Running now" aria-label="running now" />}
            </a>
          ))}
        </nav>

        <div className="sidebar-foot">
          {auth && auth.authenticated && (
            <div className="user-row">
              <span className="avatar" aria-hidden="true">
                {(auth.name || "?").trim().charAt(0).toUpperCase()}
              </span>
              <span className="user-name">{auth.name}</span>
            </div>
          )}
          <p
            className="ai-note"
            title="This is a clearly labeled AI assistant. It is never disguised as a student and never used to fake attendance."
          >
            AI assistant · not a student
          </p>
        </div>
      </aside>

      <div className="canvas">
        {/* --- Live class --- */}
        <main className="view" hidden={view !== "class"} aria-labelledby="h-class">
          <header className="view-head">
            <div>
              <h1 id="h-class">Live class</h1>
              <p className="view-sub">
                {session
                  ? `${session.unitName} · started ${new Date(session.startedAt * 1000).toLocaleTimeString([], {
                      hour: "2-digit",
                      minute: "2-digit",
                    })}`
                  : "The co-host listens through this browser and suggests questions when you pause."}
              </p>
            </div>
            {session && (
              <div className="view-actions">
                <button className="secondary" onClick={handleWrapUp} disabled={wrapUpPending}>
                  {wrapUpPending ? "Checking coverage…" : "Wrap up unit"}
                </button>
                <button className="secondary" onClick={endSession}>
                  End session
                </button>
              </div>
            )}
          </header>

          {session ? (
            <ClassClock
              session={session}
              now={nowTick}
              paused={paused}
              questionCount={questionEntries.length}
              statusText={sessionStatus}
              wrapUpResult={wrapUpResult}
            />
          ) : (
            <SessionPanel
              units={units}
              selectedUnitId={selectedUnitId}
              setSelectedUnitId={setSelectedUnitId}
              statusText={sessionStatus}
              onStart={startSession}
              classMinutes={classMinutes}
              setClassMinutes={setClassMinutes}
              onAddUnits={() => openView("units")}
            />
          )}

          {!session && report && <ReportPanel report={report} />}

          {/* After a session the report replaces the workspace; it stays
              mounted (hidden) so the transcript's mic cleanup still runs. */}
          <div className="grid-main grid-main--stretch" hidden={!session && !!report}>
            <div className="stack">
              <CohostPanel
                session={session}
                currentTopic={currentTopic}
                currentQuestion={currentQuestion}
                questionEntries={questionEntries}
                onForceQuestion={() => tick(true)}
                agentStatus={agentStatus}
                paused={paused}
                onTogglePause={togglePause}
              />
              <TranscriptPanel session={session} entries={transcriptEntries} onSendChunk={sendTranscriptChunk} />
            </div>
            <div className="stack stack--pinned">
              <QuestionLog entries={questionEntries} />
              <NotesPanel session={session} entries={notesEntries} onAddNote={addNote} />
            </div>
          </div>
        </main>

        {/* --- Alina in Google Meet --- */}
        <div className="view" hidden={view !== "alina"}>
          <AlinaPanel
            auth={auth}
            units={units}
            selectedUnitId={selectedUnitId}
            browserSessionRunning={!!session}
            onLiveChange={setAlinaLive}
            refreshKey={coursePageVersion}
          />
        </div>

        {/* --- Schedule (autopilot) --- */}
        <div className="view" hidden={view !== "schedule"}>
          <SchedulePage auth={auth} onSaved={() => setCoursePageVersion((v) => v + 1)} />
        </div>

        {/* --- Units --- */}
        <div className="view" hidden={view !== "units"}>
          <UnitPanel
            units={units}
            selectedUnitId={selectedUnitId}
            setSelectedUnitId={setSelectedUnitId}
            reloadUnits={reloadUnits}
          />
        </div>
      </div>
    </div>
  );
}
