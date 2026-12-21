import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "../App";
import * as api from "../api";
import type { RunEvent, RunReport } from "../types";

vi.mock("../api", () => ({
  listProfiles: vi.fn(),
  verifySession: vi.fn(),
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
  mockedApi.listProfiles.mockResolvedValue([
    {
      name: "default-release",
      path: "C:/Users/demo/AppData/Roaming/Mozilla/Firefox/Profiles/abc.default-release",
      is_default: true,
      containers: ["Work", "Personal"],
    },
  ]);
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

    await user.click(screen.getByRole("button", { name: /Sprawdź sesję Firefox/i }));
    await waitFor(() => {
      expect(mockedApi.verifySession).toHaveBeenCalledWith("default-release", null);
    });
    expect(await screen.findByText(/@logged_user/)).toBeInTheDocument();
    expect(screen.getByText(/99/)).toBeInTheDocument();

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

  it("displays clear error when Firefox session verification fails", async () => {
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

    await screen.findByLabelText(/Profil Firefox/i);
    await user.click(screen.getByRole("button", { name: /Sprawdź sesję Firefox/i }));

    expect(
      await screen.findByText(
        "Brak aktywnego ciasteczka sessionid dla instagram.com w profilu Firefox."
      )
    ).toBeInTheDocument();

    expect(screen.getByTestId("session-warning")).toBeInTheDocument();
    await user.type(screen.getByLabelText(/Konto docelowe/i), "someone");
    expect(screen.getByRole("button", { name: /Rozpocznij usuwanie/i })).toBeDisabled();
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
});
