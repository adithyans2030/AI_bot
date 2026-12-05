import { useState } from "react";
import { fmtClock } from "../course.js";
import { IconChevron } from "./Icons.jsx";

export default function NotesPanel({ session, entries, onAddNote }) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(true);

  function handleAdd() {
    const trimmed = text.trim();
    if (!trimmed) return;
    onAddNote(trimmed);
    setText("");
  }

  return (
    <section className="card" id="notes-panel">
      <button className="card-head collapsible" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <h2>
          Teacher notes <span className="h-aside">optional</span>
        </h2>
        <span className="chevron">
          <IconChevron />
        </span>
      </button>

      {open && (
        <>
          <div className="composer">
            <label htmlFor="note-input" className="visually-hidden">
              Add a note
            </label>
            <textarea
              id="note-input"
              rows={2}
              placeholder="What was answered, what to revisit…"
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
            <button className="secondary" onClick={handleAdd} disabled={!session}>
              Add
            </button>
          </div>
          {entries.length === 0 ? (
            <p className="empty">No notes yet. They go into the session report.</p>
          ) : (
            <ol className="feed-list">
              {entries.map((n, i) => (
                <li key={i}>
                  <span className="feed-time num">{fmtClock(n.timestamp)}</span>
                  <div className="feed-body">
                    <p>{n.text}</p>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </>
      )}
    </section>
  );
}
