import { useEffect, useState, type JSX } from "react";
import type { RunPhase } from "../types";

export interface LiveProgressProps {
  targetUsername: string;
  phase: RunPhase;
  message: string;
  scannedPosts: number;
  scannedReels: number;
  detectedSaved: number;
  unsavedCount: number;
  failedCount: number;
  cooldownSeconds: number | null;
  stopping: boolean;
  onStop: () => void;
  onOpenGallery?: () => void;
}

function getPhaseLabel(phase: RunPhase): string {
  switch (phase) {
    case "initializing":
      return "Inicjalizacja";
    case "scanning_posts":
      return "Skanowanie postów";
    case "scanning_reels":
      return "Skanowanie rolek";
    case "review":
      return "Do wyboru";
    case "unsaving":
      return "Usuwanie zaznaczonych";
    case "cooldown":
      return "Przerwa bezpieczeństwa";
    case "verifying":
      return "Weryfikacja read-only";
    case "completed":
      return "Zakończono";
    case "aborted":
      return "Przerwano";
  }
}

export function LiveProgress({
  targetUsername,
  phase,
  message,
  scannedPosts,
  scannedReels,
  detectedSaved,
  unsavedCount,
  failedCount,
  cooldownSeconds,
  stopping,
  onStop,
  onOpenGallery,
}: LiveProgressProps): JSX.Element {
  const initialRemaining =
    cooldownSeconds != null && cooldownSeconds > 0
      ? Math.ceil(cooldownSeconds)
      : null;

  const [remainingSeconds, setRemainingSeconds] = useState<number | null>(
    initialRemaining
  );

  useEffect(() => {
    setRemainingSeconds(initialRemaining);
    if (initialRemaining === null) {
      return;
    }
    const timer = window.setInterval(() => {
      setRemainingSeconds((prev) => {
        if (prev === null || prev <= 1) {
          window.clearInterval(timer);
          return prev === null ? null : 0;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [initialRemaining]);

  const showCooldownBanner =
    phase === "cooldown" || (remainingSeconds !== null && remainingSeconds > 0);

  return (
    <section
      className="stage-card progress-card"
      aria-label="Postęp operacji na żywo"
      aria-live="polite"
    >
      <div className="progress-header">
        <div className="progress-title-group">
          <div className="progress-heading-row">
            <span className="live-pulse" aria-hidden="true" />
            <h2 className="stage-title">@{targetUsername}</h2>
            {phase !== "cooldown" && (
              <strong className="phase-pill">{getPhaseLabel(phase)}</strong>
            )}
          </div>
          {!showCooldownBanner && message && (
            <p className="progress-message">{message}</p>
          )}
        </div>

        <div className="report-actions">
          {onOpenGallery && (
            <button type="button" className="btn" onClick={onOpenGallery}>
              Otwórz galerię
            </button>
          )}
          <button
            type="button"
            className="btn btn-danger"
            disabled={stopping}
            onClick={onStop}
          >
            {stopping ? "Zatrzymywanie..." : "Zatrzymaj"}
          </button>
        </div>
      </div>

      {showCooldownBanner && (
        <div
          className="cooldown-banner"
          role="status"
          data-testid="cooldown-banner"
        >
          <div className="cooldown-banner-title">
            Przerwa bezpieczeństwa
            {remainingSeconds !== null && (
              <span className="cooldown-countdown">
                {" "}
                — pozostało ok. {remainingSeconds} s
              </span>
            )}
          </div>
          {message && <p className="cooldown-banner-message">{message}</p>}
        </div>
      )}

      <div className="live-counters-grid" data-testid="live-counters">
        <div className="live-counter">
          <span className="live-counter-label">Posty</span>
          <span className="live-counter-value">{scannedPosts}</span>
        </div>
        <div className="live-counter">
          <span className="live-counter-label">Rolki</span>
          <span className="live-counter-value">{scannedReels}</span>
        </div>
        <div className="live-counter">
          <span className="live-counter-label">Wykryte</span>
          <span className="live-counter-value">{detectedSaved}</span>
        </div>
        <div className="live-counter live-counter-green">
          <span className="live-counter-label">Usunięte</span>
          <span className="live-counter-value">{unsavedCount}</span>
        </div>
        <div className="live-counter live-counter-red">
          <span className="live-counter-label">Błędy</span>
          <span className="live-counter-value">{failedCount}</span>
        </div>
      </div>
    </section>
  );
}
