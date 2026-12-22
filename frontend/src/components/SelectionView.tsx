import { useEffect, useRef, useState, type JSX, type ReactNode } from "react";
import {
  chooseDownloadFolder,
  downloadPost,
  estimateUnsave,
  getDownloadFolder,
  openDownload,
} from "../api";
import type { MediaKind, RunReport } from "../types";
import { Lightbox } from "./Lightbox";

export interface Picks {
  pks: string[];
  /** Kinds taken with "Zaznacz wszystkie", with the posts a running scan has yet to find. */
  kinds: MediaKind[];
}

export interface SelectionViewProps {
  report: RunReport;
  picks: Picks;
  busy: boolean;
  error: string | null;
  /** Why unsaving and refreshing links is not possible now. Viewing and downloading still are. */
  lockNote?: string | null;
  liveProgress?: ReactNode;
  onPicksChange: (picks: Picks) => void;
  onBack: () => void;
  onUnsave: (mediaPks: string[]) => void;
  onRefreshLinks: (mediaPk: string) => Promise<void>;
}

interface DownloadProgress {
  running: boolean;
  total: number;
  done: number;
  partial: number;
  failed: number;
  folder: string;
  error: string;
}

function describeDownload(progress: DownloadProgress): string {
  const { running, total, done, partial, failed, error } = progress;
  if (running) {
    return `Pobieranie: ${done + failed} z ${total}`;
  }
  return [
    `Pobrane posty: ${done} z ${total}.`,
    partial > 0 && `Niepełne: ${partial} (brak linków do części plików, odśwież je w powiększeniu).`,
    failed > 0 && `Nieudane: ${failed}. ${error}`,
  ]
    .filter(Boolean)
    .join(" ");
}

export function formatDuration(seconds: number): string {
  if (seconds < 60) {
    return `${Math.round(seconds)} s`;
  }
  const minutes = seconds / 60;
  if (minutes < 10) {
    return `${(Math.ceil(minutes * 2) / 2).toLocaleString("pl-PL")} min`;
  }
  const total = Math.round(minutes);
  if (total < 60) {
    return `${total} min`;
  }
  const rest = total % 60;
  return `${Math.floor(total / 60)} h${rest ? ` ${rest} min` : ""}`;
}

