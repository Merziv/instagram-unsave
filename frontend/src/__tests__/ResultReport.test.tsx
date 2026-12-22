import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ResultReport } from "../components/ResultReport";
import type { RunReport } from "../types";

afterEach(() => {
  cleanup();
});

function makeBaseReport(overrides: Partial<RunReport> = {}): RunReport {
  return {
    run_id: "run-001",
    target_username: "example_creator",
    target_user_id: "555",
    status: "success",
    phase: "completed",
    safety_preset: "conservative",
    verify_after: true,
    review: false,
    can_select: false,
    scanned_posts: 120,
    scanned_reels: 15,
    initial_saved: { total: 3, posts: 2, reels: 1 },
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
        code: "POST2",
        kind: "post",
        url: "https://www.instagram.com/p/POST2/",
        initial_saved: true,
        current_saved: false,
        status: "unsaved_verified",
        error_reason: null,
      },
      {
        media_pk: "pk3",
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
    kept_items: [],
    verification: {
      status: "completed",
      verified_saved: { total: 0, posts: 0, reels: 0 },
      scanned_posts: 120,
      scanned_reels: 15,
      discrepancy_urls: [],
      error: null,
      verified_at: "2026-12-21T08:05:00Z",
    },
    abort_code: null,
    abort_reason: null,
    resumable: false,
    created_at: "2026-12-21T08:00:00Z",
    updated_at: "2026-12-21T08:05:00Z",
    finished_at: "2026-12-21T08:05:00Z",
    ...overrides,
  };
}

