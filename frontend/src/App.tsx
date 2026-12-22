import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type JSX,
  type MouseEvent,
} from "react";
import {
  applyUpdate,
  cancelSavedIndex,
  checkForUpdate,
  deleteRun,
  getAppInfo,
  getRun,
  getSavedIndex,
  listProfiles,
  listRuns,
  openPost,
  resumeRun,
  sendHeartbeat,
  startRun,
  stopRun,
  subscribeRunEvents,
  triggerSavedIndexTick,
  refreshLinks,
  unsaveSelected,
  updateSavedIndexSettings,
  verifyRun,
  verifySession,
} from "./api";
import { LiveProgress } from "./components/LiveProgress";
import { ResultReport } from "./components/ResultReport";
import { RunForm, type RunFormSubmitValues } from "./components/RunForm";
import { SelectionView } from "./components/SelectionView";
import { SessionPanel } from "./components/SessionPanel";
import { TopAuthorsPanel } from "./components/TopAuthorsPanel";
import { UpdateBanner } from "./components/UpdateBanner";
import type {
  AppInfo,
  FirefoxProfileInfo,
  RunEvent,
  RunReport,
  SavedAuthorStat,
  SavedIndexSummary,
  SessionSummary,
  UpdateCheckResult,
} from "./types";

const SAVED_INDEX_POLL_MS = 4000;
const SAVED_INDEX_BG_MIN_MS = 150 * 60 * 1000;
const SAVED_INDEX_BG_JITTER_MS = 60 * 60 * 1000;
const ALL_AUTHORS_LIMIT = 10_000;

function getErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return fallback;
}

function getHistoryBadge(run: RunReport): { label: string; className: string } {
  if (run.phase === "review") {
    return { label: "Do wyboru", className: "badge badge-partial" };
  }
  switch (run.status) {
    case "success":
      return { label: "Sukces", className: "badge badge-success" };
    case "partial_success":
      return { label: "Częściowy", className: "badge badge-partial" };
    case "failed":
      return { label: "Problemy", className: "badge badge-failed" };
    case "running":
      return { label: "W trakcie", className: "badge badge-running" };
  }
}

function upsertRun(list: RunReport[], report: RunReport): RunReport[] {
  const rest = list.filter((item) => item.run_id !== report.run_id);
  return [report, ...rest];
}

