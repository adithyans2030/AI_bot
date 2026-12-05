import { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import {
  ACTIVITY_POST_THROTTLE_MS,
  SLIDE_CAPTURE_INTERVAL_SECONDS,
  VAD_MIN_SPEECH_MS,
  VAD_RMS_THRESHOLD,
} from "../config.js";
import { startVoiceActivityDetector } from "../vad.js";
import { fmtTime } from "../course.js";

function speechRecognitionSupported() {
  return !!(window.SpeechRecognition || window.webkitSpeechRecognition);
}

function screenCaptureSupported() {
  return !!(navigator.mediaDevices && navigator.mediaDevices.getDisplayMedia);
}


export default function TranscriptPanel({ session, entries, onSendChunk }) {
  const [listening, setListening] = useState(false);
  const [micStatus, setMicStatus] = useState(
    speechRecognitionSupported() ? "" : "Web Speech API not supported in this browser — use Chrome, or paste-in mode."
  );
  const [pasteText, setPasteText] = useState("");

  // Slide capture — entirely optional, independent of the mic. See
  // backend/app/slide_vision.py for what happens to these frames: it's a
  // second, supplementary signal for topic matching, never a trigger on
  // its own.
  const [sharingSlide, setSharingSlide] = useState(false);
  const [slideStatus, setSlideStatus] = useState(
    screenCaptureSupported() ? "" : "Screen sharing not supported in this browser."
  );
  const [detectedSlide, setDetectedSlide] = useState(null);
  // True for a few seconds after someone in the class was heard in the
  // shared Meet tab's audio (human priority: questions are held meanwhile).
  const [classSpeaking, setClassSpeaking] = useState(false);

  const recognitionRef = useRef(null);
  const listeningRef = useRef(false);
  const scrollRef = useRef(null);

  const streamRef = useRef(null);
  const videoRef = useRef(null);
  const captureIntervalRef = useRef(null);
  const sharingRef = useRef(false);

  const audioContextRef = useRef(null);
  const stopVadRef = useRef(null);
  const lastActivityPostRef = useRef(0);
  const speakingTimeoutRef = useRef(null);

  // Stop listening + sharing whenever the session ends.
  useEffect(() => {
    if (!session) {
      if (recognitionRef.current) stopListening();
      if (sharingRef.current) stopSlideCapture();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session]);

  // Belt-and-suspenders cleanup if the component itself unmounts mid-share.
  useEffect(() => {
    return () => {
      if (sharingRef.current) stopSlideCapture();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [entries]);

  function ensureRecognition() {
    if (recognitionRef.current) return recognitionRef.current;
    const SpeechRecognitionImpl = window.SpeechRecognition || window.webkitSpeechRecognition;
    const recognition = new SpeechRecognitionImpl();
    recognition.continuous = true;
    recognition.interimResults = false;
    recognition.lang = "en-US";

    recognition.onresult = (event) => {
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i];
        if (result.isFinal) {
          onSendChunk(result[0].transcript.trim());
        }
      }
    };

    recognition.onerror = (event) => {
      setMicStatus(`Mic error: ${event.error}`);
    };

    recognition.onend = () => {
      // Browsers stop continuous recognition after periods of silence;
      // restart automatically while the teacher still wants to listen.
      if (listeningRef.current) {
        try {
          recognition.start();
        } catch (_) {
          /* already starting */
        }
      }
    };

    recognitionRef.current = recognition;
    return recognition;
  }

  function stopListening() {
    listeningRef.current = false;
    setListening(false);
    if (recognitionRef.current) {
      recognitionRef.current.stop();
    }
    setMicStatus("");
  }

  function toggleMic() {
    if (!speechRecognitionSupported()) {
      setMicStatus("Web Speech API not supported in this browser — use Chrome, or paste-in mode.");
      return;
    }
    if (listeningRef.current) {
      stopListening();
      return;
    }
    const recognition = ensureRecognition();
    listeningRef.current = true;
    setListening(true);
    setMicStatus("Listening...");
    try {
      recognition.start();
    } catch (_) {
      /* already started */
    }
  }

  function handleAddPaste() {
    const text = pasteText.trim();
    if (!text) return;
    onSendChunk(text);
    setPasteText("");
  }

  // --- Slide capture ---

  function captureFrame(video) {
    const canvas = document.createElement("canvas");
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext("2d").drawImage(video, 0, 0);
    return canvas.toDataURL("image/jpeg", 0.7); // base64 JPEG, compressed
  }

  async function sendFrame() {
    if (!sharingRef.current || !videoRef.current || !session) return;
    const frame = captureFrame(videoRef.current);
    // Frame is discarded immediately after this call — nothing is kept
    // locally beyond the single in-flight capture.
    try {
      const res = await api.postFrame(session.sessionId, frame);
      if (res.slide && res.slide.confidence === "high") {
        setDetectedSlide(res.slide.slide_title);
      }
    } catch (err) {
      // Non-fatal: a single dropped frame just means this interval's read
      // is skipped, not a reason to interrupt the session or alarm the
      // teacher with an error line.
      console.error("Slide frame send failed:", err);
    }
  }

  // Someone in the class (not the teacher — Meet never plays your own voice
  // back) is speaking in the shared Meet tab. Tell the backend so it holds
  // questions; only the fact is sent, never audio or words.
  function handleClassSpeech() {
    setClassSpeaking(true);
    clearTimeout(speakingTimeoutRef.current);
    speakingTimeoutRef.current = setTimeout(() => setClassSpeaking(false), 3000);

    const now = Date.now();
    if (!session || now - lastActivityPostRef.current < ACTIVITY_POST_THROTTLE_MS) return;
    lastActivityPostRef.current = now;
    api.postParticipantActivity(session.sessionId).catch((err) => {
      console.error("Participant activity send failed:", err);
    });
  }

  function stopClassAudio() {
    if (stopVadRef.current) {
      stopVadRef.current();
      stopVadRef.current = null;
    }
    if (audioContextRef.current) {
      audioContextRef.current.close();
      audioContextRef.current = null;
    }
    clearTimeout(speakingTimeoutRef.current);
    setClassSpeaking(false);
  }

  function stopSlideCapture() {
    sharingRef.current = false;
    setSharingSlide(false);
    setSlideStatus("");
    setDetectedSlide(null);
    stopClassAudio();
    if (captureIntervalRef.current) {
      clearInterval(captureIntervalRef.current);
      captureIntervalRef.current = null;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    videoRef.current = null;
  }

  async function startSlideCapture() {
    if (!screenCaptureSupported()) {
      setSlideStatus("Screen sharing not supported in this browser.");
      return;
    }
    // Created now, while still inside the click, so the browser lets it run
    // (an AudioContext made after the share picker closes can start muted).
    const AudioContextImpl = window.AudioContext || window.webkitAudioContext;
    const audioContext = AudioContextImpl ? new AudioContextImpl() : null;
    try {
      // Share the Google Meet tab: its picture carries the slides the teacher
      // presents, and with "Also share tab audio" ticked its sound carries
      // the class (everyone except the teacher).
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: true,
        audio: true,
        selfBrowserSurface: "exclude",
      });
      const video = document.createElement("video");
      video.srcObject = stream;
      video.muted = true;
      await video.play();

      streamRef.current = stream;
      videoRef.current = video;
      sharingRef.current = true;
      setSharingSlide(true);

      const audioTracks = stream.getAudioTracks();
      if (audioContext && audioTracks.length > 0) {
        await audioContext.resume();
        audioContextRef.current = audioContext;
        stopVadRef.current = startVoiceActivityDetector(audioContext, new MediaStream(audioTracks), {
          threshold: VAD_RMS_THRESHOLD,
          minSpeechMs: VAD_MIN_SPEECH_MS,
          onSpeech: handleClassSpeech,
        });
        setSlideStatus(
          `Sharing the Meet tab — reading slides every ~${SLIDE_CAPTURE_INTERVAL_SECONDS}s and holding questions while class members speak`
        );
      } else {
        if (audioContext) audioContext.close();
        setSlideStatus(
          `Sharing slides only (no tab audio). To hold questions while students speak, stop and share the Meet tab again with "Also share tab audio" ticked.`
        );
      }

      // Teacher used the browser's own "Stop sharing" control, not our
      // button — revert cleanly either way.
      stream.getVideoTracks()[0].onended = () => stopSlideCapture();

      captureIntervalRef.current = setInterval(sendFrame, SLIDE_CAPTURE_INTERVAL_SECONDS * 1000);
    } catch (err) {
      if (audioContext && audioContextRef.current !== audioContext) audioContext.close();
      // Most commonly: the teacher dismissed the picker. Not an error worth
      // alarming over — sharing is optional and the app works fully without it.
      setSlideStatus(err.name === "NotAllowedError" ? "" : `Could not start sharing: ${err.message}`);
    }
  }

  function toggleSlideCapture() {
    if (sharingRef.current) {
      stopSlideCapture();
    } else {
      startSlideCapture();
    }
  }

  const slideLine = `${slideStatus}${detectedSlide ? ` — detected: "${detectedSlide}"` : ""}`;
  const notes = [micStatus && micStatus !== "Listening..." ? micStatus : "", slideLine].filter(Boolean);

  return (
    <section className="card transcript-card grow" id="transcript-panel" aria-labelledby="h-transcript">
      <div className="card-head">
        <h2 id="h-transcript">Transcript</h2>
        <div className="toolbar">
          <button className={listening ? "secondary small is-on" : "secondary small"} onClick={toggleMic} disabled={!session}>
            {listening && <span className="state-dot" aria-hidden="true" />}
            {listening ? "Stop listening" : "Start listening"}
          </button>
          <button className={sharingSlide ? "secondary small is-on" : "secondary small"} onClick={toggleSlideCapture} disabled={!session}>
            {sharingSlide ? "Stop sharing" : "Share Meet tab"}
          </button>
        </div>
      </div>

      {(notes.length > 0 || classSpeaking) && (
        <div className="notice-stack" role="status">
          {notes.map((n) => (
            <p className="status-line" key={n}>
              {n}
            </p>
          ))}
          {classSpeaking && <p className="status-line">Class audio detected. Questions are on hold.</p>}
        </div>
      )}

      {!session && entries.length === 0 ? (
        <p className="empty">What you say appears here once a session is running.</p>
      ) : (
        <div className="log transcript-log" ref={scrollRef}>
          {entries.length === 0 ? (
            <p className="empty">Nothing said yet. Start listening, or paste a snippet below.</p>
          ) : (
            entries.map((e, i) => (
              <div className="log-row" key={i}>
                <span className="feed-time num">{fmtTime(e.timestamp)}</span>
                <p>{e.text}</p>
              </div>
            ))
          )}
        </div>
      )}

      <div className="field" hidden={!session}>
        <label htmlFor="paste-input">Paste a snippet (for testing without a mic)</label>
        <div className="composer">
          <textarea
            id="paste-input"
            rows={2}
            placeholder="What the teacher said…"
            value={pasteText}
            onChange={(e) => setPasteText(e.target.value)}
          />
          <button className="secondary" onClick={handleAddPaste} disabled={!session}>
            Add
          </button>
        </div>
      </div>
    </section>
  );
}
