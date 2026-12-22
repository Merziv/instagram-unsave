import type { JSX } from "react";
import type {
  CountBreakdown,
  MediaKind,
  RunReport,
  RunStatus,
} from "../types";

export interface ResultReportProps {
  report: RunReport;
  onResume?: () => void;
  onVerify?: () => void;
  onSelect?: () => void;
  busy?: boolean;
  /** Why resuming and verifying is not possible now. */
  lockNote?: string | null;
}

function formatPolishCount(
  count: number,
  singular: string,
  few: string,
  many: string
): string {
  const abs = Math.abs(count);
  const mod10 = abs % 10;
  const mod100 = abs % 100;
  if (abs === 1) {
    return `${count} ${singular}`;
  }
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) {
    return `${count} ${few}`;
  }
  return `${count} ${many}`;
}

function formatBreakdown(posts: number, reels: number): string {
  return `${formatPolishCount(posts, "post", "posty", "postów")}, ${formatPolishCount(
    reels,
    "rolka",
    "rolki",
    "rolek"
  )}`;
}

function formatKindTag(kind: MediaKind): string {
  return kind === "reel" ? "Rolka" : "Post";
}

function getStatusPresentation(status: RunStatus): {
  label: string;
  className: string;
} {
  switch (status) {
    case "success":
      return { label: "Sukces", className: "badge badge-success" };
    case "partial_success":
      return { label: "Częściowy sukces", className: "badge badge-partial" };
    case "failed":
      return { label: "Problemy / Przerwano", className: "badge badge-failed" };
    case "running":
      return { label: "W trakcie", className: "badge badge-running" };
  }
}

function getVerificationPresentation({ verification, unsaved_items }: RunReport): {
  label: string;
  className: string;
  title?: string;
} {
  if (verification.status === "completed") {
    const discrepancies = verification.discrepancy_urls.length;
    if (discrepancies > 0) {
      return {
        label: `Wykryto rozbieżności (${discrepancies})`,
        className: "verification-pill verification-pill-discrepancy",
      };
    }
    const verified = unsaved_items.filter(
      (item) => item.status === "unsaved_verified"
    ).length;
    if (verified < unsaved_items.length) {
      return {
        label: `Zweryfikowano ${verified} z ${unsaved_items.length}`,
        className: "verification-pill verification-pill-discrepancy",
        title:
          "Pozostałych usuniętych nie ma już na profilu (np. autor je skasował lub ukrył), więc nie da się ich sprawdzić.",
      };
    }
    return {
      label: "Zweryfikowano",
      className: "verification-pill verification-pill-verified",
    };
  }
  if (verification.status === "failed") {
    return {
      label: "Błąd weryfikacji",
      className: "verification-pill verification-pill-failed",
    };
  }
  if (
    verification.status === "skipped_disabled" ||
    verification.status === "skipped_abort"
  ) {
    return {
      label: "Weryfikacja pominięta",
      className: "verification-pill",
    };
  }
  return {
    label: "Weryfikacja oczekuje",
    className: "verification-pill",
  };
}

function renderBreakdown(counts: CountBreakdown): string {
  return formatBreakdown(counts.posts, counts.reels);
}

