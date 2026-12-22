import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
  unsaveSelected: vi.fn(),
  estimateUnsave: vi.fn(),
  openPost: vi.fn(),
  deleteRun: vi.fn(),
  downloadPost: vi.fn(),
  refreshLinks: vi.fn(),
  getDownloadFolder: vi.fn(() => Promise.resolve({ folder: "D:\\Foto" })),
  chooseDownloadFolder: vi.fn(),
  subscribeRunEvents: vi.fn(),
}));

const mockedApi = vi.mocked(api);

// jsdom has the dialog element but not this method.
HTMLDialogElement.prototype.showModal = function showModal() {
  this.open = true;
};

function makeRunningReport(overrides: Partial<RunReport> = {}): RunReport {
  return {
    run_id: "run-100",
    target_username: "target_user",
    target_user_id: "777",
    status: "running",
    phase: "initializing",
    safety_preset: "conservative",
    verify_after: true,
    review: false,
    can_select: false,
    scanned_posts: 0,
    scanned_reels: 0,
    initial_saved: { total: 0, posts: 0, reels: 0 },
    current_saved: { total: 0, posts: 0, reels: 0 },
    unsaved_items: [],
    remaining_items: [],
    kept_items: [],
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

    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledTimes(1);
      expect(mockedApi.verifySession).toHaveBeenCalledWith("default-release", null);
    });
    expect(await screen.findByText(/@logged_user/)).toBeInTheDocument();
    expect(screen.getByText(/99/)).toBeInTheDocument();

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
        review: false,
      });
    });

    expect(mockedApi.subscribeRunEvents).toHaveBeenCalledWith(
      "run-100",
      expect.any(Function),
      expect.any(Function)
    );
    expect(capturedOnEvent).not.toBeNull();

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
    expect(screen.queryByRole("button", { name: /Usuń z historii/ })).not.toBeInTheDocument();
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

      expect(mockedApi.sendHeartbeat).toHaveBeenCalledTimes(1);
      expect(setIntervalSpy).toHaveBeenCalledWith(expect.any(Function), 5000);
      act(() => {
        intervalCallbacks.forEach((cb) => cb());
      });
      expect(mockedApi.sendHeartbeat).toHaveBeenCalledTimes(2);

      await user.click(screen.getByRole("button", { name: /Później/i }));
      expect(
        screen.queryByText(/Dostępna nowa wersja v0\.2\.0/i)
      ).not.toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: /Sprawdź aktualizacje/i }));
      await waitFor(() => {
        expect(mockedApi.checkForUpdate).toHaveBeenCalledTimes(2);
      });
      expect(await screen.findByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();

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

    await user.click(screen.getByRole("button", { name: /Sprawdź aktualizacje/i }));
    expect(
      await screen.findByText(/Nie udało się połączyć z GitHub\./i)
    ).toBeInTheDocument();

    expect(await screen.findByText(/@offline_tester/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Sprawdź sesję/i }));
    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledTimes(2);
    });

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

  it("opens posts of the report in Firefox, not in the app window", async () => {
    const user = userEvent.setup();
    mockedApi.listRuns.mockResolvedValue([makeSuccessReport()]);
    mockedApi.openPost.mockResolvedValue({ ok: true });
    render(<App />);
    await screen.findByTestId("session-valid");
    await user.click(await screen.findByRole("button", { name: /@target_user/ }));
    const link = screen.getByRole("link", { name: "https://www.instagram.com/reel/REEL1/" });

    // fireEvent returns false when the page itself does not follow the link.
    expect(fireEvent.click(link)).toBe(false);
    expect(mockedApi.openPost).toHaveBeenCalledWith(
      "https://www.instagram.com/reel/REEL1/",
      "default-release"
    );
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 1 }));
    expect(mockedApi.openPost).toHaveBeenCalledTimes(2);
    fireEvent(link, new MouseEvent("auxclick", { bubbles: true, button: 2 }));
    expect(mockedApi.openPost).toHaveBeenCalledTimes(2);
  });

  it("scans for a choice, opens the picker, and unsaves only the picked items", async () => {
    const user = userEvent.setup();
    const found = (pk: string) => ({
      media_pk: pk,
      code: `C${pk}`,
      kind: "post" as const,
      url: `https://www.instagram.com/p/C${pk}/`,
      initial_saved: true,
      current_saved: true,
      status: "detected_not_attempted" as const,
      error_reason: null,
      thumbnail_url: null,
    });
    const waiting = makeRunningReport({
      status: "success",
      phase: "review",
      review: true,
      can_select: true,
      initial_saved: { total: 2, posts: 2, reels: 0 },
      current_saved: { total: 2, posts: 2, reels: 0 },
      kept_items: [found("1"), found("2")],
    });
    mockedApi.startRun.mockResolvedValue(makeRunningReport({ review: true }));
    mockedApi.unsaveSelected.mockResolvedValue(makeRunningReport({ review: true }));
    mockedApi.estimateUnsave.mockResolvedValue({ seconds: 20 });
    let emit: (event: RunEvent) => void = () => undefined;
    mockedApi.subscribeRunEvents.mockImplementation((_id, onEvent) => {
      emit = onEvent;
      return () => undefined;
    });

    render(<App />);
    await screen.findByTestId("session-valid");
    await user.type(screen.getByLabelText("Konto docelowe"), "creator");
    await user.click(screen.getByLabelText("Weryfikuj wynik (read-only)"));
    await user.click(screen.getByRole("button", { name: "Skanuj i wybierz" }));
    expect(mockedApi.startRun).toHaveBeenCalledWith(
      expect.objectContaining({ target_username: "creator", review: true })
    );

    act(() =>
      emit({
        run_id: "run-100",
        event_type: "done",
        phase: "review",
        status: "success",
        message: "",
        scanned_posts: 10,
        scanned_reels: 0,
        detected_saved: 2,
        unsaved_count: 0,
        failed_count: 0,
        cooldown_seconds: null,
        report: waiting,
      })
    );

    mockedApi.openPost.mockRejectedValueOnce(new Error("Nie znaleziono Firefoksa."));
    await user.click((await screen.findAllByRole("link", { name: "Otwórz" }))[0]);
    expect(mockedApi.openPost).toHaveBeenCalledWith(
      "https://www.instagram.com/p/C1/",
      "default-release"
    );
    const picker = screen.getByRole("main", { name: "Wybór postów do usunięcia" });
    expect(await within(picker).findByText("Nie znaleziono Firefoksa.")).toBeVisible();

    await user.click(await screen.findByRole("button", { name: /C2$/ }));
    // Leaving the picker must not lose the choice or the form settings.
    await user.click(screen.getByRole("button", { name: "Wróć" }));
    expect(screen.getByLabelText("Weryfikuj wynik (read-only)")).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Otwórz galerię (2)" }));
    expect(screen.getByText("Zaznaczono 1 z 2")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Usuń zaznaczone (1)" }));
    await user.click(screen.getByRole("button", { name: "Tak, usuń (1)" }));
    expect(mockedApi.unsaveSelected).toHaveBeenCalledExactlyOnceWith(
      "run-100",
      ["2"],
      "default-release",
      null
    );
    expect(await screen.findByLabelText("Postęp operacji na żywo")).toBeInTheDocument();
  });

  it("opens a post in Firefox from the large view and shows the error there", async () => {
    const user = userEvent.setup();
    mockedApi.listRuns.mockResolvedValue([
      makeSuccessReport({
        can_select: true,
        kept_items: [
          {
            media_pk: "1",
            code: "C1",
            kind: "post",
            url: "https://www.instagram.com/p/C1/",
            initial_saved: true,
            current_saved: true,
            status: "detected_not_attempted",
            error_reason: null,
            thumbnail_url: "https://x.fbcdn.net/1.jpg",
          },
        ],
      }),
    ]);
    mockedApi.openPost.mockRejectedValueOnce(new Error("Nie znaleziono Firefoksa."));
    render(<App />);
    await screen.findByTestId("session-valid");
    await user.click(await screen.findByRole("button", { name: /Otwórz galerię/ }));
    await user.click(screen.getByRole("button", { name: "Powiększ" }));

    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("link", { name: "Otwórz w Firefoksie" }));
    expect(mockedApi.openPost).toHaveBeenCalledExactlyOnceWith(
      "https://www.instagram.com/p/C1/",
      "default-release"
    );
    expect(await within(dialog).findByText("Nie znaleziono Firefoksa.")).toBeInTheDocument();
  });

  it("puts refreshed links into the open gallery and keeps the order of the history", async () => {
    const user = userEvent.setup();
    const scan = (thumbnail: string | null) =>
      makeSuccessReport({
        run_id: "run-b",
        can_select: true,
        kept_items: [
          {
            media_pk: "1",
            code: "C1",
            kind: "post",
            url: "https://www.instagram.com/p/C1/",
            initial_saved: true,
            current_saved: true,
            status: "detected_not_attempted",
            error_reason: null,
            thumbnail_url: thumbnail,
          },
        ],
      });
    mockedApi.listRuns.mockResolvedValue([
      makeSuccessReport({ run_id: "run-a", target_username: "first" }),
      scan(null),
    ]);
    mockedApi.refreshLinks.mockResolvedValue(scan("https://x.fbcdn.net/new.jpg"));
    render(<App />);
    await screen.findByTestId("session-valid");
    await user.click(screen.getByRole("button", { name: /@target_user/ }));
    await user.click(screen.getByRole("button", { name: /Otwórz galerię/ }));
    await user.click(screen.getByRole("button", { name: "Odśwież" }));

    expect(mockedApi.refreshLinks).toHaveBeenCalledExactlyOnceWith("run-b", "1", "default-release", null);
    expect(await screen.findByRole("button", { name: "Powiększ" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Wróć/ }));
    const names = screen.getAllByRole("button", { name: /^Usuń z historii/ }).map((b) => b.getAttribute("aria-label"));
    expect(names[0]).toBe("Usuń z historii: first");
  });

  it("keeps the picker open with the choice when unsaving could not start", async () => {
    const user = userEvent.setup();
    mockedApi.listRuns.mockResolvedValue([
      makeRunningReport({
        status: "failed",
        phase: "aborted",
        review: true,
        can_select: true,
        remaining_items: [
          {
            media_pk: "7",
            code: "C7",
            kind: "post",
            url: "https://www.instagram.com/p/C7/",
            initial_saved: true,
            current_saved: true,
            status: "detected_not_attempted",
            error_reason: null,
          },
        ],
      }),
    ]);
    mockedApi.estimateUnsave.mockResolvedValue({ seconds: 20 });
    mockedApi.unsaveSelected.mockRejectedValue(new Error("Inna operacja jest już w toku."));

    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Otwórz galerię (1)" }));
    // Picked before the stop, so it is still picked.
    await user.click(screen.getByRole("button", { name: "Usuń zaznaczone (1)" }));
    await user.click(screen.getByRole("button", { name: "Tak, usuń (1)" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Inna operacja jest już w toku.");
    expect(screen.getByRole("button", { name: "Tak, usuń (1)" })).toBeEnabled();
  });

  it.each([
    { owner: "42", name: "other_user", shown: /Skan z konta @other_user/ },
    { owner: "42", name: null, shown: /Skan z konta 42/ },
    { owner: "99", name: "logged_user", shown: null },
    { owner: null, name: null, shown: null },
  ])("allows unsaving only to the account of the scan: $owner $name", async ({ owner, name, shown }) => {
    const user = userEvent.setup();
    mockedApi.listRuns.mockResolvedValue([
      makeRunningReport({
        status: "failed",
        phase: "aborted",
        review: true,
        can_select: true,
        resumable: true,
        viewer_user_id: owner,
        viewer_username: name,
        unsaved_items: makeSuccessReport().unsaved_items,
        remaining_items: [
          {
            media_pk: "7",
            code: "C7",
            kind: "post",
            url: "https://www.instagram.com/p/C7/",
            initial_saved: true,
            current_saved: true,
            status: "detected_not_attempted",
            error_reason: null,
          },
        ],
      }),
    ]);
    mockedApi.estimateUnsave.mockResolvedValue({ seconds: 20 });
    const expectEnabled = (label: string, enabled: boolean) =>
      expect((screen.getByRole("button", { name: label }) as HTMLButtonElement).disabled).toBe(!enabled);
    const expectNote = () =>
      shown
        ? expect(screen.getAllByText(shown).length).toBeGreaterThan(0)
        : expect(screen.queryByText(/Skan z konta/)).not.toBeInTheDocument();

    render(<App />);
    await screen.findByTestId("session-valid");
    expectNote();
    expectEnabled("Wznów od punktu zatrzymania", !shown);
    expectEnabled("Zweryfikuj ponownie (read-only)", !shown);

    await user.click(screen.getByRole("button", { name: "Otwórz galerię (1)" }));
    const gallery = within(screen.getByRole("main", { name: "Wybór postów do usunięcia" }));
    if (shown) {
      expect(gallery.getByText(shown)).toBeInTheDocument();
    }
    expectEnabled("Usuń zaznaczone (1)", !shown);
    expectEnabled("Usuń wszystkie (1)", !shown);
    expectEnabled("Pobierz zaznaczone (1)", true);
  });

  it("deletes a run from the history only after a confirmation", async () => {
    const user = userEvent.setup();
    mockedApi.listRuns.mockResolvedValue([
      makeSuccessReport({ run_id: "run-a", target_username: "first" }),
      makeSuccessReport({ run_id: "run-b", target_username: "second" }),
    ]);
    mockedApi.deleteRun.mockRejectedValueOnce(new Error("Ta operacja jest w toku."));
    mockedApi.deleteRun.mockResolvedValueOnce({ deleted: true });
    render(<App />);
    expect(await screen.findByText("Raport: @first")).toBeInTheDocument();

    const askToDelete = () => user.click(screen.getByRole("button", { name: "Usuń z historii: first" }));
    await askToDelete();
    expect(screen.getByText(/Indeks autorów i zapisane na Instagramie zostają/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Anuluj" }));
    expect(mockedApi.deleteRun).not.toHaveBeenCalled();

    await askToDelete();
    await user.click(screen.getByRole("button", { name: "Usuń" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Ta operacja jest w toku.");
    expect(screen.getByRole("button", { name: /@first/ })).toBeInTheDocument();

    await askToDelete();
    await user.click(screen.getByRole("button", { name: "Usuń" }));
    expect(await screen.findByText("Raport: @second")).toBeInTheDocument();
    expect(mockedApi.deleteRun).toHaveBeenLastCalledWith("run-a");
    expect(screen.queryByRole("button", { name: /@first/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("offers every indexed author as a hint in the target field", async () => {
    const user = userEvent.setup();
    const { container } = render(<App />);
    await screen.findByTestId("session-valid");
    const summary = await mockedApi.getSavedIndex.mock.results[0]?.value;
    mockedApi.getSavedIndex.mockResolvedValue({
      ...summary,
      top_authors: [{ username: "rare_author", total: 1, posts: 1, reels: 0 }],
    });

    await user.click(screen.getByLabelText("Konto docelowe"));
    await waitFor(() =>
      expect(container.querySelector('datalist option[value="rare_author"]')).not.toBeNull()
    );
    expect(mockedApi.getSavedIndex).toHaveBeenLastCalledWith("99", 10000);
  });
});
