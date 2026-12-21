import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "../App";
import * as api from "../api";
import type { RunEvent, RunReport, SessionSummary } from "../types";

vi.mock("../api", () => ({
  getAppInfo: vi.fn(),
  sendHeartbeat: vi.fn(),
  checkForUpdate: vi.fn(),
  applyUpdate: vi.fn(),
  listProfiles: vi.fn(),
  verifySession: vi.fn(),
  getSavedIndex: vi.fn(),
  updateSavedIndexSettings: vi.fn(),
  triggerSavedIndexTick: vi.fn(),
  cancelSavedIndex: vi.fn(),
  startRun: vi.fn(),
  listRuns: vi.fn(),
  getRun: vi.fn(),
  stopRun: vi.fn(),
  resumeRun: vi.fn(),
  verifyRun: vi.fn(),
  subscribeRunEvents: vi.fn(),
}));

const mockedApi = vi.mocked(api);

function makeRunningReport(overrides: Partial<RunReport> = {}): RunReport {
  return {
    run_id: "run-100",
    target_username: "target_user",
    target_user_id: "777",
    status: "running",
    phase: "initializing",
    safety_preset: "conservative",
    verify_after: true,
    scanned_posts: 0,
    scanned_reels: 0,
    initial_saved: { total: 0, posts: 0, reels: 0 },
    current_saved: { total: 0, posts: 0, reels: 0 },
    unsaved_items: [],
    remaining_items: [],
    verification: {
      status: "pending",
      verified_saved: null,
      discrepancy_urls: [],
      error: null,
    },
    abort_code: null,
    abort_reason: null,
    resumable: false,
    created_at: "2026-12-21T08:10:00Z",
    updated_at: "2026-12-21T08:10:00Z",
    finished_at: null,
    ...overrides,
  };
}

