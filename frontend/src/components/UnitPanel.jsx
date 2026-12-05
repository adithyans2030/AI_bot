import { useState } from "react";
import { api } from "../api.js";

// The Units view: the notes the co-host and Alina ask their questions from.
export default function UnitPanel({ units, selectedUnitId, setSelectedUnitId, reloadUnits }) {
  const [name, setName] = useState("");
  const [text, setText] = useState("");
  const [status, setStatus] = useState("");
  const [saving, setSaving] = useState(false);

  async function handleSave() {
    if (!name.trim() || !text.trim()) {
      setStatus("Enter both a unit name and some notes.");
      return;
    }
    setSaving(true);
    setStatus("Chunking + embedding...");
    try {
      const unit = await api.createUnit(name.trim(), text.trim());
      setStatus(`Saved "${unit.name}" — ${unit.num_chunks} chunks.`);
      setName("");
      setText("");
      await reloadUnits();
      setSelectedUnitId(unit.id);
    } catch (err) {
      setStatus(`Error: ${err.message}`);
    } finally {
      setSaving(false);
    }
  }

  const totalParts = units.reduce((sum, u) => sum + (u.num_chunks || 0), 0);

  return (
    <>
      <header className="view-head">
        <div>
          <h1>Units</h1>
          <p className="view-sub">
            The notes the co-host and Alina ask from.{" "}
            {units.length === 1 ? "1 unit" : `${units.length} units`} saved, {totalParts} parts in all.
          </p>
        </div>
        <div className="view-actions">
          <button className="secondary" onClick={reloadUnits}>
            Refresh
          </button>
        </div>
      </header>

      <div className="grid-main">
        <section className="card" id="unit-panel" aria-labelledby="h-saved-units">
          <div className="card-head">
            <h2 id="h-saved-units">Saved units</h2>
            <span className="meta">Pick the one for the live class</span>
          </div>
          {units.length === 0 ? (
            <p className="empty">No units saved yet. Add the first one with its notes.</p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Unit</th>
                  <th scope="col" className="num">
                    Parts
                  </th>
                  <th scope="col">
                    <span className="visually-hidden">Live class</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {units.map((u) => {
                  const inUse = u.id === selectedUnitId;
                  return (
                    <tr key={u.id} className={inUse ? "is-selected" : undefined}>
                      <td className="cell-name">{u.name}</td>
                      <td className="num">{u.num_chunks}</td>
                      <td className="cell-action">
                        {inUse ? (
                          <span className="chip chip--ink">For live class</span>
                        ) : (
                          <button className="link" onClick={() => setSelectedUnitId(u.id)}>
                            Use for live class
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </section>

        <section className="card" aria-labelledby="h-add-unit">
          <div className="card-head">
            <h2 id="h-add-unit">Add unit material</h2>
          </div>
          <div className="field">
            <label htmlFor="unit-name">Unit name</label>
            <input
              id="unit-name"
              type="text"
              placeholder="e.g. Unit 3 — Binary Search Trees"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="unit-notes">Notes or past questions</label>
            <textarea
              id="unit-notes"
              rows={9}
              placeholder="Paste the unit's notes as plain text…"
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
          </div>
          <div className="toolbar">
            <button className="primary" onClick={handleSave} disabled={saving}>
              {saving ? "Saving…" : "Save unit"}
            </button>
            {status && (
              <span className="status-line" role="status">
                {status}
              </span>
            )}
          </div>
        </section>
      </div>
    </>
  );
}