export function ResultReport({
  report,
  onResume,
  onVerify,
  onSelect,
  busy = false,
  lockNote = null,
}: ResultReportProps): JSX.Element {
  const isWaitingForChoice = report.phase === "review";
  const statusInfo = isWaitingForChoice
    ? { label: "Do wyboru", className: "badge badge-partial" }
    : getStatusPresentation(report.status);
  const verificationInfo = getVerificationPresentation(report);

  const hasUnsaved = report.unsaved_items.length > 0;
  const hasRemaining = report.remaining_items.length > 0;
  const hasKept = report.kept_items.length > 0;
  const isZeroSavedSuccess =
    report.status === "success" && !hasUnsaved && !hasRemaining && !hasKept;

  const redGroupHeading =
    report.status === "failed"
      ? `Wykryte do momentu przerwania (${report.remaining_items.length})`
      : `Nadal zapisane / Nieusunięte (${report.remaining_items.length})`;

  const canBeVerified = !report.review || hasUnsaved;
  const showVerifyButton =
    report.verification.status !== "completed" &&
    report.status !== "running" &&
    canBeVerified &&
    Boolean(onVerify);

  const showResumeButton = report.resumable;

  return (
    <section className="card report-card" aria-label="Raport operacji">
      <header className="report-header">
        <div className="report-title-block">
          <h2 className="report-title">Raport: @{report.target_username}</h2>
          {/* Saved once a page, so during a scan it is behind the live counters. */}
          {report.status !== "running" && (
            <p className="report-scanned">
              Przeskanowano: {formatBreakdown(report.scanned_posts, report.scanned_reels)}
            </p>
          )}
          {lockNote && <p className="report-scanned">{lockNote}</p>}
        </div>
        <div className="report-actions">
          <span className={statusInfo.className}>{statusInfo.label}</span>
          {showVerifyButton && (
            <button
              type="button"
              className="btn"
              disabled={busy || Boolean(lockNote)}
              onClick={() => onVerify?.()}
            >
              Zweryfikuj ponownie (read-only)
            </button>
          )}
          {showResumeButton && (
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || Boolean(lockNote)}
              onClick={() => onResume?.()}
            >
              Wznów od punktu zatrzymania
            </button>
          )}
          {onSelect && (
            <button
              type="button"
              className={`btn${isWaitingForChoice ? " btn-primary" : ""}`}
              onClick={onSelect}
            >
              Otwórz galerię ({report.remaining_items.length + report.kept_items.length})
            </button>
          )}
        </div>
      </header>

      <div className="summary-grid">
        <div className="summary-stat" data-testid="count-before">
          <span className="summary-stat-label">Zapisane przed</span>
          <div className="summary-stat-value-row">
            <span className="summary-stat-total">{report.initial_saved.total}</span>
            <span className="summary-stat-breakdown">
              {renderBreakdown(report.initial_saved)}
            </span>
          </div>
        </div>

        <div className="summary-stat" data-testid="count-after">
          <span className="summary-stat-label">Zapisane teraz</span>
          <div className="summary-stat-value-row">
            <span className="summary-stat-total">{report.current_saved.total}</span>
            <span className="summary-stat-breakdown">
              {renderBreakdown(report.current_saved)}
            </span>
          </div>
        </div>
      </div>

      {canBeVerified && (
        <div className="verification-row">
          <span className={verificationInfo.className} title={verificationInfo.title}>
            {verificationInfo.label}
          </span>
          {report.verification.error && (
            <span className="item-error-reason">{report.verification.error}</span>
          )}
        </div>
      )}

      {report.abort_reason && (
        <div className="abort-callout" role="alert" data-testid="abort-reason">
          <div className="abort-callout-header">
            <span>Powód przerwania</span>
            {report.abort_code && (
              <span className="abort-code-tag">{report.abort_code}</span>
            )}
          </div>
          <p className="abort-callout-text">{report.abort_reason}</p>
        </div>
      )}

      {isZeroSavedSuccess && (
        <p className="empty-saved-notice">
          Brak zapisanych postów ani rolek u tego użytkownika.
        </p>
      )}

      {hasUnsaved && (
        <div className="link-group link-group-green" data-testid="green-group">
          <h3 className="link-group-title">
            Usunięte z zapisanych ({report.unsaved_items.length})
          </h3>
          <ul className="link-list">
            {report.unsaved_items.map((item) => (
              <li key={item.media_pk} className="link-list-item">
                <span className="kind-tag">{formatKindTag(item.kind)}</span>
                <a
                  href={item.url}
                  target="_blank"
                  rel="noreferrer"
                  className="link-green"
                >
                  {item.url}
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}

      {hasRemaining && (
        <div className="link-group link-group-red" data-testid="red-group">
          <h3 className="link-group-title">{redGroupHeading}</h3>
          <ul className="link-list">
            {report.remaining_items.map((item) => (
              <li key={item.media_pk} className="link-list-item">
                <span className="kind-tag">{formatKindTag(item.kind)}</span>
                <a
                  href={item.url}
                  target="_blank"
                  rel="noreferrer"
                  className="link-red"
                >
                  {item.url}
                </a>
                {item.error_reason && (
                  <span className="item-error-reason">{item.error_reason}</span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {hasKept && (
        <details className="link-details" data-testid="kept-group">
          <summary className="link-group-title">
            {`Linki do ${hasUnsaved || hasRemaining ? "zostawionych w zapisanych" : "zapisanych"} (${
              report.kept_items.length
            })`}
          </summary>
          <ul className="link-list">
            {report.kept_items.map((item) => (
              <li key={item.media_pk} className="link-list-item">
                <span className="kind-tag">{formatKindTag(item.kind)}</span>
                <a href={item.url} target="_blank" rel="noreferrer" className="link-neutral">
                  {item.url}
                </a>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
