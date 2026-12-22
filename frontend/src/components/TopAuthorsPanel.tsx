import type { JSX } from "react";
import type { SavedIndexSummary } from "../types";

export interface TopAuthorsPanelProps {
  summary: SavedIndexSummary | null;
  disabled: boolean;
  togglingAuto: boolean;
  onSelectAuthor: (username: string) => void;
  onToggleAuto: (enabled: boolean) => void;
}

function formatNumberPl(value: number): string {
  return value.toLocaleString("pl-PL");
}

export function formatTimePl(iso: string): string {
  return new Date(iso).toLocaleString("pl-PL", {
    day: "numeric",
    month: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatPercentPl(value: number): string {
  return `${value.toFixed(1).replace(".", ",")}%`;
}

export function TopAuthorsPanel({
  summary,
  disabled,
  togglingAuto,
  onSelectAuthor,
  onToggleAuto,
}: TopAuthorsPanelProps): JSX.Element | null {
  if (!summary) {
    return null;
  }

  const coverageText =
    summary.total_saved_count != null
      ? `${formatNumberPl(summary.indexed_count)} / ${formatNumberPl(
          summary.total_saved_count
        )}${
          summary.coverage_percent != null
            ? ` (${formatPercentPl(summary.coverage_percent)})`
            : ""
        }`
      : `${formatNumberPl(summary.indexed_count)}`;

  const statusNote = [
    summary.last_error?.replace(/\.?$/, "."),
    summary.cooldown_until &&
      summary.auto_enabled &&
      `Wznowienie indeksu: ${formatTimePl(summary.cooldown_until)}.`,
  ]
    .filter(Boolean)
    .join(" ");

  const readButEmpty = summary.tail_complete && summary.indexed_count === 0;

  return (
    <section
      className="card top-authors-card"
      aria-label="Top autorzy w zapisanych"
      data-testid="top-authors-panel"
    >
      <div className="top-authors-header">
        <div className="top-authors-title-row">
          <h2 className="top-authors-title">Top autorzy w zapisanych</h2>
          {summary.tail_complete && !readButEmpty && (
            <span className="top-authors-complete">pełny indeks</span>
          )}
        </div>

        <div className="top-authors-controls">
          <span className="top-authors-meta">
            Indeks: {coverageText} · zapytania (24 h): {summary.requests_last_24h}
            {summary.last_batch_at && `, ostatnie ${formatTimePl(summary.last_batch_at)}`}
          </span>
          <label
            className="checkbox-row top-authors-toggle"
            htmlFor="saved-index-auto-toggle"
            title="Czyta listę zapisanych w tle: 1 zapytanie (50 postów) co 30–60 s"
          >
            <input
              id="saved-index-auto-toggle"
              type="checkbox"
              checked={summary.auto_enabled}
              disabled={togglingAuto}
              onChange={(e) => onToggleAuto(e.target.checked)}
            />
            <span>Auto-indeks</span>
          </label>
        </div>
      </div>

      {statusNote && (
        <p className="pause-note" role="status">
          {statusNote}
        </p>
      )}

      {summary.top_authors.length > 0 ? (
        <ul className="top-authors-list">
          {summary.top_authors.map((author) => (
            <li key={author.username}>
              <button
                type="button"
                className="author-chip"
                disabled={disabled}
                title={`${author.posts} postów, ${author.reels} rolek`}
                onClick={() => onSelectAuthor(author.username)}
              >
                <span className="author-chip-name">@{author.username}</span>
                <span className="author-chip-count">
                  {formatNumberPl(author.total)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      ) : (
        readButEmpty && (
          <p className="top-authors-empty">
            Instagram nie podał żadnych zapisanych postów na tym koncie.
          </p>
        )
      )}
    </section>
  );
}
