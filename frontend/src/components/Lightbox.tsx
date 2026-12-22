import { useEffect, useRef, useState, type JSX } from "react";
import { downloadPost, openDownload } from "../api";
import type { SavedItemRecord } from "../types";

export interface LightboxProps {
  runId: string;
  items: SavedItemRecord[];
  startPk: string;
  chosen: ReadonlySet<string>;
  error: string | null;
  refreshing: boolean;
  refreshDisabled: boolean;
  refreshHint: string;
  refreshError: { pk: string; text: string } | null;
  /** Resolves to true when the post has new links. */
  onRefresh: (mediaPk: string) => Promise<boolean>;
  onToggle: (mediaPk: string) => void;
  onClose: () => void;
}

interface Slide {
  image: string | null;
  video: string | null;
  isVideo: boolean;
  downloadLabel: string;
}

function slidesOf(item: SavedItemRecord): Slide[] {
  const files = item.media?.length
    ? item.media
    : [{ image: item.thumbnail_url ?? null, video: null, is_video: item.kind === "reel" }];
  return files.map(({ image, video, is_video: isVideo }) => ({
    image,
    video: video ?? null,
    isVideo,
    downloadLabel: !isVideo
      ? "Pobierz to zdjęcie"
      : video
        ? "Pobierz ten film"
        : "Pobierz okładkę",
  }));
}

