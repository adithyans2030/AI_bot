// Thin fetch wrapper for the FastAPI backend. Same-origin in production
// (FastAPI serves the built app); proxied by Vite in dev (see vite.config.js).

// Signed-in session token from a Moodle LTI launch. The backend redirects
// to /app#token=..., the token is moved into sessionStorage (scoped to this
// browser tab, gone when it closes) and stripped from the address bar.
const TOKEN_KEY = "cohost_token";

export function captureTokenFromUrl() {
  const match = window.location.hash.match(/(?:^#|&)token=([^&]+)/);
  if (!match) return;
  sessionStorage.setItem(TOKEN_KEY, decodeURIComponent(match[1]));
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}

function authHeaders() {
  const token = sessionStorage.getItem(TOKEN_KEY);
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...authHeaders(), ...(options.headers || {}) },
  });
  if (!res.ok) {
    if (res.status === 401) {
      throw new Error("Your sign-in has expired. Open AI Co-host again from your Moodle course.");
    }
    const detail = await res.text();
    const error = new Error(`${res.status} ${res.statusText}: ${detail}`);
    error.status = res.status; // e.g. 404 for a class the server no longer has
    throw error;
  }
  return res.json();
}

const post = (path, body) => request(path, { method: "POST", body: JSON.stringify(body ?? {}) });
const get = (path) => request(path);
const put = (path, body) => request(path, { method: "PUT", body: JSON.stringify(body ?? {}) });

export const api = {
  me: () => get("/auth/me"),

  listUnits: () => get("/units"),
  createUnit: (name, text) => post("/units", { name, text }),

  startSession: (unitId, classMinutes) =>
    post("/sessions", { unit_id: unitId, ...(classMinutes ? { class_minutes: classMinutes } : {}) }),
  // Teacher's pause switch: while paused the co-host never acts on its own.
  setPaused: (sessionId, paused) => post(`/sessions/${sessionId}/pause`, { paused }),
  postTranscript: (sessionId, text, timestamp) =>
    post(`/sessions/${sessionId}/transcript`, { text, timestamp }),
  // "Someone in the class is speaking" — no audio or words are sent.
  postParticipantActivity: (sessionId) => post(`/sessions/${sessionId}/activity`),
  tick: (sessionId, force = false) => post(`/sessions/${sessionId}/tick`, { force }),
  postFrame: (sessionId, frame) => post(`/sessions/${sessionId}/frame`, { frame }),
  wrapUp: (sessionId) => post(`/sessions/${sessionId}/wrap-up`),
  addNote: (sessionId, text) => post(`/sessions/${sessionId}/note`, { text }),
  endSession: (sessionId) => post(`/sessions/${sessionId}/end`),
  // The report of a saved session, also one cut off by a server restart.
  sessionReport: (sessionId) => get(`/sessions/${sessionId}/report`),

  // Alina, the meeting agent.
  coursePage: (courseId) => get(`/lms/courses/${courseId}`),
  startMeeting: (courseId, options) => post(`/lms/courses/${courseId}/meetings`, options),
  meetingStatus: (meetingId) => get(`/lms/meetings/${meetingId}`),
  stopMeeting: (meetingId) => post(`/lms/meetings/${meetingId}/stop`),
  askNow: (meetingId) => post(`/lms/meetings/${meetingId}/ask`),
  saveCourseSettings: (courseId, settings) => put(`/lms/courses/${courseId}/settings`, settings),
  // Classes Alina will join by herself (autopilot).
  autopilot: () => get("/lms/autopilot"),
  // Practice class only (MEETING_BOT_PROVIDER=simulated).
  simulateSpeech: (meetingId, speaker, text) => post(`/lms/meetings/${meetingId}/simulate`, { speaker, text }),
};
