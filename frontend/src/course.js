// Shared by the views that talk to the LMS routes (Alina, Schedule).

// Without a Moodle sign-in (local development) the course can be given in
// the address, e.g. /app?course=2, to use that Moodle course's notes. With
// sign-in on, the signed-in course always wins and the backend refuses others.
function courseFromAddress() {
  const id = new URLSearchParams(window.location.search).get("course");
  return id && /^[A-Za-z0-9_-]{1,64}$/.test(id) ? id : null;
}

export function courseIdFor(auth) {
  return (auth && auth.course_id) || courseFromAddress() || "local";
}

// "400 Bad Request: {"detail":"..."}" -> the detail alone.
export function plainError(err) {
  const match = err.message.match(/"detail"\s*:\s*"((?:[^"\\]|\\.)*)"/);
  return match ? match[1].replace(/\\"/g, '"') : err.message;
}

export function fmtClock(epochSeconds) {
  return new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function fmtTime(epochSeconds) {
  return new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