export function SelectionView({
  report,
  picks,
  busy,
  error,
  lockNote = null,
  liveProgress,
  onPicksChange,
  onBack,
  onUnsave,
  onRefreshLinks,
}: SelectionViewProps): JSX.Element {
  const [kind, setKind] = useState<MediaKind | null>(null);
  const [toConfirm, setToConfirm] = useState<string[] | null>(null);
  const [seconds, setSeconds] = useState<number | null>(null);
  const [brokenImages, setBrokenImages] = useState<ReadonlySet<string>>(new Set());
  const [enlargedPk, setEnlargedPk] = useState<string | null>(null);
  const [refreshingPk, setRefreshingPk] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<{ pk: string; text: string } | null>(null);
  const [download, setDownload] = useState<DownloadProgress | null>(null);
  const [folder, setFolder] = useState("");
  const [folderError, setFolderError] = useState("");
  const [openError, setOpenError] = useState("");
  const [choosingFolder, setChoosingFolder] = useState(false);
  const stopDownloadRef = useRef(false);
  const rangeStartRef = useRef<string | null>(null);

  const items = [...report.remaining_items, ...report.kept_items];
  const allPks = items.map((item) => item.media_pk);
  const pickedPks = new Set(picks.pks);
  const selected = items
    .filter((item) => pickedPks.has(item.media_pk) || picks.kinds.includes(item.kind))
    .map((item) => item.media_pk);
  const chosen = new Set(selected);
  const visible = items.filter((item) => kind === null || item.kind === kind);
  const visiblePks = visible.map((item) => item.media_pk);
  const reels = items.filter((item) => item.kind === "reel").length;
  const count = toConfirm?.length ?? selected.length;

  useEffect(() => {
    setSeconds(null);
    if (count === 0) {
      return;
    }
    let cancelled = false;
    estimateUnsave(report.run_id, count)
      .then((estimate) => {
        if (!cancelled) {
          setSeconds(estimate.seconds);
        }
      })
      .catch(() => {
        // The choice works without the time.
      });
    return () => {
      cancelled = true;
    };
  }, [count, report.run_id]);

  useEffect(() => {
    getDownloadFolder()
      .then((current) => setFolder(current.folder))
      .catch(() => {
        // Downloading works without the shown path.
      });
  }, []);

  const changeFolder = async () => {
    setChoosingFolder(true);
    setFolderError("");
    try {
      const chosenFolder = (await chooseDownloadFolder()).folder;
      if (chosenFolder !== folder) {
        // "Otwórz folder" would show the new folder, without the files downloaded before.
        setDownload(null);
      }
      setFolder(chosenFolder);
    } catch (reason) {
      setFolderError(reason instanceof Error ? reason.message : "Nie udało się zmienić folderu.");
    } finally {
      setChoosingFolder(false);
    }
  };

  useEffect(
    () => () => {
      stopDownloadRef.current = true;
    },
    []
  );

  const openFolder = () => {
    setOpenError("");
    openDownload(report.run_id).catch((reason: unknown) => {
      setOpenError(reason instanceof Error ? reason.message : "Nie udało się otworzyć folderu.");
    });
  };

  const downloadSelected = async () => {
    stopDownloadRef.current = false;
    setOpenError("");
    const progress: DownloadProgress = {
      running: true,
      total: selected.length,
      done: 0,
      partial: 0,
      failed: 0,
      folder: "",
      error: "",
    };
    setDownload({ ...progress });
    for (const pk of selected) {
      if (stopDownloadRef.current) {
        break;
      }
      try {
        const post = await downloadPost(report.run_id, pk);
        progress.done += 1;
        progress.partial += post.complete ? 0 : 1;
        progress.folder = post.folder;
      } catch (reason) {
        progress.failed += 1;
        progress.error = reason instanceof Error ? reason.message : "";
      }
      setDownload({ ...progress });
    }
    setDownload({ ...progress, running: false });
  };

  const refreshLinks = async (pk: string): Promise<boolean> => {
    setRefreshingPk(pk);
    setRefreshError(null);
    try {
      await onRefreshLinks(pk);
      setBrokenImages((prev) => new Set([...prev].filter((broken) => broken !== pk)));
      return true;
    } catch (reason) {
      const text = reason instanceof Error ? reason.message : "Nie udało się odświeżyć linku.";
      setRefreshError({ pk, text });
      return false;
    } finally {
      setRefreshingPk(null);
    }
  };

  const change = (next: Set<string>, kinds: MediaKind[] = []) => {
    setToConfirm(null);
    onPicksChange({ pks: allPks.filter((pk) => next.has(pk)), kinds });
  };

  const handleTileClick = (pk: string, withShift: boolean) => {
    const next = new Set(chosen);
    let { kinds } = picks;
    const start = rangeStartRef.current ? visiblePks.indexOf(rangeStartRef.current) : -1;
    if (withShift && start >= 0) {
      const end = visiblePks.indexOf(pk);
      visiblePks
        .slice(Math.min(start, end), Math.max(start, end) + 1)
        .forEach((inRange) => next.add(inRange));
    } else if (next.delete(pk)) {
      kinds = [];
    } else {
      next.add(pk);
    }
    rangeStartRef.current = pk;
    change(next, kinds);
  };

  const invertVisible = () => {
    const next = new Set(chosen);
    visiblePks.forEach((pk) => next.delete(pk) || next.add(pk));
    change(next);
  };

  const downloading = download?.running ?? false;
  const locked = busy || downloading || refreshingPk !== null || Boolean(lockNote);
  const refreshDisabled = busy || refreshingPk !== null || Boolean(lockNote);
  const refreshHint =
    lockNote ??
    "2 zapytania do Instagrama z Twojego konta. Przy wielu postach mniej zużyje nowy skan.";
  const duration = seconds === null ? "" : `ok. ${formatDuration(seconds)}`;
  const tabs: [MediaKind | null, string][] = [
    [null, `Wszystkie (${items.length})`],
    ["post", `Posty (${items.length - reels})`],
    ["reel", `Rolki (${reels})`],
  ];

  return (
    <main className="picker" aria-label="Wybór postów do usunięcia">
      <div className="picker-head">
        {liveProgress}
        <div className="picker-row picker-row-split">
          <div className="picker-row">
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              disabled={downloading}
              onClick={onBack}
            >
              <span aria-hidden="true">←</span> Wróć
            </button>
            <h2 className="picker-title">@{report.target_username}</h2>
          </div>
          <div className="picker-row picker-folder">
            <span className="picker-note">Folder pobierania:</span>
            <span className="picker-note picker-folder-path" title={folder}>
              {folder}
            </span>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              aria-label="Zmień folder pobierania"
              disabled={downloading || choosingFolder}
              onClick={() => void changeFolder()}
            >
              {choosingFolder ? "Wybierz w oknie Windows..." : "Zmień"}
            </button>
          </div>
        </div>
        {folderError && (
          <div className="inline-alert inline-alert-error" role="alert">
            {folderError}
          </div>
        )}
        <div className="picker-row picker-row-split">
          <div className="picker-row">
            {tabs.map(([value, label]) => (
              <button
                key={label}
                type="button"
                className={`btn btn-sm${kind === value ? " picker-tab-active" : ""}`}
                aria-pressed={kind === value}
                onClick={() => setKind(value)}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="picker-row">
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() =>
                change(
                  new Set([...chosen, ...visiblePks]),
                  kind ? [...picks.kinds, kind] : ["post", "reel"]
                )
              }
            >
              Zaznacz wszystkie
            </button>
            <button type="button" className="btn btn-ghost btn-sm" onClick={invertVisible}>
              Odwróć
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() => change(new Set())}
            >
              Wyczyść
            </button>
          </div>
        </div>
      </div>

      <ul className="picker-grid">
        {visible.map((item) => {
          const isChosen = chosen.has(item.media_pk);
          const kindLabel = item.kind === "reel" ? "Rolka" : "Post";
          const hasImage = Boolean(item.thumbnail_url) && !brokenImages.has(item.media_pk);
          return (
            <li key={item.media_pk} className={`tile${isChosen ? " tile-chosen" : ""}`}>
              <button
                type="button"
                className="tile-toggle"
                aria-pressed={isChosen}
                aria-label={`${kindLabel} ${item.code}`}
                onClick={(event) => handleTileClick(item.media_pk, event.shiftKey)}
              >
                {hasImage ? (
                  <img
                    src={item.thumbnail_url ?? undefined}
                    alt=""
                    loading="lazy"
                    crossOrigin="anonymous"
                    referrerPolicy="no-referrer"
                    onError={() =>
                      setBrokenImages((prev) => new Set(prev).add(item.media_pk))
                    }
                  />
                ) : (
                  <span className="tile-empty">
                    {refreshingPk === item.media_pk ? "Odświeżanie..." : "Brak zdjęcia"}
                  </span>
                )}
                <span className="tile-check" aria-hidden="true">
                  {isChosen ? "✓" : ""}
                </span>
                {item.kind === "reel" && <span className="tile-kind">Rolka</span>}
              </button>
              {hasImage ? (
                <button
                  type="button"
                  className="tile-link tile-enlarge"
                  onClick={() => setEnlargedPk(item.media_pk)}
                >
                  Powiększ
                </button>
              ) : (
                <button
                  type="button"
                  className="tile-link tile-enlarge"
                  title={refreshHint}
                  disabled={refreshDisabled}
                  onClick={() => void refreshLinks(item.media_pk)}
                >
                  Odśwież
                </button>
              )}
              <a
                className="tile-link"
                href={item.url}
                target="_blank"
                rel="noreferrer"
                title="Otwiera się w Firefoksie"
              >
                Otwórz
              </a>
            </li>
          );
        })}
      </ul>

      {enlargedPk !== null && (
        <Lightbox
          runId={report.run_id}
          items={visible}
          startPk={enlargedPk}
          chosen={chosen}
          error={error}
          refreshing={refreshingPk !== null}
          refreshDisabled={refreshDisabled}
          refreshHint={refreshHint}
          refreshError={refreshError}
          onRefresh={refreshLinks}
          onToggle={(pk) => handleTileClick(pk, false)}
          onClose={() => setEnlargedPk(null)}
        />
      )}

      <div className="picker-bar">
        <div aria-live="polite">
          {(error || refreshError || openError) && (
            <div className="inline-alert inline-alert-error" role="alert">
              {error || refreshError?.text || openError}
            </div>
          )}
          {toConfirm ? (
            <>
              <strong>Usunąć z zapisanych: {toConfirm.length}?</strong>
              {duration && <p className="picker-note">Potrwa {duration}</p>}
            </>
          ) : (
            <>
              <strong>
                Zaznaczono {selected.length} z {items.length}
              </strong>
              <p className="picker-note">
                {lockNote ??
                  (duration ? `Usuwanie potrwa ${duration}` : "Shift i klik zaznacza zakres")}
              </p>
            </>
          )}
          {download && (
            <div className="picker-row">
              <p className="picker-note picker-download">{describeDownload(download)}</p>
              {!downloading && download.folder && (
                <button
                  type="button"
                  className="btn btn-sm"
                  title={download.folder}
                  onClick={openFolder}
                >
                  Otwórz folder
                </button>
              )}
            </div>
          )}
        </div>
        <div className="picker-row">
          {toConfirm ? (
            <>
              <button type="button" className="btn" onClick={() => setToConfirm(null)}>
                Anuluj
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={locked}
                onClick={() => onUnsave(toConfirm)}
              >
                Tak, usuń ({toConfirm.length})
              </button>
            </>
          ) : (
            <>
              {downloading ? (
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    stopDownloadRef.current = true;
                  }}
                >
                  Zatrzymaj pobieranie
                </button>
              ) : (
                <button
                  type="button"
                  className="btn"
                  disabled={busy || selected.length === 0}
                  onClick={() => void downloadSelected()}
                >
                  Pobierz zaznaczone ({selected.length})
                </button>
              )}
              <button
                type="button"
                className="btn"
                disabled={locked}
                onClick={() => setToConfirm(allPks)}
              >
                Usuń wszystkie ({items.length})
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={locked || selected.length === 0}
                onClick={() => setToConfirm(selected)}
              >
                Usuń zaznaczone ({selected.length})
              </button>
            </>
          )}
        </div>
      </div>
    </main>
  );
}