export function Lightbox({
  runId,
  items,
  startPk,
  chosen,
  error,
  refreshing,
  refreshDisabled,
  refreshHint,
  refreshError,
  onRefresh,
  onToggle,
  onClose,
}: LightboxProps): JSX.Element {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const toggleRef = useRef<HTMLButtonElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [position, setPosition] = useState({
    index: Math.max(0, items.findIndex((item) => item.media_pk === startPk)),
    slide: 0,
  });
  const [size, setSize] = useState("");
  const [broken, setBroken] = useState(false);
  const [fullSize, setFullSize] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [playError, setPlayError] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<{
    file: string;
    text: string;
    failed: boolean;
    expired?: boolean;
  } | null>(null);

  useEffect(() => {
    dialogRef.current?.showModal();
    toggleRef.current?.focus();
  }, []);

  useEffect(() => {
    if (playing) {
      videoRef.current?.focus();
    }
  }, [playing]);

  const item = items[position.index];
  const slides = slidesOf(item);
  // A refreshed post can have fewer photos than before.
  const slide = Math.min(position.slide, slides.length - 1);
  const { image, video, isVideo, downloadLabel } = slides[slide];
  // The answer can come after the user moved on to another photo.
  const shownFile = `${item.media_pk}/${slide + 1}`;
  const savedHere = saved?.file === shownFile ? saved : null;
  const isOnDisk = savedHere !== null && !savedHere.failed;
  const needsRefresh =
    !item.media?.length ||
    !image ||
    (isVideo && !video) ||
    broken ||
    playError ||
    Boolean(savedHere?.expired);

  const downloadShown = async () => {
    setSaving(true);
    setSaved(null);
    try {
      const result = await downloadPost(runId, item.media_pk, slide + 1);
      const place = `${result.saved > 0 ? "Zapisano" : "Ten plik już jest"} w ${result.folder}`;
      const isSmaller = !result.complete && !isVideo;
      setSaved({
        file: shownFile,
        text: isSmaller ? `${place} (mniejsza wersja). Pełne zdjęcie da odświeżenie linku.` : place,
        failed: false,
      });
    } catch (reason) {
      setSaved({
        file: shownFile,
        text: reason instanceof Error ? reason.message : "Nie udało się pobrać pliku.",
        failed: true,
        expired: reason instanceof Error && "status" in reason && reason.status === 410,
      });
    } finally {
      setSaving(false);
    }
  };

  const openShown = async () => {
    videoRef.current?.pause();
    setSaving(true);
    try {
      await openDownload(runId, item.media_pk, slide + 1);
    } catch (reason) {
      setSaved({
        file: shownFile,
        text: reason instanceof Error ? reason.message : "Nie udało się otworzyć pliku.",
        failed: true,
      });
    } finally {
      setSaving(false);
    }
  };

  const refreshShown = async () => {
    if (await onRefresh(item.media_pk)) {
      setBroken(false);
      setPlayError(false);
      setSaved(null);
    }
  };

  const neighbour = (step: 1 | -1) => {
    if (slides[slide + step]) {
      return { index: position.index, slide: slide + step };
    }
    const next = items[position.index + step];
    return next
      ? { index: position.index + step, slide: step === 1 ? 0 : slidesOf(next).length - 1 }
      : null;
  };

  const move = (step: 1 | -1) => {
    const next = neighbour(step);
    if (next) {
      setPosition(next);
      setSize("");
      setBroken(false);
      setPlaying(false);
      setPlayError(false);
      toggleRef.current?.focus();
    }
  };

  const details = [
    slides.length > 1 && `Zdjęcie ${slide + 1} z ${slides.length}`,
    isVideo && !video && "okładka filmu",
    !video && size,
  ].filter(Boolean);

  return (
    <dialog
      ref={dialogRef}
      className="lightbox"
      aria-label="Podgląd zdjęcia"
      onClose={onClose}
      // Space goes to the player while a film is on, and picks the post otherwise.
      onClick={() => (videoRef.current ?? toggleRef.current)?.focus()}
      onKeyDown={(event) => {
        if (document.fullscreenElement) {
          return;
        }
        if (event.key === "ArrowRight") {
          move(1);
        } else if (event.key === "ArrowLeft") {
          move(-1);
        }
      }}
    >
      <div className="lightbox-stage">
        {playing && video ? (
          <video
            ref={videoRef}
            className="lightbox-video"
            tabIndex={0}
            src={video}
            crossOrigin="anonymous"
            controls
            autoPlay
            onError={() => {
              setPlaying(false);
              setPlayError(true);
              // The player takes the focus with it, and the keys would stop working.
              toggleRef.current?.focus();
            }}
          />
        ) : image && !broken ? (
          <button
            type="button"
            className={`lightbox-photo${
              video ? " lightbox-film" : fullSize ? " lightbox-photo-full" : ""
            }`}
            title={
              video
                ? "Odtwórz film"
                : fullSize
                  ? "Dopasuj do okna"
                  : "Pokaż w pełnej rozdzielczości"
            }
            onClick={() => {
              if (video) {
                setPlayError(false);
                setPlaying(true);
              } else {
                setFullSize(!fullSize);
              }
            }}
          >
            <img
              key={image}
              src={image}
              alt=""
              crossOrigin="anonymous"
              referrerPolicy="no-referrer"
              onLoad={({ currentTarget: { naturalWidth, naturalHeight } }) =>
                setSize(`${naturalWidth} × ${naturalHeight} px`)
              }
              onError={() => setBroken(true)}
            />
            {video && <span className="lightbox-play" aria-hidden="true" />}
          </button>
        ) : (
          <p className="lightbox-empty">Link do zdjęcia wygasł.</p>
        )}
      </div>
      <button
        type="button"
        className="lightbox-arrow lightbox-previous"
        aria-label="Poprzednie"
        disabled={!neighbour(-1)}
        onClick={() => move(-1)}
      >
        ‹
      </button>
      <button
        type="button"
        className="lightbox-arrow lightbox-next"
        aria-label="Następne"
        disabled={!neighbour(1)}
        onClick={() => move(1)}
      >
        ›
      </button>
      <button
        type="button"
        className="lightbox-close"
        aria-label="Zamknij"
        onClick={() => dialogRef.current?.close()}
      >
        ×
      </button>
      <div className="picker-bar">
        <div aria-live="polite">
          {[
            error,
            refreshError?.pk === item.media_pk && refreshError.text,
            savedHere?.failed && savedHere.text,
            playError && "Nie udało się odtworzyć filmu. Link mógł wygasnąć.",
          ].filter(Boolean).map((text) => (
            <div key={text as string} className="inline-alert inline-alert-error" role="alert">
              {text}
            </div>
          ))}
          <strong>
            {[
              `${item.kind === "reel" ? "Rolka" : "Post"} ${position.index + 1} z ${items.length}`,
              ...details,
            ].join(", ")}
          </strong>
          <p className="picker-note picker-download">
            {isOnDisk
              ? savedHere.text
              : isVideo && !video
                ? "Brak linku do filmu."
                : `Spacja: ${playing ? "pauza" : "zaznacz"}`}
          </p>
        </div>
        <div className="picker-row">
          {needsRefresh && (
            <button
              type="button"
              className="btn"
              title={refreshHint}
              disabled={refreshDisabled}
              onClick={() => void refreshShown()}
            >
              {refreshing ? "Odświeżanie..." : "Odśwież link"}
            </button>
          )}
          <button
            type="button"
            className="btn"
            disabled={saving}
            onClick={() => void (isOnDisk ? openShown() : downloadShown())}
          >
            {isOnDisk ? "Otwórz plik" : saving ? "Pobieranie..." : downloadLabel}
          </button>
          <a className="btn" href={item.url} target="_blank" rel="noreferrer">
            Otwórz w Firefoksie
          </a>
          <button
            ref={toggleRef}
            type="button"
            className="btn btn-primary"
            onClick={() => onToggle(item.media_pk)}
          >
            {chosen.has(item.media_pk) ? "Odznacz" : "Zaznacz"}
          </button>
        </div>
      </div>
    </dialog>
  );
}
