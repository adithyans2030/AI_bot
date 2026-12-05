// The pre-session "Start" card: which unit, how long, start. Once a session
// is running, the class clock (ClassClock.jsx) takes its place and Wrap up /
// End session sit in the view's title row.
export default function SessionPanel({
  units,
  selectedUnitId,
  setSelectedUnitId,
  statusText,
  onStart,
  classMinutes,
  setClassMinutes,
  onAddUnits,
}) {
  const noUnits = units.length === 0;

  return (
    <section className="card start-card" id="session-panel" aria-labelledby="h-start">
      <div className="card-head">
        <h2 id="h-start">Start a session</h2>
        <button className="link" onClick={onAddUnits}>
          {noUnits ? "Add unit material" : "Manage units"}
        </button>
      </div>

      <div className="start-row">
        <div className="field">
          <label htmlFor="session-unit">Unit</label>
          <select
            id="session-unit"
            value={selectedUnitId}
            onChange={(e) => setSelectedUnitId(e.target.value)}
            disabled={noUnits}
          >
            {noUnits && <option value="">No units saved yet</option>}
            {units.map((u) => (
              <option key={u.id} value={u.id}>
                {u.name} ({u.num_chunks} parts)
              </option>
            ))}
          </select>
        </div>
        <div className="field field--narrow">
          <label htmlFor="class-minutes">Class length</label>
          <div className="input-suffix">
            <input
              id="class-minutes"
              type="number"
              min={10}
              max={300}
              value={classMinutes}
              onChange={(e) => setClassMinutes(e.target.value)}
            />
            <span aria-hidden="true">min</span>
          </div>
        </div>
        <button className="primary" onClick={onStart} disabled={!selectedUnitId}>
          Start session
        </button>
      </div>

      <p className="hint">
        {noUnits
          ? "Save a unit's notes first: the co-host asks its questions from them."
          : "The co-host uses the class length to know when it may wrap up."}
      </p>
      {statusText && statusText !== "No session running." && (
        <p className="status-line" role="status">
          {statusText}
        </p>
      )}
    </section>
  );
}
