import { fmtClock } from "../course.js";

const ACTION_LABELS = {
  stay_silent: "Staying silent",
  ask_question: "Asking a question",
  ask_the_class: "Asking the class",
  run_wrap_up: "Wrapping up",
};

const SOURCE_LABELS = {
  agent: "AI decision",
  guardrail: "rule check",
  fallback: "pacing rules (AI unavailable)",
};

// Trigger codes from the backend (pacing.py, session_manager.py).
const TRIGGER_LABELS = {
  silence: "After a pause",
  interval: "Time since the last question",
  manual: "You asked for it",
  wrap_up: "Wrap-up",
};

function triggerLabel(reason) {
  if (!reason) return "Asked";
  if (reason.startsWith("agent:")) return "AI decision";
  return TRIGGER_LABELS[reason] || reason;
}

// The Live class view's main block: the question the co-host suggests now.
export default function CohostPanel({
  session,
  currentTopic,
  currentQuestion,
  questionEntries,
  onForceQuestion,
  agentStatus,
  paused,
  onTogglePause,
}) {
  function handleSpeak() {
    if (!currentQuestion || !window.speechSynthesis) return;
    const utterance = new SpeechSynthesisUtterance(currentQuestion);
    window.speechSynthesis.speak(utterance);
  }

  const lastEntry = questionEntries.length ? questionEntries[questionEntries.length - 1] : null;
  const toClass = lastEntry && lastEntry.text === currentQuestion && lastEntry.audience === "class";

  const doing = !session
    ? "Starts deciding on its own once a session is running."
    : agentStatus
      ? `${ACTION_LABELS[agentStatus.action] || agentStatus.action}: ${agentStatus.reason} (${SOURCE_LABELS[agentStatus.source] || agentStatus.source})`
      : "Listening and waiting for a good moment.";

  return (
    <section className="card question-card" id="cohost-panel" aria-labelledby="h-question">
      <div className="card-head">
        <h2 id="h-question">Suggested question</h2>
        <button className="secondary small" onClick={onTogglePause} disabled={!session}>
          {paused ? "Resume co-host" : "Pause co-host"}
        </button>
      </div>

      {currentQuestion ? (
        <p className="question-text">{currentQuestion}</p>
      ) : (
        <p className="question-text question-text--empty">
          {session
            ? "No question yet. The co-host waits for a pause in what you say."
            : "Questions appear here once a session is running."}
        </p>
      )}

      <div className="question-meta">
        {currentTopic && <span className="chip">{currentTopic}</span>}
        <span className="meta">AI assistant · not a student{toClass ? " · addressed to the class" : ""}</span>
      </div>

      <div className="question-foot">
        <div className="toolbar">
          <button className="primary" onClick={handleSpeak} disabled={!currentQuestion}>
            Read question aloud
          </button>
          <button className="secondary" onClick={onForceQuestion} disabled={!session}>
            Ask now
          </button>
        </div>
        <p className="agent-line" role="status">
          {doing}
        </p>
      </div>
    </section>
  );
}

// Every question this session, newest first, with why it was asked.
export function QuestionLog({ entries }) {
  const newestFirst = [...entries].reverse();
  return (
    <section className="card" aria-labelledby="h-qlog">
      <div className="card-head">
        <h2 id="h-qlog">Questions this session</h2>
        <span className="count num">{entries.length}</span>
      </div>
      {entries.length === 0 ? (
        <p className="empty">None yet. Each question the co-host asks is kept here with its reason.</p>
      ) : (
        <ol className="feed-list">
          {newestFirst.map((q, i) => (
            <li key={entries.length - i}>
              <span className="feed-time num">{fmtClock(q.timestamp)}</span>
              <div className="feed-body">
                <p>{q.text}</p>
                <p className="meta">
                  {triggerLabel(q.reason)}
                  {q.audience === "class" ? " · to the class" : ""}
                </p>
                {q.why && <p className="meta">Why: {q.why}</p>}
              </div>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
