import { useCallback, useEffect, useRef, useState, type JSX } from "react";
import {
  applyUpdate,
  checkForUpdate,
  getAppInfo,
  getRun,
  listProfiles,
  listRuns,
  resumeRun,
  sendHeartbeat,
  startRun,
  stopRun,
  subscribeRunEvents,
  verifyRun,
  verifySession,
} from "./api";
import { LiveProgress } from "./components/LiveProgress";
import { ResultReport } from "./components/ResultReport";
import { RunForm, type RunFormSubmitValues } from "./components/RunForm";
import { SessionPanel } from "./components/SessionPanel";
import { UpdateBanner } from "./components/UpdateBanner";
import type {
  AppInfo,
  FirefoxProfileInfo,
  RunEvent,
  RunReport,
  RunStatus,
  SessionSummary,
  UpdateCheckResult,
} from "./types";

function getErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return fallback;
}

function getHistoryBadge(status: RunStatus): { label: string; className: string } {
  switch (status) {
    case "success":
      return { label: "Sukces", className: "badge badge-success" };
    case "partial_success":
      return { label: "Częściowy sukces", className: "badge badge-partial" };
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

  const [activeRun, setActiveRun] = useState<RunReport | null>(null);
  const [liveEvent, setLiveEvent] = useState<RunEvent | null>(null);
  const [stopping, setStopping] = useState(false);

  const [submitError, setSubmitError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [runs, setRuns] = useState<RunReport[]>([]);
  const [selectedReport, setSelectedReport] = useState<RunReport | null>(null);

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
        setRuns((prev) => upsertRun(prev, finalReport));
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
          // If the SSE connection drops, check whether the run already terminated.
          void getRun(run.run_id)
            .then((latest) => {
              if (latest.status !== "running") {
                finishWithReport(latest);
              }
            })
            .catch(() => {
              // Keep waiting or let user retry/inspect history.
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
      setDismissedVersion(null);
      setErrorDismissed(false);
      setUpdateMessage(null);
    }
    setUpdateError(null);
    setCheckingUpdate(true);
    try {
      const result = await checkForUpdate();
      if (!mountedRef.current || seq !== checkSeqRef.current) {
        return;
      }
      setUpdateCheck(result);
      if (manual && result.status === "up_to_date") {
        const versionLabel = result.current_version
          ? ` (v${result.current_version.replace(/^v/i, "")})`
          : "";
        setUpdateMessage(`Masz już najnowszą wersję aplikacji${versionLabel}.`);
      }
    } catch (error) {
      if (!mountedRef.current || seq !== checkSeqRef.current) {
        return;
      }
      setUpdateError(
        getErrorMessage(error, "Nie udało się sprawdzić aktualizacji.")
      );
    } finally {
      if (mountedRef.current && seq === checkSeqRef.current) {
        setCheckingUpdate(false);
      }
    }
  }, []);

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
  }, [attachToRun, closeStream, runUpdateCheck]);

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

  const handleProfileChange = (profileName: string) => {
    setSelectedProfile(profileName);
    setSelectedContainer("");
    setSession(null);
  };

  const handleContainerChange = (containerName: string) => {
    setSelectedContainer(containerName);
    setSession(null);
  };

  const handleVerifySession = async () => {
    setVerifyingSession(true);
    setActionError(null);
    try {
      const summary = await verifySession(
        selectedProfile || null,
        selectedContainer || null
      );
      setSession(summary);
    } catch (error) {
      setSession({
        valid: false,
        user_id: null,
        username: null,
        profile_name: selectedProfile || null,
        container: selectedContainer || null,
        error: getErrorMessage(
          error,
          "Nie udało się połączyć z backendem podczas sprawdzania sesji."
        ),
      });
    } finally {
      setVerifyingSession(false);
    }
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

  const isBusy = activeRun !== null;
  const sessionInvalid = session !== null && !session.valid;
  const isUpdateDismissed =
    updateCheck?.status === "update_available" &&
    updateCheck.latest_version !== null &&
    dismissedVersion === updateCheck.latest_version;
  const isErrorDismissed = updateCheck?.status === "error" && errorDismissed;
  const visibleUpdateCheck =
    isUpdateDismissed || isErrorDismissed ? null : updateCheck;
  const isUpdatingOrRestarting = updatingApp || updateRestarting;

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="app-header-top">
          <h1 className="app-title">Instagram Unsave</h1>
          <div className="app-version-bar">
            {appInfo && (
              <span className="version-badge" data-testid="app-version-badge">
                v{appInfo.version.replace(/^v/i, "")}
              </span>
            )}
            <button
              type="button"
              className="btn btn-sm"
              disabled={checkingUpdate || isUpdatingOrRestarting}
              onClick={() => void runUpdateCheck(true)}
            >
              {checkingUpdate ? "Sprawdzanie..." : "Sprawdź aktualizacje"}
            </button>
          </div>
        </div>
        <p className="app-subtitle">
          Lokalne narzędzie do bezpiecznego usuwania zapisanych postów i rolek
          wybranego użytkownika z wykorzystaniem aktywnej sesji Firefox.
        </p>
      </header>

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

      <SessionPanel
        profiles={profiles}
        loadingProfiles={loadingProfiles}
        profilesError={profilesError}
        selectedProfile={selectedProfile}
        selectedContainer={selectedContainer}
        session={session}
        verifying={verifyingSession}
        disabled={isBusy}
        onProfileChange={handleProfileChange}
        onContainerChange={handleContainerChange}
        onVerify={() => void handleVerifySession()}
      />

      <RunForm
        disabled={isBusy}
        sessionInvalid={sessionInvalid}
        submitError={submitError}
        onStart={(values) => void handleStartRun(values)}
      />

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
            liveEvent?.failed_count ?? activeRun.remaining_items.length
          }
          cooldownSeconds={liveEvent?.cooldown_seconds ?? null}
          stopping={stopping}
          onStop={() => void handleStopRun()}
        />
      )}

      {selectedReport && (
        <ResultReport
          report={selectedReport}
          busy={isBusy}
          onResume={() => void handleResumeReport()}
          onVerify={() => void handleVerifyReport()}
        />
      )}

      {runs.length > 0 && (
        <section className="card history-card" aria-label="Ostatnie operacje">
          <h2 className="panel-title">Ostatnie operacje</h2>
          <ul className="history-list">
            {runs.map((run) => {
              const badge = getHistoryBadge(run.status);
              const isSelected = selectedReport?.run_id === run.run_id;
              return (
                <li key={run.run_id}>
                  <button
                    type="button"
                    className={`history-row${isSelected ? " history-row-selected" : ""}`}
                    onClick={() => setSelectedReport(run)}
                  >
                    <div className="history-row-main">
                      <span className="history-username">@{run.target_username}</span>
                      <span className="history-counts">
                        Zapisane: {run.initial_saved.total} → {run.current_saved.total}
                      </span>
                    </div>
                    <span className={badge.className}>{badge.label}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        </section>
      )}
    </div>
  );
}
