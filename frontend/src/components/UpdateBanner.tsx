import { useState, type JSX } from "react";
import type { AppInfo, UpdateCheckResult } from "../types";

export interface UpdateBannerProps {
  appInfo: AppInfo | null;
  updateCheck: UpdateCheckResult | null;
  checking: boolean;
  updating: boolean;
  updateMessage: string | null;
  updateError: string | null;
  scanActive: boolean;
  onCheck: () => void;
  onApply: () => void;
  onDismiss: () => void;
}

const NOTES_PREVIEW_LIMIT = 240;

function formatVersion(version: string | null | undefined): string {
  if (!version || !version.trim()) {
    return "";
  }
  return `v${version.trim().replace(/^v/i, "")}`;
}

function isSafeHttpUrl(url: string | null | undefined): url is string {
  return typeof url === "string" && /^https?:\/\//i.test(url.trim());
}

function formatAssetSize(bytes: number | null | undefined): string | null {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) {
    return null;
  }
  const megabytes = bytes / (1024 * 1024);
  if (megabytes >= 1) {
    return `${megabytes.toFixed(1)} MB`;
  }
  const kilobytes = Math.max(1, Math.round(bytes / 1024));
  return `${kilobytes} KB`;
}

export function UpdateBanner({
  appInfo,
  updateCheck,
  checking,
  updating,
  updateMessage,
  updateError,
  scanActive,
  onCheck,
  onApply,
  onDismiss,
}: UpdateBannerProps): JSX.Element | null {
  const [notesExpanded, setNotesExpanded] = useState(false);

  const fallbackReleaseUrl =
    appInfo?.github_repo && appInfo.github_repo.trim()
      ? `https://github.com/${appInfo.github_repo.trim()}/releases`
      : null;
  const releaseUrl = isSafeHttpUrl(updateCheck?.release_url)
    ? updateCheck.release_url.trim()
    : fallbackReleaseUrl;

  if (updateMessage) {
    const showManualLink =
      !updating &&
      updateCheck?.status === "update_available" &&
      !updateCheck.can_self_update &&
      isSafeHttpUrl(releaseUrl);

    return (
      <section
        className="update-banner update-banner-success"
        role="status"
        aria-label="Status aktualizacji"
        data-testid="update-banner-message"
      >
        <div className="update-banner-row">
          <p className="update-banner-message-text">{updateMessage}</p>
          <div className="update-banner-actions">
            {showManualLink && (
              <a
                href={releaseUrl}
                target="_blank"
                rel="noreferrer"
                className="btn btn-sm update-link-btn"
              >
                Otwórz wydanie na GitHubie
              </a>
            )}
            {!updating && (
              <button
                type="button"
                className="btn btn-sm"
                onClick={onDismiss}
              >
                Zamknij
              </button>
            )}
          </div>
        </div>
      </section>
    );
  }

  if (updateCheck?.status === "update_available" && updateCheck.latest_version) {
    const latestLabel = formatVersion(updateCheck.latest_version);
    const currentLabel = formatVersion(
      updateCheck.current_version || appInfo?.version
    );
    const assetSizeLabel = formatAssetSize(updateCheck.asset_size);
    const trimmedNotes = updateCheck.release_notes?.trim() ?? "";
    const isLongNotes = trimmedNotes.length > NOTES_PREVIEW_LIMIT;
    const displayedNotes =
      isLongNotes && !notesExpanded
        ? `${trimmedNotes.slice(0, NOTES_PREVIEW_LIMIT).trimEnd()}…`
        : trimmedNotes;

    return (
      <section
        className="update-banner update-banner-available"
        aria-label="Dostępna aktualizacja"
        data-testid="update-banner-available"
      >
        <div className="update-banner-header">
          <h2 className="update-banner-title">
            Dostępna nowa wersja {latestLabel}
          </h2>
          {currentLabel && (
            <span className="update-banner-meta">
              Obecna wersja: {currentLabel}
              {updateCheck.can_self_update && assetSizeLabel
                ? ` · ${assetSizeLabel}`
                : ""}
            </span>
          )}
        </div>

        {displayedNotes && (
          <div className="update-notes-box">
            <p className="update-notes">{displayedNotes}</p>
            {isLongNotes && (
              <button
                type="button"
                className="update-notes-toggle"
                onClick={() => setNotesExpanded((prev) => !prev)}
              >
                {notesExpanded ? "Zwiń opis zmian" : "Pokaż pełny opis zmian"}
              </button>
            )}
          </div>
        )}

        {updateError && (
          <div className="inline-alert inline-alert-error" role="alert">
            {updateError}
          </div>
        )}

        <div className="update-banner-actions">
          {updateCheck.can_self_update ? (
            <>
              <button
                type="button"
                className="btn btn-primary"
                disabled={scanActive || updating}
                title={
                  scanActive
                    ? "Zatrzymaj skanowanie przed aktualizacją"
                    : undefined
                }
                onClick={onApply}
              >
                {updating
                  ? "Pobieranie i weryfikacja SHA-256..."
                  : "Pobierz i zaktualizuj"}
              </button>
              {isSafeHttpUrl(releaseUrl) && (
                <a
                  href={releaseUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="btn update-link-btn"
                >
                  Zobacz wydanie na GitHubie
                </a>
              )}
            </>
          ) : (
            isSafeHttpUrl(releaseUrl) && (
              <a
                href={releaseUrl}
                target="_blank"
                rel="noreferrer"
                className="btn btn-primary update-link-btn"
              >
                Otwórz wydanie na GitHubie
              </a>
            )
          )}

          <button
            type="button"
            className="btn"
            disabled={updating}
            onClick={onDismiss}
          >
            Później
          </button>

          {updateCheck.can_self_update && scanActive && !updating && (
            <span className="update-scan-warning" role="status">
              Zatrzymaj skanowanie przed aktualizacją
            </span>
          )}
        </div>
      </section>
    );
  }

  const errorText =
    updateError ??
    (updateCheck?.status === "error"
      ? updateCheck.error ?? "Nie udało się sprawdzić aktualizacji."
      : null);

  if (errorText) {
    return (
      <section
        className="update-banner update-banner-error"
        role="status"
        aria-label="Informacja o sprawdzaniu aktualizacji"
        data-testid="update-banner-error"
      >
        <div className="update-banner-row">
          <p className="update-banner-error-text">
            Sprawdzanie aktualizacji nie powiodło się: {errorText}
          </p>
          <div className="update-banner-actions">
            <button
              type="button"
              className="btn btn-sm"
              disabled={checking}
              onClick={onCheck}
            >
              {checking ? "Sprawdzanie..." : "Spróbuj ponownie"}
            </button>
            <button type="button" className="btn btn-sm" onClick={onDismiss}>
              Ukryj
            </button>
          </div>
        </div>
      </section>
    );
  }

  return null;
}
