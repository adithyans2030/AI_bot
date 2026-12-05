import { useEffect, useState } from "react";
import { api } from "../api.js";
import { courseIdFor, plainError } from "../course.js";
import AutopilotPanel from "./AutopilotPanel.jsx";

const PRACTICE_LINK = "https://meet.google.com/aaa-bbbb-ccc";

// The Schedule view: the classes Alina joins by herself. Reads the course
// page for its settings (timetable, Meet link) and hands them to the
// autopilot panel.
export default function SchedulePage({ auth, onSaved }) {
  const courseId = courseIdFor(auth);
  const [page, setPage] = useState(null);
  const [meetUrl, setMeetUrl] = useState("");
  const [error, setError] = useState("");

  async function loadPage() {
    try {
      const data = await api.coursePage(courseId);
      setPage(data);
      setError("");
      const link = data.settings.meet_url;
      setMeetUrl(link && link !== PRACTICE_LINK ? link : "");
    } catch (err) {
      setError(`Could not reach the server: ${plainError(err)}`);
    }
  }

  useEffect(() => {
    if (auth) loadPage();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth, courseId]);

  const practice = page && page.meeting_bot_provider === "simulated";

  if (error && !page) {
    return (
      <>
        <header className="view-head">
          <div>
            <h1>Schedule</h1>
          </div>
        </header>
        <div className="alert" role="alert">
          <span>{error}</span>
          <button className="secondary small" onClick={loadPage}>
            Try again
          </button>
        </div>
      </>
    );
  }

  if (!page) {
    return (
      <header className="view-head">
        <div>
          <h1>Schedule</h1>
          <p className="view-sub">Loading the course…</p>
        </div>
      </header>
    );
  }

  if (practice) {
    return (
      <>
        <header className="view-head">
          <div>
            <h1>Schedule</h1>
            <p className="view-sub">The classes Alina joins by herself.</p>
          </div>
        </header>
        <section className="card">
          <p className="empty">
            This server runs practice classes only (no real meeting provider), so Alina has no classes to join by
            herself. Start a practice class from the Alina view.
          </p>
        </section>
      </>
    );
  }

  return (
    <AutopilotPanel
      courseId={courseId}
      settings={page.settings}
      meetUrl={meetUrl}
      setMeetUrl={setMeetUrl}
      onSaved={async () => {
        await loadPage();
        onSaved();
      }}
    />
  );
}
