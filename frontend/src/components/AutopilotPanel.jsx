import { useEffect, useState } from "react";
import { api } from "../api.js";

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
const REFRESH_MS = 60000;

function when(iso) {
  return new Date(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

function plainError(err) {
  const match = err.message.match(/"detail"\s*:\s*"((?:[^"\\]|\\.)*)"/);
  return match ? match[1].replace(/\\"/g, '"') : err.message;
}

export default function AutopilotPanel({ courseId, settings, meetUrl, onSaved }) {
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

  const classes = overview ? overview.classes.filter((c) => c.course_id === courseId).slice(0, 5) : [];

  return (
    <div className="autopilot">
      <div className="alina-head">
        <h3>Autopilot</h3>
        {overview && (
          <span className={`status-pill ${overview.enabled ? "listening" : ""}`}>
            {overview.enabled ? "On: Alina joins classes by herself" : "Off"}
          </span>
        )}
      </div>
      <p className="muted">
        Invite Alina&apos;s Google account to a class&apos;s Calendar event (put <code>[course {courseId}]</code> in its
        description), or add the class to the weekly timetable below. She asks to join a minute before it starts and
        leaves when it ends.
      </p>
      {overview && overview.calendar.error && <div className="alina-error">{overview.calendar.error}</div>}
      {overview && !overview.calendar.configured && (
        <div className="status-line">Alina&apos;s calendar isn&apos;t connected yet, so only the timetable is used.</div>
      )}

      <div className="autopilot-classes">
        {classes.length === 0 && <div className="empty-hint">No classes for Alina in the next 7 days.</div>}
        {classes.map((c) => (
          <div className="autopilot-class" key={`${c.source}-${c.start}`}>
            <strong>{when(c.start)}</strong>
            <span>{c.title}</span>
            <span className="status-line">
              {c.source === "calendar" ? "Calendar invite" : "Timetable"}
              {c.on_now ? " · on now" : ""}
              {c.attempts ? ` · joined ${c.attempts}×` : ""}
            </span>
          </div>
        ))}
      </div>

      {!editing ? (
        <button className="secondary" onClick={() => setEditing(true)}>
          {rows.length ? `Edit weekly timetable (${rows.length})` : "Add a weekly timetable"}
        </button>
      ) : (
        <div className="autopilot-editor">
          {rows.map((r, i) => (
            <div className="row" key={i}>
              <select aria-label="Day" value={r.day} onChange={(e) => change(i, "day", e.target.value)}>
                {DAYS.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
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
              <span className="status-line">min</span>
              <button className="secondary" onClick={() => setRows((prev) => prev.filter((_, j) => j !== i))}>
                Remove
              </button>
            </div>
          ))}
          <div className="row">
            <button className="secondary" onClick={() => setRows((prev) => [...prev, { day: "mon", start: "10:00", minutes: 60 }])}>
              Add a class
            </button>
            <button onClick={save} disabled={busy}>
              {busy ? "Saving…" : "Save timetable"}
            </button>
            <button className="secondary" onClick={() => { setRows(settings.timetable || []); setEditing(false); }}>
              Cancel
            </button>
          </div>
          <div className="status-line">Classes in the timetable use the Google Meet link above.</div>
        </div>
      )}
      {message && <div className="status-line">{message}</div>}
    </div>
  );
}