describe("ResultReport", () => {
  it("renders SUCCESS with all links in green group and verified before/after counts", () => {
    const report = makeBaseReport();
    render(<ResultReport report={report} />);

    expect(screen.getByText("Sukces")).toBeInTheDocument();
    expect(screen.getByText(/Przeskanowano: 120 postów, 15 rolek/i)).toBeInTheDocument();

    const beforeCard = screen.getByTestId("count-before");
    expect(within(beforeCard).getByText("3")).toBeInTheDocument();
    expect(within(beforeCard).getByText("2 posty, 1 rolka")).toBeInTheDocument();

    const afterCard = screen.getByTestId("count-after");
    expect(within(afterCard).getByText("0")).toBeInTheDocument();
    expect(within(afterCard).getByText("0 postów, 0 rolek")).toBeInTheDocument();

    expect(screen.getByText("Zweryfikowano")).toBeInTheDocument();

    const greenGroup = screen.getByTestId("green-group");
    const links = within(greenGroup).getAllByRole("link");
    expect(links).toHaveLength(3);
    for (const link of links) {
      expect(link).toHaveClass("link-green");
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noreferrer");
    }

    expect(screen.queryByTestId("red-group")).not.toBeInTheDocument();
    expect(screen.queryByText(/Powód przerwania/i)).not.toBeInTheDocument();
  });

  it("renders SUCCESS with zero saved items found", () => {
    const report = makeBaseReport({
      initial_saved: { total: 0, posts: 0, reels: 0 },
      current_saved: { total: 0, posts: 0, reels: 0 },
      unsaved_items: [],
      remaining_items: [],
    });
    render(<ResultReport report={report} />);

    expect(screen.getByText("Sukces")).toBeInTheDocument();
    expect(within(screen.getByTestId("count-before")).getByText("0")).toBeInTheDocument();
    expect(within(screen.getByTestId("count-after")).getByText("0")).toBeInTheDocument();
    expect(
      screen.getByText("Brak zapisanych postów ani rolek u tego użytkownika.")
    ).toBeInTheDocument();

    expect(screen.queryByTestId("green-group")).not.toBeInTheDocument();
    expect(screen.queryByTestId("red-group")).not.toBeInTheDocument();
    expect(screen.queryAllByRole("link")).toHaveLength(0);
  });

  it("renders PARTIAL_SUCCESS with green unsaved group, red remaining group, and abort reason", async () => {
    const user = userEvent.setup();
    const onResume = vi.fn();
    const onVerify = vi.fn();
    const report = makeBaseReport({
      status: "partial_success",
      phase: "aborted",
      initial_saved: { total: 2, posts: 1, reels: 1 },
      current_saved: { total: 1, posts: 0, reels: 1 },
      unsaved_items: [
        {
          media_pk: "pk1",
          code: "POST1",
          kind: "post",
          url: "https://www.instagram.com/p/POST1/",
          initial_saved: true,
          current_saved: false,
          status: "unsaved_unverified",
          error_reason: null,
        },
      ],
      remaining_items: [
        {
          media_pk: "pk2",
          code: "REEL2",
          kind: "reel",
          url: "https://www.instagram.com/reel/REEL2/",
          initial_saved: true,
          current_saved: true,
          status: "unsave_failed",
          error_reason: "HTTP 429 rate limit",
        },
      ],
      verification: {
        status: "skipped_abort",
        verified_saved: null,
        discrepancy_urls: [],
        error: null,
      },
      abort_code: "RATE_LIMITED",
      abort_reason: "Przekroczono limit zapytań Instagrama (429).",
      resumable: true,
    });

    render(<ResultReport report={report} onResume={onResume} onVerify={onVerify} />);

    expect(screen.getByText("Częściowy sukces")).toBeInTheDocument();
    expect(screen.getByText("Weryfikacja pominięta")).toBeInTheDocument();

    const abortBox = screen.getByTestId("abort-reason");
    expect(within(abortBox).getByText(/Powód przerwania/i)).toBeInTheDocument();
    expect(
      within(abortBox).getByText("Przekroczono limit zapytań Instagrama (429).")
    ).toBeInTheDocument();

    const greenGroup = screen.getByTestId("green-group");
    const greenLinks = within(greenGroup).getAllByRole("link");
    expect(greenLinks).toHaveLength(1);
    expect(greenLinks[0]).toHaveClass("link-green");
    expect(greenLinks[0]).toHaveAttribute("href", "https://www.instagram.com/p/POST1/");

    const redGroup = screen.getByTestId("red-group");
    const redLinks = within(redGroup).getAllByRole("link");
    expect(redLinks).toHaveLength(1);
    expect(redLinks[0]).toHaveClass("link-red");
    expect(redLinks[0]).toHaveAttribute("href", "https://www.instagram.com/reel/REEL2/");
    expect(within(redGroup).getByText("HTTP 429 rate limit")).toBeInTheDocument();

    const resumeBtn = screen.getByRole("button", { name: /Wznów/i });
    expect(resumeBtn).toBeEnabled();
    await user.click(resumeBtn);
    expect(onResume).toHaveBeenCalledTimes(1);

    const verifyBtn = screen.getByRole("button", { name: /Zweryfikuj ponownie/i });
    expect(verifyBtn).toBeEnabled();
    await user.click(verifyBtn);
    expect(onVerify).toHaveBeenCalledTimes(1);
  });

  it("renders FAILED with detected links in red and explicit abort reason", () => {
    const report = makeBaseReport({
      status: "failed",
      phase: "aborted",
      initial_saved: { total: 1, posts: 1, reels: 0 },
      current_saved: { total: 1, posts: 1, reels: 0 },
      unsaved_items: [],
      remaining_items: [
        {
          media_pk: "pk9",
          code: "FAIL9",
          kind: "post",
          url: "https://www.instagram.com/p/FAIL9/",
          initial_saved: true,
          current_saved: true,
          status: "detected_not_attempted",
          error_reason: "Przerwano przed próbą usunięcia",
        },
      ],
      verification: {
        status: "skipped_abort",
        verified_saved: null,
        discrepancy_urls: [],
        error: null,
      },
      abort_code: "CHECKPOINT_REQUIRED",
      abort_reason: "Instagram wymaga weryfikacji bezpieczeństwa (checkpoint_required).",
      resumable: false,
    });

    render(<ResultReport report={report} />);

    expect(screen.getByText(/Problemy/i)).toBeInTheDocument();
    expect(screen.queryByTestId("green-group")).not.toBeInTheDocument();

    const redGroup = screen.getByTestId("red-group");
    expect(within(redGroup).getByText(/Wykryte do momentu przerwania/i)).toBeInTheDocument();
    const redLinks = within(redGroup).getAllByRole("link");
    expect(redLinks).toHaveLength(1);
    expect(redLinks[0]).toHaveClass("link-red");
    expect(redLinks[0]).toHaveAttribute("href", "https://www.instagram.com/p/FAIL9/");

    const abortBox = screen.getByTestId("abort-reason");
    expect(within(abortBox).getByText(/Powód przerwania/i)).toBeInTheDocument();
    expect(
      within(abortBox).getByText(
        "Instagram wymaga weryfikacji bezpieczeństwa (checkpoint_required)."
      )
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Wznów/i })).not.toBeInTheDocument();
  });

  it("does not call the result verified when the check did not see some unsaved items", () => {
    const report = makeBaseReport();
    report.unsaved_items[1].status = "unsaved_unverified";
    render(<ResultReport report={report} />);

    expect(screen.queryByText("Zweryfikowano")).not.toBeInTheDocument();
    const pill = screen.getByText("Zweryfikowano 2 z 3");
    expect(pill).toHaveClass("verification-pill-discrepancy");
    expect(pill).toHaveAttribute("title", expect.stringContaining("nie ma już na profilu"));
  });

  it("renders verification discrepancies count when read-only check finds still-saved items", () => {
    const report = makeBaseReport({
      status: "partial_success",
      initial_saved: { total: 2, posts: 1, reels: 1 },
      current_saved: { total: 1, posts: 0, reels: 1 },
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
      ],
      remaining_items: [
        {
          media_pk: "pk2",
          code: "REEL_STILL",
          kind: "reel",
          url: "https://www.instagram.com/reel/REEL_STILL/",
          initial_saved: true,
          current_saved: true,
          status: "still_saved",
          error_reason: "Nadal zapisane po weryfikacji",
        },
      ],
      verification: {
        status: "completed",
        verified_saved: { total: 1, posts: 0, reels: 1 },
        discrepancy_urls: ["https://www.instagram.com/reel/REEL_STILL/"],
        error: null,
      },
    });

    render(<ResultReport report={report} />);

    expect(screen.getByText("Wykryto rozbieżności (1)")).toBeInTheDocument();
    expect(screen.getByTestId("red-group")).toBeInTheDocument();
  });

  it("lists items the user left saved apart from the problems", async () => {
    const kept = { ...makeBaseReport().unsaved_items[0], status: "detected_not_attempted" as const };
    render(<ResultReport report={makeBaseReport({ review: true, kept_items: [kept] })} />);
    const link = within(screen.getByTestId("kept-group")).getByText(kept.url);
    expect(link).not.toBeVisible();
    await userEvent.click(screen.getByText("Linki do zostawionych w zapisanych (1)"));
    expect(link).toBeVisible();
    expect(screen.queryByTestId("red-group")).not.toBeInTheDocument();
  });

  it("shows a scan that waits for a choice as waiting, not as finished", async () => {
    const onSelect = vi.fn();
    const kept = { ...makeBaseReport().unsaved_items[0], status: "detected_not_attempted" as const };
    render(
      <ResultReport
        report={makeBaseReport({
          phase: "review",
          review: true,
          can_select: true,
          unsaved_items: [],
          kept_items: [kept],
          verification: { status: "pending", verified_saved: null, discrepancy_urls: [] },
        })}
        onSelect={onSelect}
        onVerify={() => undefined}
      />
    );
    expect(screen.getByText("Do wyboru")).toBeInTheDocument();
    expect(screen.queryByText("Sukces")).not.toBeInTheDocument();
    expect(screen.queryByText(/Brak zapisanych/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Zweryfikuj/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Otwórz galerię (1)" }));
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("does not call found posts left behind before anything was picked", () => {
    const found = { ...makeBaseReport().unsaved_items[0], status: "detected_not_attempted" as const };
    render(
      <ResultReport
        report={makeBaseReport({
          status: "running",
          phase: "scanning_posts",
          review: true,
          unsaved_items: [],
          kept_items: [found],
        })}
      />
    );
    expect(screen.getByText("Linki do zapisanych (1)")).toBeInTheDocument();
    expect(screen.queryByText(/Przeskanowano/)).not.toBeInTheDocument();
    expect(screen.queryByText(/weryfik/i)).not.toBeInTheDocument();
  });
});
