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

  const statusNote = summary.cooldown_until
    ? summary.last_error ||
      "Wstrzymano na 24 h ze względów bezpieczeństwa konta."
    : summary.last_error;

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
          {summary.running && (
            <span className="top-authors-live" role="status">
              <span
                className="status-dot status-dot-checking"
                aria-hidden="true"
              />
              dociąganie w tle...
            </span>
          )}
          {summary.tail_complete && !readButEmpty && !summary.running && (
            <span className="top-authors-complete">pełny indeks</span>
          )}
        </div>

        <div className="top-authors-controls">
          <span className="top-authors-meta">
            Indeks: {coverageText} · dziś {summary.requests_last_24h}/
            {summary.daily_limit}
          </span>
          <label
            className="checkbox-row top-authors-toggle"
            htmlFor="saved-index-auto-toggle"
            title="Automatycznie dociąga małe, bezpieczne paczki zapisanych na starcie i rzadko w tle (maks. 30 żądań/24 h)"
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
        <p className="top-authors-note" role="status">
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
                title={`${author.posts} postów, ${author.reels} rolek — kliknij, aby wstawić w Konto docelowe`}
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
        <p className="top-authors-empty">
          {summary.running
            ? "Trwa indeksowanie najnowszych zapisanych postów w tle..."
            : readButEmpty
              ? "Instagram nie podał żadnych zapisanych postów na tym koncie."
              : summary.auto_enabled
                ? "Indeks zbierze pierwszą bezpieczną paczkę automatycznie po weryfikacji sesji."
                : "Lokalny indeks jest pusty (auto-indeks wyłączony)."}
        </p>
      )}
    </section>
  );
}
