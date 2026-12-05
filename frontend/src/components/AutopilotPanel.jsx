import { useEffect, useState } from "react";
import { api } from "../api.js";
import { plainError } from "../course.js";

// Alina's autopilot: the classes she joins by herself (from invites to her
// Google Calendar, and from this course's weekly timetable), and the
// timetable editor.

const DAYS = [
  ["mon", "Monday"],
  ["tue", "Tuesday"],
  ["wed", "Wednesday"],
  ["thu", "Thursday"],
  ["fri", "Friday"],
  ["sat", "Saturday"],
  ["sun", "Sunday"],
];
const DAY_NAMES = Object.fromEntries(DAYS);
const REFRESH_MS = 60000;

function dayOf(iso) {
  return new Date(iso).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
}

function timeOf(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export default function AutopilotPanel({ courseId, settings, meetUrl, setMeetUrl, onSaved }) {
  const [overview, setOverview] = useState(null);
  const [rows, setRows] = useState(settings.timetable || []);
  const [editing, setEditing] = useState(false);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    try {
      setOverview(await api.autopilot());
    } catch (err) {
      setMessage(`Could not load the autopilot: ${plainError(err)}`);
    }
  }

  useEffect(() => {
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => clearInterval(timer);
  }, [courseId]);

  useEffect(() => setRows(settings.timetable || []), [settings.timetable]);

  const change = (i, field, value) => setRows((prev) => prev.map((r, j) => (j === i ? { ...r, [field]: value } : r)));

  async function save() {
    setBusy(true);
    setMessage("");
    try {
      const link = (meetUrl || "").trim();
      await api.saveCourseSettings(courseId, {
        ...(link ? { meet_url: link } : {}),
        timetable: rows.map((r) => ({ ...r, minutes: Number(r.minutes) || 60 })),
      });
      setEditing(false);
      setMessage("Timetable saved.");
      await onSaved();
      await load();
    } catch (err) {
      setMessage(plainError(err));
    } finally {
      setBusy(false);
    }
  }

  function cancel() {
    setRows(settings.timetable || []);
    setMeetUrl(settings.meet_url || "");
    setEditing(false);
  }

  const classes = overview ? overview.classes.filter((c) => c.course_id === courseId).slice(0, 6) : [];
  const saved = settings.timetable || [];

  return (
    <>
      <header className="view-head">
        <div>
          <h1>Schedule</h1>
          <p className="view-sub">
            The classes Alina joins by herself. She asks to join a minute before each starts and leaves when it ends.
          </p>
        </div>
        <div className="view-actions">
          {overview && (
            <span className={`status-pill${overview.enabled ? " is-live" : ""}`}>
              {overview.enabled && <span className="state-dot" aria-hidden="true" />}
              {overview.enabled ? "Autopilot on" : "Autopilot off"}
            </span>
          )}
        </div>
      </header>

      <div className="grid-main">
        <section className="card" aria-labelledby="h-upcoming">
          <div className="card-head">
            <h2 id="h-upcoming">Next 7 days</h2>
            <span className="meta">{overview ? `${classes.length} class${classes.length === 1 ? "" : "es"}` : ""}</span>
          </div>

          {overview && overview.calendar.error && <div className="alert">{overview.calendar.error}</div>}

          {classes.length === 0 ? (
            <p className="empty">
              {overview ? "No classes for Alina in the next 7 days." : "Loading the schedule…"}
            </p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Day</th>
                  <th scope="col">Time</th>
                  <th scope="col">Class</th>
                  <th scope="col">From</th>
                </tr>
              </thead>
              <tbody>
                {classes.map((c) => (
                  <tr key={`${c.source}-${c.start}`}>
                    <td className="cell-name">{dayOf(c.start)}</td>
                    <td className="num-left">{timeOf(c.start)}</td>
                    <td>
                      {c.title}
                      {c.on_now && <span className="chip chip--live">On now</span>}
                    </td>
                    <td className="meta">
                      {c.source === "calendar" ? "Calendar invite" : "Timetable"}
                      {c.attempts ? ` · joined ${c.attempts}×` : ""}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          <p className="hint">
            {overview && !overview.calendar.configured
              ? "Alina's calendar isn't connected yet, so only the weekly timetable is used. "
              : ""}
            To add a one-off class, invite Alina&apos;s Google account to its Calendar event and put{" "}
            <code>[course {courseId}]</code> in the event description.
          </p>
        </section>

        <section className="card" aria-labelledby="h-timetable">
          <div className="card-head">
            <h2 id="h-timetable">Weekly timetable</h2>
            {!editing && (
              <button className="secondary small" onClick={() => setEditing(true)}>
                {saved.length ? "Edit" : "Add classes"}
              </button>
            )}
          </div>

          {!editing ? (
            <>
              {saved.length === 0 ? (
                <p className="empty">No weekly classes yet.</p>
              ) : (
                <ul className="kv-list">
                  {saved.map((r, i) => (
                    <li key={i}>
                      <span>{DAY_NAMES[r.day] || r.day}</span>
                      <span className="num">
                        {r.start} · {r.minutes} min
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              <dl className="kv">
                <dt>Meet link</dt>
                <dd>{settings.meet_url && settings.meet_url !== "https://meet.google.com/aaa-bbbb-ccc" ? settings.meet_url : "Not set"}</dd>
              </dl>
            </>
          ) : (
            <div className="autopilot-editor">
              <div className="field">
                <label htmlFor="schedule-link">Google Meet link for these classes</label>
                <input
                  id="schedule-link"
                  type="text"
                  placeholder="https://meet.google.com/…"
                  value={meetUrl}
                  onChange={(e) => setMeetUrl(e.target.value)}
                />
              </div>
              {rows.length > 0 && (
                <div className="tt-row tt-row--head" aria-hidden="true">
                  <span>Day</span>
                  <span>Starts</span>
                  <span>Min</span>
                  <span />
                </div>
              )}
              {rows.map((r, i) => (
                <div className="tt-row" key={i}>
                  <select aria-label="Day" value={r.day} onChange={(e) => change(i, "day", e.target.value)}>
                    {DAYS.map(([value, label]) => (
                      <option key={value} value={value}>
                        {label.slice(0, 3)}
                      </option>
                    ))}
                  </select>
                  <input aria-label="Starts at" type="time" value={r.start} onChange={(e) => change(i, "start", e.target.value)} />
                  <input
                    aria-label="Minutes"
                    type="number"
                    min={10}
                    max={300}
                    value={r.minutes}
                    onChange={(e) => change(i, "minutes", e.target.value)}
                  />
                  <button
                    className="link link--danger"
                    aria-label={`Remove ${DAY_NAMES[r.day] || r.day} ${r.start}`}
                    onClick={() => setRows((prev) => prev.filter((_, j) => j !== i))}
                  >
                    Remove
                  </button>
                </div>
              ))}
              <button
                className="link"
                onClick={() => setRows((prev) => [...prev, { day: "mon", start: "10:00", minutes: 60 }])}
              >
                + Add a class
              </button>
              <div className="toolbar">
                <button className="primary" onClick={save} disabled={busy}>
                  {busy ? "Saving…" : "Save timetable"}
                </button>
                <button className="secondary" onClick={cancel}>
                  Cancel
                </button>
              </div>
            </div>
          )}
          {message && (
            <p className="status-line" role="status">
              {message}
            </p>
          )}
        </section>
      </div>
    </>
  );
}