export default function App(): JSX.Element {
  const [profiles, setProfiles] = useState<FirefoxProfileInfo[]>([]);
  const [loadingProfiles, setLoadingProfiles] = useState(true);
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [selectedProfile, setSelectedProfile] = useState("");
  const [selectedContainer, setSelectedContainer] = useState("");

  const [session, setSession] = useState<SessionSummary | null>(null);
  const [verifyingSession, setVerifyingSession] = useState(false);
  const [savedIndex, setSavedIndex] = useState<SavedIndexSummary | null>(null);
  const [togglingAutoIndex, setTogglingAutoIndex] = useState(false);
  const [targetUsername, setTargetUsername] = useState("");

  const [activeRun, setActiveRun] = useState<RunReport | null>(null);
  const [liveEvent, setLiveEvent] = useState<RunEvent | null>(null);
  const [stopping, setStopping] = useState(false);

  const [submitError, setSubmitError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunReport[]>([]);
  const [selectedReport, setSelectedReport] = useState<RunReport | null>(null);
  const [runToDelete, setRunToDelete] = useState<RunReport | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [startingUnsave, setStartingUnsave] = useState(false);
  // Picked items by run, so the choice survives leaving the picker.
  const [picks, setPicks] = useState<Record<string, string[]>>({});
  const [authorHints, setAuthorHints] = useState<SavedAuthorStat[]>([]);

  const [appInfo, setAppInfo] = useState<AppInfo | null>(null);
  const [updateCheck, setUpdateCheck] = useState<UpdateCheckResult | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updatingApp, setUpdatingApp] = useState(false);
  const [updateRestarting, setUpdateRestarting] = useState(false);
  const [updateMessage, setUpdateMessage] = useState<string | null>(null);
  const [updateError, setUpdateError] = useState<string | null>(null);
  const [dismissedVersion, setDismissedVersion] = useState<string | null>(null);
  const [errorDismissed, setErrorDismissed] = useState(false);

  const unsubscribeRef = useRef<(() => void) | null>(null);
  const mountedRef = useRef(true);
  const checkSeqRef = useRef(0);
  const sessionCheckSeqRef = useRef(0);
  const targetInputRef = useRef<HTMLInputElement | null>(null);
  const sessionUserIdRef = useRef<string | null>(null);

  useEffect(() => {
    sessionUserIdRef.current = session?.valid ? (session.user_id ?? null) : null;
  }, [session]);

  const closeStream = useCallback(() => {
    if (unsubscribeRef.current) {
      unsubscribeRef.current();
      unsubscribeRef.current = null;
    }
  }, []);

  const attachToRun = useCallback(
    (run: RunReport) => {
      closeStream();
      setActiveRun(run);
      setLiveEvent(null);
      setStopping(false);
      setActionError(null);

      const finishWithReport = (finalReport: RunReport) => {
        closeStream();
        setActiveRun(null);
        setLiveEvent(null);
        setStopping(false);
        setSelectedReport(finalReport);
        setPickerOpen(finalReport.phase === "review");
        setRuns((prev) => upsertRun(prev, finalReport));
        const currentViewerId = sessionUserIdRef.current;
        if (currentViewerId) {
          void Promise.resolve(getSavedIndex(currentViewerId))
            .then((refreshed) => {
              if (mountedRef.current && sessionUserIdRef.current === currentViewerId) {
                setSavedIndex(refreshed);
              }
            })
            .catch(() => {
              // Ignore non-critical refresh failure after run completion.
            });
        }
      };

      const unsubscribe = subscribeRunEvents(
        run.run_id,
        (event) => {
          setLiveEvent(event);
          if (event.event_type === "done") {
            if (event.report) {
              finishWithReport(event.report);
            } else {
              void getRun(run.run_id)
                .then(finishWithReport)
                .catch(() => {
                  closeStream();
                  setActiveRun(null);
                  setStopping(false);
                });
            }
          }
        },
        () => {
          void getRun(run.run_id)
            .then((latest) => {
              if (latest.status !== "running") {
                finishWithReport(latest);
              }
            })
            .catch(() => {
              // Keep waiting or let user inspect history.
            });
        }
      );

      unsubscribeRef.current = unsubscribe;
    },
    [closeStream]
  );

  const runUpdateCheck = useCallback(async (manual: boolean) => {
    const seq = ++checkSeqRef.current;
    if (manual) {
      setUpdateMessage(null);
      setUpdateError(null);
    }
    setCheckingUpdate(true);
    try {
      const result = await checkForUpdate();
      if (!mountedRef.current || seq !== checkSeqRef.current) {
        return;
      }
      if (manual) {
        setDismissedVersion(null);
        setErrorDismissed(false);
        setUpdateCheck(result);
        if (result.status === "up_to_date") {
          const versionLabel = result.current_version
            ? ` (v${result.current_version.replace(/^v/i, "")})`
            : "";
          setUpdateMessage(`Masz już najnowszą wersję aplikacji${versionLabel}.`);
        }
      } else if (result.status === "update_available") {
        setUpdateCheck(result);
      } else {
        // Silent background boot check: stay calm if offline or no release exists yet.
        setUpdateCheck(null);
      }
    } catch (error) {
      if (!mountedRef.current || seq !== checkSeqRef.current) {
        return;
      }
      if (manual) {
        setDismissedVersion(null);
        setErrorDismissed(false);
        setUpdateCheck(null);
        setUpdateError(
          getErrorMessage(error, "Nie udało się sprawdzić aktualizacji.")
        );
      }
    } finally {
      if (mountedRef.current && seq === checkSeqRef.current) {
        setCheckingUpdate(false);
      }
    }
  }, []);

  const runSessionVerify = useCallback(
    async (profile: string | null, container: string | null) => {
      const seq = ++sessionCheckSeqRef.current;
      setVerifyingSession(true);
      try {
        const summary = await verifySession(profile, container);
        if (!mountedRef.current || seq !== sessionCheckSeqRef.current) {
          return;
        }
        if (summary && typeof summary === "object" && "valid" in summary) {
          setSession(summary);
          if (summary.valid && summary.user_id) {
            const viewerId = summary.user_id;
            void (async () => {
              try {
                const idx = await Promise.resolve(getSavedIndex(viewerId));
                if (
                  !mountedRef.current ||
                  seq !== sessionCheckSeqRef.current
                ) {
                  return;
                }
                if (idx && idx.viewer_user_id === viewerId) {
                  setSavedIndex(idx);
                }
              } catch {
                // Local index is non-blocking.
              }

              if (!mountedRef.current || seq !== sessionCheckSeqRef.current) {
                return;
              }
              try {
                const tickRes = await Promise.resolve(
                  triggerSavedIndexTick(profile, container)
                );
                if (
                  mountedRef.current &&
                  seq === sessionCheckSeqRef.current &&
                  tickRes?.summary &&
                  tickRes.summary.viewer_user_id === viewerId
                ) {
                  setSavedIndex(tickRes.summary);
                }
              } catch {
                // Silent background tick never blocks normal app usage.
              }
            })();
          } else {
            setSavedIndex(null);
          }
        }
      } catch (error) {
        if (!mountedRef.current || seq !== sessionCheckSeqRef.current) {
          return;
        }
        setSavedIndex(null);
        setSession({
          valid: false,
          user_id: null,
          username: null,
          profile_name: profile,
          container,
          error: getErrorMessage(
            error,
            "Nie udało się połączyć z backendem podczas sprawdzania sesji."
          ),
        });
      } finally {
        if (mountedRef.current && seq === sessionCheckSeqRef.current) {
          setVerifyingSession(false);
        }
      }
    },
    []
  );

  useEffect(() => {
    mountedRef.current = true;
    let cancelled = false;

    async function bootstrap() {
      setLoadingProfiles(true);
      const [profilesResult, runsResult] = await Promise.allSettled([
        listProfiles(),
        listRuns(),
      ]);

      if (cancelled) {
        return;
      }

      if (profilesResult.status === "fulfilled") {
        const loaded = profilesResult.value;
        setProfiles(loaded);
        setProfilesError(null);
        const preferred = loaded.find((p) => p.is_default) ?? loaded[0];
        if (preferred) {
          setSelectedProfile(preferred.name);
          void runSessionVerify(preferred.name, null);
        } else {
          void runSessionVerify(null, null);
        }
      } else {
        setProfilesError(
          getErrorMessage(
            profilesResult.reason,
            "Nie udało się odczytać listy profili Firefox."
          )
        );
      }
      setLoadingProfiles(false);

      if (runsResult.status === "fulfilled") {
        const loadedRuns = runsResult.value;
        setRuns(loadedRuns);
        const running = loadedRuns.find((r) => r.status === "running");
        if (running) {
          attachToRun(running);
        } else if (loadedRuns.length > 0) {
          setSelectedReport(loadedRuns[0]);
        }
      }
    }

    void bootstrap();

    void Promise.resolve(getAppInfo())
      .then((info) => {
        if (!cancelled && info && info.version) {
          setAppInfo(info);
        }
      })
      .catch(() => {
        // Offline or dev backend without app info should never block usage.
      });

    void runUpdateCheck(false);

    return () => {
      cancelled = true;
      mountedRef.current = false;
      closeStream();
    };
  }, [attachToRun, closeStream, runSessionVerify, runUpdateCheck]);

  useEffect(() => {
    const ping = () => {
      void Promise.resolve(sendHeartbeat()).catch(() => {
        // Ignore transient network/shutdown errors from desktop heartbeat.
      });
    };

    ping();
    const timerId = window.setInterval(ping, 5000);

    return () => {
      window.clearInterval(timerId);
    };
  }, []);

  // Poll local saved index only while a quiet background batch is actively running.
  useEffect(() => {
    const viewerId = session?.valid ? (session.user_id ?? null) : null;
    if (!viewerId || !savedIndex?.running) {
      return;
    }
    const pollSeq = sessionCheckSeqRef.current;
    const pollId = window.setInterval(() => {
      void Promise.resolve(getSavedIndex(viewerId))
        .then((refreshed) => {
          if (
            mountedRef.current &&
            pollSeq === sessionCheckSeqRef.current &&
            refreshed
          ) {
            setSavedIndex(refreshed);
          }
        })
        .catch(() => {
          // Ignore transient poll errors.
        });
    }, SAVED_INDEX_POLL_MS);

    return () => {
      window.clearInterval(pollId);
    };
  }, [savedIndex?.running, session?.user_id, session?.valid]);

  // Quiet randomized periodic background tick (2.5-3.5 h) while idle with auto-index enabled.
  useEffect(() => {
    const viewerId = session?.valid ? (session.user_id ?? null) : null;
    if (
      !viewerId ||
      !savedIndex?.auto_enabled ||
      activeRun !== null ||
      updatingApp ||
      updateRestarting
    ) {
      return;
    }
    let cancelled = false;
    const tickSeq = sessionCheckSeqRef.current;
    let timerId: number | null = null;
    const scheduleNext = () => {
      const delayMs =
        SAVED_INDEX_BG_MIN_MS + Math.floor(Math.random() * SAVED_INDEX_BG_JITTER_MS);
      timerId = window.setTimeout(() => {
        if (cancelled) {
          return;
        }
        void Promise.resolve(
          triggerSavedIndexTick(
            selectedProfile || null,
            selectedContainer || null
          )
        )
          .then((tickRes) => {
            if (
              !cancelled &&
              mountedRef.current &&
              tickSeq === sessionCheckSeqRef.current &&
              tickRes?.summary &&
              tickRes.summary.viewer_user_id === viewerId
            ) {
              setSavedIndex(tickRes.summary);
            }
          })
          .catch(() => {
            // Silent background tick never interrupts user.
          })
          .finally(() => {
            if (
              !cancelled &&
              mountedRef.current &&
              tickSeq === sessionCheckSeqRef.current
            ) {
              scheduleNext();
            }
          });
      }, delayMs);
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
  }, [
    activeRun,
    savedIndex?.auto_enabled,
    selectedContainer,
    selectedProfile,
    session?.user_id,
    session?.valid,
    updateRestarting,
    updatingApp,
  ]);

  const handleProfileChange = (profileName: string) => {
    sessionCheckSeqRef.current += 1;
    setVerifyingSession(false);
    setSelectedProfile(profileName);
    setSelectedContainer("");
    setSession(null);
    setSavedIndex(null);
    setAuthorHints([]);
    void Promise.resolve(cancelSavedIndex()).catch(() => {
      // Ignore transient cancel failure on profile switch.
    });
  };

  const handleContainerChange = (containerName: string) => {
    sessionCheckSeqRef.current += 1;
    setVerifyingSession(false);
    setSelectedContainer(containerName);
    setSession(null);
    setSavedIndex(null);
    setAuthorHints([]);
    void Promise.resolve(cancelSavedIndex()).catch(() => {
      // Ignore transient cancel failure on container switch.
    });
  };

  const handleSelectTopAuthor = (username: string) => {
    setTargetUsername(username.replace(/^@+/, ""));
    setSubmitError(null);
    targetInputRef.current?.focus();
  };

  const handleTargetFocus = () => {
    const viewerId = session?.valid ? (session.user_id ?? null) : null;
    if (!viewerId) {
      return;
    }
    void Promise.resolve(getSavedIndex(viewerId, ALL_AUTHORS_LIMIT))
      .then((summary) => {
        if (mountedRef.current && sessionUserIdRef.current === viewerId) {
          setAuthorHints(summary.top_authors);
        }
      })
      .catch(() => {
        // The field works without hints.
      });
  };

  const handleToggleAutoIndex = async (enabled: boolean) => {
    const viewerId = session?.valid ? (session.user_id ?? null) : null;
    if (!viewerId || togglingAutoIndex) {
      return;
    }
    setTogglingAutoIndex(true);
    try {
      const updated = await updateSavedIndexSettings(enabled, viewerId);
      if (mountedRef.current && sessionUserIdRef.current === viewerId) {
        setSavedIndex(updated);
      }
    } catch {
      // Keep UI calm on transient settings error.
    } finally {
      if (mountedRef.current) {
        setTogglingAutoIndex(false);
      }
    }
  };

  const handleVerifySession = async () => {
    setActionError(null);
    await runSessionVerify(selectedProfile || null, selectedContainer || null);
  };

  const handleStartRun = async (values: RunFormSubmitValues) => {
    setSubmitError(null);
    setActionError(null);
    try {
      const created = await startRun({
        target_username: values.targetUsername,
        profile: selectedProfile || null,
        container: selectedContainer || null,
        safety_preset: values.safetyPreset,
        verify_after: values.verifyAfter,
        review: values.review,
      });
      setRuns((prev) => upsertRun(prev, created));
      if (created.status === "running") {
        attachToRun(created);
      } else {
        setSelectedReport(created);
      }
    } catch (error) {
      setSubmitError(
        getErrorMessage(error, "Nie udało się rozpocząć operacji.")
      );
    }
  };

  const handleStopRun = async () => {
    if (!activeRun) {
      return;
    }
    setStopping(true);
    setActionError(null);
    try {
      await stopRun(activeRun.run_id);
    } catch (error) {
      setStopping(false);
      setActionError(
        getErrorMessage(error, "Nie udało się wysłać żądania zatrzymania.")
      );
    }
  };

  const handleResumeReport = async () => {
    if (!selectedReport || activeRun) {
      return;
    }
    setActionError(null);
    try {
      const resumed = await resumeRun(
        selectedReport.run_id,
        selectedProfile || null,
        selectedContainer || null
      );
      setRuns((prev) => upsertRun(prev, resumed));
      if (resumed.status === "running") {
        attachToRun(resumed);
      } else {
        setSelectedReport(resumed);
      }
    } catch (error) {
      setActionError(
        getErrorMessage(error, "Nie udało się wznowić operacji.")
      );
    }
  };

  const handleDeleteRun = async (runId: string) => {
    setRunToDelete(null);
    setActionError(null);
    try {
      await deleteRun(runId);
    } catch (error) {
      setActionError(getErrorMessage(error, "Nie udało się usunąć operacji z historii."));
      return;
    }
    const rest = runs.filter((run) => run.run_id !== runId);
    setRuns(rest);
    setPicks(({ [runId]: _deleted, ...others }) => others);
    if (selectedReport?.run_id === runId) {
      setSelectedReport(rest[0] ?? null);
    }
  };

  const handleUnsaveSelected = async (mediaPks: string[]) => {
    if (!selectedReport || activeRun || startingUnsave) {
      return;
    }
    const runId = selectedReport.run_id;
    setActionError(null);
    setStartingUnsave(true);
    try {
      const started = await unsaveSelected(
        runId,
        mediaPks,
        selectedProfile || null,
        selectedContainer || null
      );
      setPicks(({ [runId]: _started, ...rest }) => rest);
      setPickerOpen(false);
      setRuns((prev) => upsertRun(prev, started));
      attachToRun(started);
    } catch (error) {
      setActionError(
        getErrorMessage(error, "Nie udało się rozpocząć usuwania zaznaczonych.")
      );
    } finally {
      setStartingUnsave(false);
    }
  };

  const handleRefreshLinks = async (runId: string, mediaPk: string) => {
    const fresh = await refreshLinks(
      runId,
      mediaPk,
      selectedProfile || null,
      selectedContainer || null
    );
    const replace = (run: RunReport) => (run.run_id === runId ? fresh : run);
    setRuns((prev) => prev.map(replace));
    setSelectedReport((prev) => prev && replace(prev));
  };

  const handleVerifyReport = async () => {
    if (!selectedReport || activeRun) {
      return;
    }
    setActionError(null);
    try {
      const started = await verifyRun(
        selectedReport.run_id,
        selectedProfile || null,
        selectedContainer || null
      );
      setRuns((prev) => upsertRun(prev, started));
      if (started.status === "running") {
        attachToRun(started);
      } else {
        setSelectedReport(started);
      }
    } catch (error) {
      setActionError(
        getErrorMessage(error, "Nie udało się uruchomić weryfikacji read-only.")
      );
    }
  };

  const handleApplyUpdate = async () => {
    if (activeRun !== null || updatingApp || updateRestarting) {
      return;
    }
    setUpdatingApp(true);
    setUpdateError(null);
    setUpdateMessage(null);
    try {
      const result = await applyUpdate();
      if (!mountedRef.current) {
        return;
      }
      setUpdateMessage(result.message);
      if (result.status === "updating") {
        setUpdateRestarting(true);
      } else if (result.status === "manual_required") {
        setUpdateCheck((prev) =>
          prev
            ? {
                ...prev,
                can_self_update: false,
                release_url: result.release_url ?? prev.release_url,
              }
            : prev
        );
      }
    } catch (error) {
      if (!mountedRef.current) {
        return;
      }
      setUpdateError(
        getErrorMessage(
          error,
          "Nie udało się pobrać lub zainstalować aktualizacji."
        )
      );
    } finally {
      if (mountedRef.current) {
        setUpdatingApp(false);
      }
    }
  };

  const handleDismissUpdate = () => {
    if (updatingApp || updateRestarting) {
      return;
    }
    if (
      updateCheck?.status === "update_available" &&
      updateCheck.latest_version
    ) {
      setDismissedVersion(updateCheck.latest_version);
    }
    if (updateCheck?.status === "error") {
      setErrorDismissed(true);
    }
    setUpdateError(null);
    setUpdateMessage(null);
  };

  // The app window is a browser without the user's sign-in, so posts open in Firefox.
  const handlePostLink = (event: MouseEvent<HTMLElement>) => {
    const url = (event.target as Element).closest("a")?.href ?? "";
    const isRightClick = event.button === 2;
    if (isRightClick || !url.startsWith("https://www.instagram.com/")) {
      return;
    }
    event.preventDefault();
    setActionError(null);
    openPost(url, selectedProfile || null).catch((error: unknown) => {
      setActionError(getErrorMessage(error, "Nie udało się otworzyć posta w Firefoksie."));
    });
  };

  const isBusy = activeRun !== null;
  const showPicker = pickerOpen && selectedReport !== null && selectedReport.can_select;
  const isUpdatingOrRestarting = updatingApp || updateRestarting;
  const controlsLocked = isBusy || isUpdatingOrRestarting;
  const sessionInvalid = session !== null && !session.valid;
  const scanOwnerId = selectedReport?.viewer_user_id;
  const accountNote =
    session?.valid && session.user_id && scanOwnerId && scanOwnerId !== session.user_id
      ? `Skan z konta ${
          selectedReport.viewer_username ? `@${selectedReport.viewer_username}` : scanOwnerId
        }. Aby usuwać, weryfikować lub odświeżać linki, przełącz się na nie i kliknij „Sprawdź sesję”.`
      : null;
  const isUpdateDismissed =
    updateCheck?.status === "update_available" &&
    updateCheck.latest_version !== null &&
    dismissedVersion === updateCheck.latest_version;
  const isErrorDismissed = updateCheck?.status === "error" && errorDismissed;
  const visibleUpdateCheck =
    isUpdateDismissed || isErrorDismissed ? null : updateCheck;
  const visibleSavedIndex =
    session?.valid &&
    savedIndex &&
    savedIndex.viewer_user_id === session.user_id
      ? savedIndex
      : null;
  const displaySavedTotal =
    session?.valid
      ? visibleSavedIndex?.total_saved_count ?? session.saved_total_count ?? null
      : null;

  return (
    <div className="desktop-app" onClick={handlePostLink} onAuxClick={handlePostLink}>
      <header className="app-topbar">
        <div className="topbar-left">
          <h1 className="sr-only">Instagram Unsave</h1>
          {appInfo && (
            <span className="version-badge" data-testid="app-version-badge">
              v{appInfo.version.replace(/^v/i, "")}
            </span>
          )}
          {verifyingSession ? (
            <div
              className="session-pill session-pill-checking"
              role="status"
              data-testid="session-checking"
            >
              <span
                className="status-dot status-dot-checking"
                aria-hidden="true"
              />
              <span className="session-pill-text">Sprawdzanie sesji...</span>
            </div>
          ) : session?.valid ? (
            <>
              <div
                className="session-pill session-pill-valid"
                data-testid="session-valid"
              >
                <span className="status-dot status-dot-green" aria-hidden="true" />
                <span className="session-pill-text">
                  Zalogowano: <strong>@{session.username ?? "nieznany"}</strong>
                  {session.user_id ? ` · ${session.user_id}` : ""}
                  {session.container ? ` · ${session.container}` : ""}
                </span>
              </div>
              {displaySavedTotal != null && (
                <span
                  className="saved-count-pill"
                  data-testid="saved-total-count"
                  title="Łączna liczba zapisanych postów z kolekcji Wszystkie posty"
                >
                  {displaySavedTotal.toLocaleString("pl-PL")} zapisanych
                </span>
              )}
            </>
          ) : session ? (
            <div
              className="session-pill session-pill-invalid"
              data-testid="session-invalid"
            >
              <span className="status-dot status-dot-red" aria-hidden="true" />
              <span className="session-pill-text">Brak aktywnej sesji</span>
            </div>
          ) : null}
        </div>

        <div className="topbar-actions">
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={checkingUpdate || isUpdatingOrRestarting}
            onClick={() => void runUpdateCheck(true)}
          >
            {checkingUpdate ? "Sprawdzanie..." : "Sprawdź aktualizacje"}
          </button>
        </div>
      </header>

      {showPicker && (
        <SelectionView
          key={selectedReport.run_id}
          report={selectedReport}
          selected={
            picks[selectedReport.run_id] ??
            selectedReport.remaining_items.map((item) => item.media_pk)
          }
          busy={controlsLocked || startingUnsave}
          error={actionError}
          accountNote={accountNote}
          onSelectedChange={(mediaPks) =>
            setPicks((prev) => ({ ...prev, [selectedReport.run_id]: mediaPks }))
          }
          onBack={() => {
            setPickerOpen(false);
            setActionError(null);
          }}
          onUnsave={(mediaPks) => void handleUnsaveSelected(mediaPks)}
          onRefreshLinks={(mediaPk) => handleRefreshLinks(selectedReport.run_id, mediaPk)}
        />
      )}

      {/* The form loses its tempo and verification settings when it is unmounted. */}
      <main className="desktop-main" hidden={showPicker}>
        <div className="desktop-container">
          <UpdateBanner
            appInfo={appInfo}
            updateCheck={visibleUpdateCheck}
            checking={checkingUpdate}
            updating={isUpdatingOrRestarting}
            updateMessage={updateMessage}
            updateError={updateError}
            scanActive={isBusy}
            onCheck={() => void runUpdateCheck(true)}
            onApply={() => void handleApplyUpdate()}
            onDismiss={handleDismissUpdate}
          />

          <div className="command-panel">
            <SessionPanel
              profiles={profiles}
              loadingProfiles={loadingProfiles}
              profilesError={profilesError}
              selectedProfile={selectedProfile}
              selectedContainer={selectedContainer}
              session={session}
              verifying={verifyingSession}
              disabled={controlsLocked}
              onProfileChange={handleProfileChange}
              onContainerChange={handleContainerChange}
              onVerify={() => void handleVerifySession()}
            />

            <hr className="panel-divider" />

            <RunForm
              disabled={controlsLocked}
              sessionInvalid={sessionInvalid}
              submitError={submitError}
              targetUsername={targetUsername}
              onTargetUsernameChange={setTargetUsername}
              targetInputRef={targetInputRef}
              authorHints={authorHints}
              onTargetFocus={handleTargetFocus}
              onStart={(values) => void handleStartRun(values)}
            />
          </div>

          {visibleSavedIndex && (
            <TopAuthorsPanel
              summary={visibleSavedIndex}
              disabled={controlsLocked}
              togglingAuto={togglingAutoIndex}
              onSelectAuthor={handleSelectTopAuthor}
              onToggleAuto={(enabled) => void handleToggleAutoIndex(enabled)}
            />
          )}

          {actionError && (
            <div className="inline-alert inline-alert-error" role="alert">
              {actionError}
            </div>
          )}

          {activeRun && (
            <LiveProgress
              targetUsername={activeRun.target_username}
              phase={liveEvent?.phase ?? activeRun.phase}
              message={liveEvent?.message ?? ""}
              scannedPosts={liveEvent?.scanned_posts ?? activeRun.scanned_posts}
              scannedReels={liveEvent?.scanned_reels ?? activeRun.scanned_reels}
              detectedSaved={
                liveEvent?.detected_saved ?? activeRun.initial_saved.total
              }
              unsavedCount={
                liveEvent?.unsaved_count ?? activeRun.unsaved_items.length
              }
              failedCount={
                liveEvent?.failed_count ??
                activeRun.remaining_items.filter(
                  (item) => item.status !== "detected_not_attempted"
                ).length
              }
              cooldownSeconds={liveEvent?.cooldown_seconds ?? null}
              stopping={stopping}
              onStop={() => void handleStopRun()}
            />
          )}

          {runs.length > 0 && (
            <section className="history-strip" aria-label="Ostatnie operacje">
              <div className="history-strip-head">
                <h2 className="history-strip-title">Historia ({runs.length})</h2>
              </div>
              <ul className="history-chips">
                {runs.map((run) => {
                  const badge = getHistoryBadge(run);
                  const isSelected = selectedReport?.run_id === run.run_id;
                  return (
                    <li key={run.run_id} className="history-item">
                      <button
                        type="button"
                        className={`history-chip${
                          isSelected ? " history-chip-selected" : ""
                        }`}
                        onClick={() => setSelectedReport(run)}
                      >
                        <span className="history-username">
                          @{run.target_username}
                        </span>
                        <span className="history-counts">
                          {run.initial_saved.total}→{run.current_saved.total}
                        </span>
                        <span className={badge.className}>{badge.label}</span>
                      </button>
                      {run.run_id !== activeRun?.run_id && (
                        <button
                          type="button"
                          className="history-delete"
                          title="Usuń z historii"
                          aria-label={`Usuń z historii: ${run.target_username}`}
                          onClick={() => setRunToDelete(run)}
                        >
                          ×
                        </button>
                      )}
                    </li>
                  );
                })}
              </ul>
              {runToDelete && (
                <div className="history-confirm">
                  <span>
                    Usunąć z historii <strong>@{runToDelete.target_username}</strong>
                    {runToDelete.created_at &&
                      ` z ${new Date(runToDelete.created_at).toLocaleString("pl-PL", {
                        dateStyle: "short",
                        timeStyle: "short",
                      })}`}
                    ? Zniknie lista znalezionych postów i galeria. Indeks autorów i zapisane na
                    Instagramie zostają.
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm"
                    autoFocus
                    onClick={() => setRunToDelete(null)}
                  >
                    Anuluj
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => void handleDeleteRun(runToDelete.run_id)}
                  >
                    Usuń
                  </button>
                </div>
              )}
            </section>
          )}

          {selectedReport && (
            <ResultReport
              report={selectedReport}
              busy={controlsLocked}
              accountNote={accountNote}
              onResume={() => void handleResumeReport()}
              onVerify={() => void handleVerifyReport()}
              onSelect={() => {
                setActionError(null);
                setPickerOpen(true);
              }}
            />
          )}

        </div>
      </main>
    </div>
  );
}
