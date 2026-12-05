import { WRAP_UP_WINDOW_MINUTES } from "../config.js";

// The class clock: a track as long as the planned class, filled to the time
// elapsed, with the last WRAP_UP_WINDOW_MINUTES marked — the stretch in which
// the backend lets the co-host wrap up. Everything on it comes from the
// session itself (its start time and the class length the teacher set).

function mmss(totalSeconds) {
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600);
  const mm = String(Math.floor((s % 3600) / 60)).padStart(h ? 2 : 1, "0");
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

export default function ClassClock({ session, now, paused, questionCount, statusText, wrapUpResult }) {
  const elapsed = Math.max(0, now - session.startedAt);
  const planned = session.classMinutes; // null when the backend default applies
  const elapsedMin = elapsed / 60;
  const ratio = planned ? Math.min(1, elapsedMin / planned) : 0;
  const wrapFrom = planned ? Math.max(0, planned - WRAP_UP_WINDOW_MINUTES) : 0;
  const over = planned ? Math.floor(elapsedMin - planned) : 0;
  const inWrapWindow = planned && elapsedMin >= wrapFrom;

  let clockNote = "Class length set by the server";
  if (planned) {
    if (over >= 1) clockNote = `${over} min past the planned end`;
    else if (inWrapWindow) clockNote = "In the wrap-up window";
    else clockNote = `Wrap-up opens in ${Math.ceil(wrapFrom - elapsedMin)} min`;
  }

  return (
    <section className="card clock" aria-label="Class clock">
      <div className="clock-top">
        <div className="clock-figure">
          <span className="clock-elapsed num">{mmss(elapsed)}</span>
          <span className="clock-of">{planned ? `of ${planned} min` : "elapsed"}</span>
        </div>
        <dl className="clock-facts">
          <div>
            <dt>Co-host</dt>
            <dd>
              <span className={`state-dot${paused ? " is-paused" : ""}`} aria-hidden="true" />
              {paused ? "Paused" : "Listening"}
            </dd>
          </div>
          <div>
            <dt>Questions asked</dt>
            <dd className="num">{questionCount}</dd>
          </div>
          <div>
            <dt>Wrap-up</dt>
            <dd className={over >= 1 ? "is-negative" : undefined}>{clockNote}</dd>
          </div>
        </dl>
      </div>

      {planned && (
        <div className="clock-bar">
          <div
            className="clock-track"
            role="progressbar"
            aria-label="Class time used"
            aria-valuemin={0}
            aria-valuemax={planned}
            aria-valuenow={Math.min(planned, Math.round(elapsedMin))}
            aria-valuetext={`${Math.round(elapsedMin)} of ${planned} minutes`}
          >
            <div
              className="clock-wrap"
              style={{ left: `${(wrapFrom / planned) * 100}%`, width: `${(Math.min(WRAP_UP_WINDOW_MINUTES, planned) / planned) * 100}%` }}
            />
            <div className="clock-fill" style={{ width: `${ratio * 100}%` }} />
          </div>
          <div className="clock-scale" aria-hidden="true">
            <span>0 min</span>
            <span>Wrap-up from {wrapFrom} min</span>
          </div>
        </div>
      )}

      <div className="clock-status">
        <span className="status-line" role="status">
          {statusText}
        </span>
        {wrapUpResult && (
          <span className="status-line" role="status">
            {wrapUpResult.generated
              ? `Generated ${wrapUpResult.questions.length} wrap-up question(s) — ${Math.round(wrapUpResult.coverage_ratio * 100)}% of the unit now covered.`
              : wrapUpResult.message}
          </span>
        )}
      </div>
    </section>
  );
}