function makeSuccessReport(overrides: Partial<RunReport> = {}): RunReport {
  return {
    ...makeRunningReport(),
    status: "success",
    phase: "completed",
    scanned_posts: 66,
    scanned_reels: 12,
    initial_saved: { total: 2, posts: 1, reels: 1 },
    current_saved: { total: 0, posts: 0, reels: 0 },
    unsaved_items: [
      {
        media_pk: "pk1",
        code: "POST1",
        kind: "post",
        url: "https://www.instagram.com/p/POST1/",
        initial_saved: true,
        current_saved: false,
        status: "unsaved_verified",
        error_reason: null,
      },
      {
        media_pk: "pk2",
        code: "REEL1",
        kind: "reel",
        url: "https://www.instagram.com/reel/REEL1/",
        initial_saved: true,
        current_saved: false,
        status: "unsaved_verified",
        error_reason: null,
      },
    ],
    remaining_items: [],
    verification: {
      status: "completed",
      verified_saved: { total: 0, posts: 0, reels: 0 },
      scanned_posts: 66,
      scanned_reels: 12,
      discrepancy_urls: [],
      error: null,
      verified_at: "2026-12-21T08:12:00Z",
    },
    finished_at: "2026-12-21T08:12:00Z",
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedApi.getAppInfo.mockResolvedValue({
    version: "0.1.0",
    github_repo: "owner/instagram-unsave",
    is_frozen: false,
    can_self_update: false,
  });
  mockedApi.sendHeartbeat.mockResolvedValue({ ok: true });
  mockedApi.checkForUpdate.mockResolvedValue({
    status: "up_to_date",
    current_version: "0.1.0",
    latest_version: "0.1.0",
    release_url: null,
    release_notes: null,
    asset_name: null,
    asset_size: null,
    download_url: null,
    checksum_url: null,
    can_self_update: false,
    error: null,
  });
  mockedApi.listProfiles.mockResolvedValue([
    {
      name: "default-release",
      path: "C:/Users/demo/AppData/Roaming/Mozilla/Firefox/Profiles/abc.default-release",
      is_default: true,
      containers: ["Work", "Personal"],
    },
  ]);
  mockedApi.verifySession.mockResolvedValue({
    valid: true,
    user_id: "99",
    username: "logged_user",
    profile_name: "default-release",
    container: null,
    saved_total_count: null,
    error: null,
  });
  mockedApi.getSavedIndex.mockResolvedValue({
    viewer_user_id: "99",
    viewer_username: "logged_user",
    total_saved_count: null,
    indexed_count: 0,
    indexed_posts: 0,
    indexed_reels: 0,
    coverage_percent: null,
    auto_enabled: true,
    running: false,
    tail_complete: false,
    cursor_expired: false,
    requests_last_24h: 0,
    daily_limit: 30,
    last_batch_at: null,
    cooldown_until: null,
    last_error: null,
    top_authors: [],
  });
  mockedApi.updateSavedIndexSettings.mockImplementation(async (autoEnabled) => ({
    viewer_user_id: "99",
    viewer_username: "logged_user",
    total_saved_count: null,
    indexed_count: 0,
    indexed_posts: 0,
    indexed_reels: 0,
    coverage_percent: null,
    auto_enabled: autoEnabled,
    running: false,
    tail_complete: false,
    cursor_expired: false,
    requests_last_24h: 0,
    daily_limit: 30,
    last_batch_at: null,
    cooldown_until: null,
    last_error: null,
    top_authors: [],
  }));
  mockedApi.triggerSavedIndexTick.mockResolvedValue({
    started: false,
    reason: "min_batch_gap",
    summary: null,
  });
  mockedApi.cancelSavedIndex.mockResolvedValue({ cancelled: true });
  mockedApi.listRuns.mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

describe("App", () => {
  it("loads Firefox profiles, verifies session, starts run, streams SSE progress, and displays final ResultReport", async () => {
    const user = userEvent.setup();
    let capturedOnEvent: ((event: RunEvent) => void) | null = null;
    const unsubscribe = vi.fn();

    mockedApi.verifySession.mockResolvedValue({
      valid: true,
      user_id: "99",
      username: "logged_user",
      profile_name: "default-release",
      container: null,
      error: null,
    });
    mockedApi.startRun.mockResolvedValue(makeRunningReport());
    mockedApi.subscribeRunEvents.mockImplementation((_runId, onEvent) => {
      capturedOnEvent = onEvent;
      return unsubscribe;
    });

    render(<App />);

    const profileSelect = await screen.findByLabelText(/Profil Firefox/i);
    expect(profileSelect).toHaveValue("default-release");

    const containerSelect = screen.getByLabelText(/Kontener/i);
    expect(within(containerSelect).getByText("Work")).toBeInTheDocument();

    // Automatically verifies default Firefox session on startup
    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledTimes(1);
      expect(mockedApi.verifySession).toHaveBeenCalledWith("default-release", null);
    });
    expect(await screen.findByText(/@logged_user/)).toBeInTheDocument();
    expect(screen.getByText(/99/)).toBeInTheDocument();

    // Manual re-check still works
    await user.click(screen.getByRole("button", { name: /Sprawdź sesję/i }));
    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledTimes(2);
    });

    const targetInput = screen.getByLabelText(/Konto docelowe/i);
    await user.type(targetInput, "@target_user");
    await user.click(screen.getByRole("button", { name: /Rozpocznij usuwanie/i }));

    await waitFor(() => {
      expect(mockedApi.startRun).toHaveBeenCalledWith({
        target_username: "@target_user",
        profile: "default-release",
        container: null,
        safety_preset: "conservative",
        verify_after: true,
      });
    });

    expect(mockedApi.subscribeRunEvents).toHaveBeenCalledWith(
      "run-100",
      expect.any(Function),
      expect.any(Function)
    );
    expect(capturedOnEvent).not.toBeNull();

    // Deliver progress SSE event
    act(() => {
      capturedOnEvent?.({
        run_id: "run-100",
        event_type: "progress",
        phase: "scanning_posts",
        status: "running",
        message: "Skanowanie strony postów...",
        scanned_posts: 33,
        scanned_reels: 0,
        detected_saved: 2,
        unsaved_count: 1,
        failed_count: 0,
        cooldown_seconds: null,
        report: null,
      });
    });

    expect(screen.getByText("Skanowanie postów")).toBeInTheDocument();
    const counters = screen.getByTestId("live-counters");
    expect(within(counters).getByText("33")).toBeInTheDocument();

    // Deliver cooldown SSE event
    act(() => {
      capturedOnEvent?.({
        run_id: "run-100",
        event_type: "cooldown",
        phase: "cooldown",
        status: "running",
        message: "Przerwa bezpieczeństwa (ochrona przed rate limit)...",
        scanned_posts: 66,
        scanned_reels: 0,
        detected_saved: 2,
        unsaved_count: 2,
        failed_count: 0,
        cooldown_seconds: 28,
        report: null,
      });
    });

    const cooldownBanner = screen.getByTestId("cooldown-banner");
    expect(within(cooldownBanner).getByText(/28\s*s/i)).toBeInTheDocument();
    expect(
      within(cooldownBanner).getByText(/ochrona przed rate limit/i)
    ).toBeInTheDocument();

    // Deliver done SSE event with final ResultReport
    const finalReport = makeSuccessReport();
    act(() => {
      capturedOnEvent?.({
        run_id: "run-100",
        event_type: "done",
        phase: "completed",
        status: "success",
        message: "Zakończono pomyślnie",
        scanned_posts: 66,
        scanned_reels: 12,
        detected_saved: 2,
        unsaved_count: 2,
        failed_count: 0,
        cooldown_seconds: null,
        report: finalReport,
      });
    });

    const reportSection = screen.getByLabelText("Raport operacji");
    expect(within(reportSection).getByText("Sukces")).toBeInTheDocument();
    const greenGroup = within(reportSection).getByTestId("green-group");
    const links = within(greenGroup).getAllByRole("link");
    expect(links).toHaveLength(2);
    expect(links[0]).toHaveClass("link-green");
    expect(links[1]).toHaveClass("link-green");
    expect(unsubscribe).toHaveBeenCalled();
  });

  it("automatically checks session on startup and displays clear error when not logged in", async () => {
    const user = userEvent.setup();
    mockedApi.verifySession.mockResolvedValue({
      valid: false,
      user_id: null,
      username: null,
      profile_name: "default-release",
      container: null,
      error: "Brak aktywnego ciasteczka sessionid dla instagram.com w profilu Firefox.",
    });

    render(<App />);

    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledWith("default-release", null);
    });

    expect(await screen.findByTestId("session-invalid")).toHaveTextContent(
      "Brak aktywnej sesji"
    );
    expect(
      await screen.findByText(
        "Brak aktywnego ciasteczka sessionid dla instagram.com w profilu Firefox."
      )
    ).toBeInTheDocument();

    await user.type(screen.getByLabelText(/Konto docelowe/i), "someone");
    expect(screen.getByRole("button", { name: /Rozpocznij usuwanie/i })).toBeDisabled();
  });

  it("shows checking status on startup and ignores stale result after profile switch", async () => {
    const user = userEvent.setup();
    mockedApi.listProfiles.mockResolvedValue([
      {
        name: "default-release",
        path: "C:/Users/demo/AppData/Roaming/Mozilla/Firefox/Profiles/abc.default-release",
        is_default: true,
        containers: [],
      },
      {
        name: "work-profile",
        path: "C:/Users/demo/AppData/Roaming/Mozilla/Firefox/Profiles/xyz.work-profile",
        is_default: false,
        containers: [],
      },
    ]);

    let resolveStartupCheck!: (value: SessionSummary) => void;
    mockedApi.verifySession.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStartupCheck = resolve;
        })
    );

    render(<App />);

    expect(await screen.findByTestId("session-checking")).toHaveTextContent(
      "Sprawdzanie sesji..."
    );

    // Switch profile before startup check resolves
    await user.selectOptions(screen.getByLabelText(/Profil Firefox/i), "work-profile");
    expect(screen.queryByTestId("session-checking")).not.toBeInTheDocument();

    // Late startup response for default-release must be ignored
    act(() => {
      resolveStartupCheck({
        valid: true,
        user_id: "55",
        username: "stale_user",
        profile_name: "default-release",
        container: null,
        error: null,
      });
    });

    await waitFor(() => {
      expect(screen.queryByTestId("session-valid")).not.toBeInTheDocument();
    });
    expect(screen.queryByText(/@stale_user/)).not.toBeInTheDocument();
  });

  it("allows inspecting recent history, resuming a partial run, and safely stopping an active run", async () => {
    const user = userEvent.setup();
    const partialReport = makeSuccessReport({
      run_id: "run-prev",
      target_username: "old_creator",
      status: "partial_success",
      phase: "aborted",
      current_saved: { total: 1, posts: 0, reels: 1 },
      remaining_items: [
        {
          media_pk: "pk9",
          code: "REEL9",
          kind: "reel",
          url: "https://www.instagram.com/reel/REEL9/",
          initial_saved: true,
          current_saved: true,
          status: "unsave_failed",
          error_reason: "429",
        },
      ],
      verification: {
        status: "skipped_abort",
        verified_saved: null,
        discrepancy_urls: [],
        error: null,
      },
      abort_code: "RATE_LIMITED",
      abort_reason: "Przekroczono limit zapytań.",
      resumable: true,
    });

    mockedApi.listRuns.mockResolvedValue([partialReport]);
    mockedApi.resumeRun.mockResolvedValue(
      makeRunningReport({
        run_id: "run-prev",
        target_username: "old_creator",
        phase: "scanning_reels",
      })
    );
    mockedApi.subscribeRunEvents.mockReturnValue(vi.fn());
    mockedApi.stopRun.mockResolvedValue({ stopped: true });

    render(<App />);

    const historyItem = await screen.findByRole("button", { name: /@old_creator/i });
    await user.click(historyItem);

    const reportSection = screen.getByLabelText("Raport operacji");
    expect(within(reportSection).getByText("Częściowy sukces")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Wznów od punktu zatrzymania/i }));

    await waitFor(() => {
      expect(mockedApi.resumeRun).toHaveBeenCalledWith("run-prev", "default-release", null);
    });

    const stopBtn = await screen.findByRole("button", { name: /Zatrzymaj bezpiecznie/i });
    await user.click(stopBtn);
    await waitFor(() => {
      expect(mockedApi.stopRun).toHaveBeenCalledWith("run-prev");
    });
  });

  it("displays version badge, sends periodic heartbeats, handles dismiss + manual update check, and applies only on click", async () => {
    const user = userEvent.setup();
    const intervalCallbacks: Array<() => void> = [];
    const setIntervalSpy = vi
      .spyOn(window, "setInterval")
      .mockImplementation(((cb: TimerHandler) => {
        if (typeof cb === "function") {
          intervalCallbacks.push(cb as () => void);
        }
        return 42 as unknown as number;
      }) as typeof window.setInterval);
    const clearIntervalSpy = vi.spyOn(window, "clearInterval");

    mockedApi.getAppInfo.mockResolvedValue({
      version: "0.1.0",
      github_repo: "owner/instagram-unsave",
      is_frozen: true,
      can_self_update: true,
    });
    mockedApi.checkForUpdate.mockResolvedValue({
      status: "update_available",
      current_version: "0.1.0",
      latest_version: "0.2.0",
      release_url: "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0",
      release_notes: "Nowe wydanie.",
      asset_name: "InstagramUnsave-v0.2.0.exe",
      asset_size: 12_000_000,
      download_url: "https://example.com/app.exe",
      checksum_url: "https://example.com/SHA256SUMS.txt",
      can_self_update: true,
      error: null,
    });
    mockedApi.applyUpdate.mockResolvedValue({
      status: "updating",
      target_version: "0.2.0",
      message: "Pobrano i zweryfikowano wersję v0.2.0. Aplikacja uruchomi się ponownie...",
      release_url: "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0",
    });

    try {
      const { unmount } = render(<App />);

      expect(await screen.findByTestId("app-version-badge")).toHaveTextContent("v0.1.0");
      expect(await screen.findByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();

      // Never auto-applies update without explicit user click
      expect(mockedApi.applyUpdate).not.toHaveBeenCalled();

      // Heartbeat sent immediately on mount and registered at 5000ms interval
      expect(mockedApi.sendHeartbeat).toHaveBeenCalledTimes(1);
      expect(setIntervalSpy).toHaveBeenCalledWith(expect.any(Function), 5000);
      act(() => {
        intervalCallbacks.forEach((cb) => cb());
      });
      expect(mockedApi.sendHeartbeat).toHaveBeenCalledTimes(2);

      // Dismiss hides the banner for the session
      await user.click(screen.getByRole("button", { name: /Później/i }));
      expect(
        screen.queryByText(/Dostępna nowa wersja v0\.2\.0/i)
      ).not.toBeInTheDocument();

      // Manual check clears dismissal and re-checks
      await user.click(screen.getByRole("button", { name: /Sprawdź aktualizacje/i }));
      await waitFor(() => {
        expect(mockedApi.checkForUpdate).toHaveBeenCalledTimes(2);
      });
      expect(await screen.findByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();

      // Explicit user click triggers applyUpdate and displays confirmation
      await user.click(screen.getByRole("button", { name: /Pobierz i zaktualizuj/i }));
      await waitFor(() => {
        expect(mockedApi.applyUpdate).toHaveBeenCalledTimes(1);
      });
      expect(
        await screen.findByText(
          "Pobrano i zweryfikowano wersję v0.2.0. Aplikacja uruchomi się ponownie..."
        )
      ).toBeInTheDocument();

      unmount();
      expect(clearIntervalSpy).toHaveBeenCalledWith(42);
    } finally {
      setIntervalSpy.mockRestore();
      clearIntervalSpy.mockRestore();
    }
  });

  it("tolerates offline update/app-info/heartbeat failures without blocking Firefox session or scanning", async () => {
    const user = userEvent.setup();
    mockedApi.getAppInfo.mockRejectedValue(new Error("Offline app info"));
    mockedApi.sendHeartbeat.mockRejectedValue(new Error("Heartbeat offline"));
    mockedApi.checkForUpdate.mockRejectedValue(
      new Error("Nie udało się połączyć z GitHub.")
    );
    mockedApi.verifySession.mockResolvedValue({
      valid: true,
      user_id: "123",
      username: "offline_tester",
      profile_name: "default-release",
      container: null,
      error: null,
    });
    mockedApi.startRun.mockResolvedValue(makeRunningReport());
    mockedApi.subscribeRunEvents.mockReturnValue(vi.fn());

    render(<App />);

    // Background startup check stays quiet when offline (no unasked error banner)
    const profileSelect = await screen.findByLabelText(/Profil Firefox/i);
    expect(profileSelect).toHaveValue("default-release");
    expect(
      screen.queryByText(/Nie udało się połączyć z GitHub\./i)
    ).not.toBeInTheDocument();

    // Clicking manual update check surfaces the non-blocking error notice
    await user.click(screen.getByRole("button", { name: /Sprawdź aktualizacje/i }));
    expect(
      await screen.findByText(/Nie udało się połączyć z GitHub\./i)
    ).toBeInTheDocument();

    // Firefox profiles and automatic session verification still work normally
    expect(await screen.findByText(/@offline_tester/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Sprawdź sesję/i }));
    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledTimes(2);
    });

    // Starting a scan is NOT blocked by update failure
    await user.type(screen.getByLabelText(/Konto docelowe/i), "target_user");
    await user.click(screen.getByRole("button", { name: /Rozpocznij usuwanie/i }));
    await waitFor(() => {
      expect(mockedApi.startRun).toHaveBeenCalledTimes(1);
    });
  });

  it("disables Pobierz i zaktualizuj in App while a scan is actively running", async () => {
    const user = userEvent.setup();
    mockedApi.getAppInfo.mockResolvedValue({
      version: "0.1.0",
      github_repo: "owner/instagram-unsave",
      is_frozen: true,
      can_self_update: true,
    });
    mockedApi.checkForUpdate.mockResolvedValue({
      status: "update_available",
      current_version: "0.1.0",
      latest_version: "0.2.0",
      release_url: "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0",
      release_notes: null,
      asset_name: "InstagramUnsave-v0.2.0.exe",
      asset_size: 12_000_000,
      download_url: "https://example.com/app.exe",
      checksum_url: "https://example.com/SHA256SUMS.txt",
      can_self_update: true,
      error: null,
    });
    mockedApi.startRun.mockResolvedValue(makeRunningReport());
    mockedApi.subscribeRunEvents.mockReturnValue(vi.fn());

    render(<App />);

    const applyBtn = await screen.findByRole("button", {
      name: /Pobierz i zaktualizuj/i,
    });
    expect(applyBtn).toBeEnabled();

    await user.type(screen.getByLabelText(/Konto docelowe/i), "target_user");
    await user.click(screen.getByRole("button", { name: /Rozpocznij usuwanie/i }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /Pobierz i zaktualizuj/i })
      ).toBeDisabled();
    });
    expect(
      screen.getByText(/Zatrzymaj skanowanie przed aktualizacją/i)
    ).toBeInTheDocument();
  });

  it("displays topbar saved total count, triggers startup index tick, and fills target username on author click", async () => {
    const user = userEvent.setup();
    mockedApi.verifySession.mockResolvedValue({
      valid: true,
      user_id: "99",
      username: "logged_user",
      profile_name: "default-release",
      container: null,
      saved_total_count: 26946,
      error: null,
    });
    mockedApi.getSavedIndex.mockResolvedValue({
      viewer_user_id: "99",
      viewer_username: "logged_user",
      total_saved_count: 26946,
      indexed_count: 300,
      indexed_posts: 200,
      indexed_reels: 100,
      coverage_percent: 1.1,
      auto_enabled: true,
      running: false,
      tail_complete: false,
      cursor_expired: false,
      requests_last_24h: 6,
      daily_limit: 30,
      last_batch_at: "2026-12-21T17:00:00Z",
      cooldown_until: null,
      last_error: null,
      top_authors: [{ username: "creator_top", total: 42, posts: 30, reels: 12 }],
    });
    mockedApi.triggerSavedIndexTick.mockResolvedValue({
      started: false,
      reason: "min_batch_gap",
      summary: null,
    });

    render(<App />);

    const countPill = await screen.findByTestId("saved-total-count");
    expect(countPill).toHaveTextContent(/26\s?946 zapisanych/);

    await waitFor(() => {
      expect(mockedApi.triggerSavedIndexTick).toHaveBeenCalledWith(
        "default-release",
        null
      );
    });

    const authorBtn = await screen.findByRole("button", { name: /@creator_top/i });
    await user.click(authorBtn);
    expect(screen.getByLabelText(/Konto docelowe/i)).toHaveValue("creator_top");
  });

  it("clears previous account saved index when switching Firefox profile", async () => {
    const user = userEvent.setup();
    mockedApi.listProfiles.mockResolvedValue([
      {
        name: "default-release",
        path: "C:/Profiles/default-release",
        is_default: true,
        containers: [],
      },
      {
        name: "second-profile",
        path: "C:/Profiles/second-profile",
        is_default: false,
        containers: [],
      },
    ]);
    mockedApi.verifySession.mockResolvedValue({
      valid: true,
      user_id: "99",
      username: "logged_user",
      profile_name: "default-release",
      container: null,
      saved_total_count: 150,
      error: null,
    });
    mockedApi.getSavedIndex.mockResolvedValue({
      viewer_user_id: "99",
      viewer_username: "logged_user",
      total_saved_count: 150,
      indexed_count: 50,
      indexed_posts: 40,
      indexed_reels: 10,
      coverage_percent: 33.3,
      auto_enabled: true,
      running: false,
      tail_complete: false,
      cursor_expired: false,
      requests_last_24h: 1,
      daily_limit: 30,
      last_batch_at: null,
      cooldown_until: null,
      last_error: null,
      top_authors: [{ username: "alice_only", total: 12, posts: 12, reels: 0 }],
    });

    render(<App />);
    expect(await screen.findByRole("button", { name: /@alice_only/i })).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText(/Profil Firefox/i), "second-profile");
    expect(mockedApi.cancelSavedIndex).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /@alice_only/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId("saved-total-count")).not.toBeInTheDocument();
  });

  it("awaits getSavedIndex before triggerSavedIndexTick and ignores mismatched-account tick summary", async () => {
    const callOrder: string[] = [];
    let resolveIndex!: (value: Awaited<ReturnType<typeof api.getSavedIndex>>) => void;

    mockedApi.verifySession.mockResolvedValue({
      valid: true,
      user_id: "99",
      username: "logged_user",
      profile_name: "default-release",
      container: null,
      saved_total_count: 50,
      error: null,
    });
    mockedApi.getSavedIndex.mockImplementation(
      () =>
        new Promise((resolve) => {
          callOrder.push("getSavedIndex");
          resolveIndex = resolve;
        })
    );
    mockedApi.triggerSavedIndexTick.mockImplementation(async () => {
      callOrder.push("triggerSavedIndexTick");
      return {
        started: false,
        reason: "cookie_error",
        summary: {
          viewer_user_id: "OTHER_ACCOUNT",
          viewer_username: "stranger",
          total_saved_count: 9999,
          indexed_count: 10,
          indexed_posts: 10,
          indexed_reels: 0,
          coverage_percent: 0.1,
          auto_enabled: true,
          running: false,
          tail_complete: false,
          cursor_expired: false,
          requests_last_24h: 1,
          daily_limit: 30,
          last_batch_at: null,
          cooldown_until: null,
          last_error: null,
          top_authors: [{ username: "leaked_author", total: 10, posts: 10, reels: 0 }],
        },
      };
    });

    render(<App />);

    await waitFor(() => {
      expect(callOrder).toEqual(["getSavedIndex"]);
    });
    // Must not start tick before initial getSavedIndex resolves.
    expect(mockedApi.triggerSavedIndexTick).not.toHaveBeenCalled();

    act(() => {
      resolveIndex({
        viewer_user_id: "99",
        viewer_username: "logged_user",
        total_saved_count: 50,
        indexed_count: 5,
        indexed_posts: 5,
        indexed_reels: 0,
        coverage_percent: 10.0,
        auto_enabled: true,
        running: false,
        tail_complete: false,
        cursor_expired: false,
        requests_last_24h: 1,
        daily_limit: 30,
        last_batch_at: null,
        cooldown_until: null,
        last_error: null,
        top_authors: [{ username: "own_author", total: 5, posts: 5, reels: 0 }],
      });
    });

    await waitFor(() => {
      expect(callOrder).toEqual(["getSavedIndex", "triggerSavedIndexTick"]);
    });

    // Cross-account summary from tick must be ignored; own_author stays visible.
    expect(screen.getByRole("button", { name: /@own_author/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /@leaked_author/i })).not.toBeInTheDocument();
  });
});
