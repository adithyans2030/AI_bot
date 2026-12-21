import { useEffect } from "react";
import { Link } from "react-router-dom";
import ProductPreviewCard from "./ProductPreviewCard.jsx";
import "./LandingPage.css";

const steps = [
  { title: "Prepare the unit", text: "Add your unit notes and select the material for the class." },
  { title: "Follow the discussion", text: "Capture the session transcript and match it to the relevant unit material." },
  { title: "Review the session", text: "See suggested questions, teacher notes, and the session report in one workspace." },
];

export default function LandingPage() {
  useEffect(() => {
    document.title = "MimeBot | CHRIST University";
  }, []);

  return (
    <div className="landing-page">
      <header className="site-header">
        <div className="site-container header-inner">
          <a className="site-brand" href="#" aria-label="MimeBot home">
            <img src="/christ-university-logo.png" alt="" />
            <span><strong>MimeBot</strong><small>CHRIST University</small></span>
          </a>
          <nav className="site-nav" aria-label="Main navigation">
            <a href="#how-it-works">How it works</a>
            <a href="#session-preview">Session preview</a>
            <a href="#guardrails">Transparency</a>
          </nav>
          <Link className="site-button header-action" to="/app">Open workspace</Link>
        </div>
      </header>

      <main>
        <section className="site-hero" aria-labelledby="hero-title">
          <div className="site-container hero-layout">
            <div className="hero-copy">
              <p className="hero-label">Faculty workspace</p>
              <h1 id="hero-title">A clearer way to run doubt-clearing sessions.</h1>
              <p className="hero-description">
                MimeBot helps faculty follow the discussion, surface questions from unit notes,
                and keep a clear record of each session.
              </p>
              <div className="hero-actions">
                <Link className="site-button" to="/app">Open workspace</Link>
                <a className="site-secondary" href="#how-it-works">How it works</a>
              </div>
            </div>
            <ProductPreviewCard />
          </div>
        </section>

        <section className="site-section" id="how-it-works" aria-labelledby="workflow-title">
          <div className="site-container">
            <div className="section-intro">
              <p className="section-label">Session workflow</p>
              <h2 id="workflow-title">From unit notes to session report</h2>
            </div>
            <div className="workflow-grid">
              {steps.map((step, index) => (
                <article className="workflow-step" key={step.title}>
                  <span className="step-index">0{index + 1}</span>
                  <h3>{step.title}</h3>
                  <p>{step.text}</p>
                </article>
              ))}
            </div>
          </div>
        </section>

        <section className="transparency-section" id="guardrails" aria-labelledby="transparency-title">
          <div className="site-container transparency-layout">
            <div>
              <p className="section-label">Transparency</p>
              <h2 id="transparency-title">A clearly identified assistant</h2>
            </div>
            <p>
              MimeBot is one labeled AI assistant. Session reports reflect recorded topic matches,
              questions, and notes. The workspace does not record or report attendance.
            </p>
          </div>
        </section>
      </main>

      <footer className="site-footer">
        <div className="site-container footer-inner">
          <span>MimeBot · CHRIST University</span>
          <a href="https://github.com/adithyans2030/AI_bot" target="_blank" rel="noopener noreferrer">Project repository</a>
        </div>
      </footer>
    </div>
  );
}
