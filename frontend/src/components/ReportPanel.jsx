// The report of the session that just ended. Shown at the top of the Live
// class view until the next session starts.
export default function ReportPanel({ report }) {
  if (!report) return null;

  const total = report.topics_total || 0;
  const covered = report.topics_covered || 0;
  const share = total ? covered / total : 0;

  return (
    <section className="card report" id="report-panel" aria-labelledby="h-report">
      <div className="card-head">
        <h2 id="h-report">Session report</h2>
        <span className="meta">{report.ai_label} · one clearly labelled AI assistant · no attendance recorded</span>
      </div>

      <div className="report-grid">
        <div className="report-summary">
          <div className="coverage">
            <div className="coverage-figure">
              <span className="num">{covered}</span>
              <span className="coverage-of"> of {total} unit topics touched</span>
            </div>
            <div
              className="bar"
              role="progressbar"
              aria-label="Unit coverage"
              aria-valuemin={0}
              aria-valuemax={total}
              aria-valuenow={covered}
            >
              <div className="bar-fill" style={{ width: `${share * 100}%` }} />
            </div>
          </div>
          <dl className="kv">
            <dt>Unit</dt>
            <dd>{report.unit_name}</dd>
            <dt>Start</dt>
            <dd className="num">{report.started_at_iso}</dd>
            <dt>End</dt>
            <dd className="num">{report.ended_at_iso}</dd>
            <dt>Duration</dt>
            <dd className="num">{report.duration_minutes} min</dd>
          </dl>
        </div>

        <div className="report-body">
          <h3>
            Questions asked by the AI co-host <span className="count num">{report.questions.length}</span>
          </h3>
          <ul>
            {report.questions.length ? (
              report.questions.map((q, i) => (
                <li key={i}>
                  <span className="feed-time num">{q.timestamp_iso}</span> {q.question}{" "}
                  <span className="meta">
                    ({q.trigger_reason}
                    {q.wrap_up ? ", wrap-up" : ""}
                    {q.audience === "class" ? ", to the class" : ""})
                  </span>
                  {q.agent_reason && <p className="meta">Why the AI asked: {q.agent_reason}</p>}
                </li>
              ))
            ) : (
              <li className="meta">No questions were generated this session.</li>
            )}
          </ul>

          <h3>
            Topics matched <span className="count num">{report.topic_match_count}</span>
          </h3>
          <ul>
            {report.topics_covered_preview.length ? (
              report.topics_covered_preview.map((t, i) => <li key={i}>{t}</li>)
            ) : (
              <li className="meta">No topic matches recorded.</li>
            )}
          </ul>

          {report.ai_decisions && report.ai_decisions.consulted > 0 && (
            <>
              <h3>AI controller decisions</h3>
              <ul>
                <li>
                  Consulted {report.ai_decisions.consulted} times (
                  {Object.entries(report.ai_decisions.by_action)
                    .map(([action, n]) => `${action}: ${n}`)
                    .join(", ")}
                  )
                </li>
                <li>
                  Fallbacks to the pacing rules: {report.ai_decisions.fallbacks}; vetoed by code checks:{" "}
                  {report.ai_decisions.vetoed}; questions dropped as off-topic: {report.ai_decisions.rejected_off_topic}
                </li>
              </ul>
            </>
          )}

          <h3>
            Teacher notes <span className="count num">{report.teacher_notes.length}</span>
          </h3>
          <ul>
            {report.teacher_notes.length ? (
              report.teacher_notes.map((n, i) => (
                <li key={i}>
                  <span className="feed-time num">{n.timestamp_iso}</span> {n.text}
                </li>
              ))
            ) : (
              <li className="meta">None added.</li>
            )}
          </ul>
        </div>
      </div>
    </section>
  );
}
