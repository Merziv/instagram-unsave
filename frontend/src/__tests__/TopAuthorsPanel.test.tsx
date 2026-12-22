import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TopAuthorsPanel } from "../components/TopAuthorsPanel";
import type { SavedIndexSummary } from "../types";

afterEach(() => {
  cleanup();
});

function makeSummary(
  overrides: Partial<SavedIndexSummary> = {}
): SavedIndexSummary {
  return {
    viewer_user_id: "99",
    viewer_username: "logged_user",
    total_saved_count: 26946,
    indexed_count: 300,
    indexed_posts: 210,
    indexed_reels: 90,
    coverage_percent: 1.1,
    auto_enabled: true,
    running: false,
    tail_complete: false,
    requests_last_24h: 6,
    last_batch_at: "2026-12-21T17:00:00Z",
    cooldown_until: null,
    last_error: null,
    top_authors: [
      { username: "creator_a", total: 42, posts: 30, reels: 12 },
      { username: "creator_b", total: 19, posts: 10, reels: 9 },
    ],
    ...overrides,
  };
}

describe("TopAuthorsPanel", () => {
  it("does not promise a first batch when the whole saved list was read and gave nothing", () => {
    render(
      <TopAuthorsPanel
        summary={makeSummary({
          indexed_count: 0,
          tail_complete: true,
          top_authors: [],
          last_batch_at: null,
        })}
        disabled={false}
        togglingAuto={false}
        onSelectAuthor={() => undefined}
        onToggleAuto={() => undefined}
      />
    );
    expect(screen.getByText("Instagram nie podał żadnych zapisanych postów na tym koncie.")).toBeInTheDocument();
    expect(screen.queryByText("pełny indeks")).not.toBeInTheDocument();
    expect(screen.queryByText(/ostatnie/)).not.toBeInTheDocument();
  });

  it("renders coverage, sent requests, clickable author chips, auto-index toggle, and no manual fetch button", async () => {
    const user = userEvent.setup();
    const onSelectAuthor = vi.fn();
    const onToggleAuto = vi.fn();

    render(
      <TopAuthorsPanel
        summary={makeSummary()}
        disabled={false}
        togglingAuto={false}
        onSelectAuthor={onSelectAuthor}
        onToggleAuto={onToggleAuto}
      />
    );

    expect(screen.getByText(/Top autorzy w zapisanych/i)).toBeInTheDocument();
    expect(screen.getByText(/300 \/ 26\s?946/)).toBeInTheDocument();
    expect(screen.getByText(/1,1%/)).toBeInTheDocument();
    // The hour depends on the time zone of the PC.
    expect(
      screen.getByText(/zapytania \(24 h\): 6, ostatnie 2[12]\.12, \d\d:00$/)
    ).toBeInTheDocument();

    // The index has no manual fetch.
    expect(
      screen.queryByRole("button", { name: /Dociągnij/i })
    ).not.toBeInTheDocument();

    const authorBtn = screen.getByRole("button", { name: /@creator_a/i });
    await user.click(authorBtn);
    expect(onSelectAuthor).toHaveBeenCalledWith("creator_a");

    const toggle = screen.getByRole("checkbox", { name: /Auto-indeks/i });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(onToggleAuto).toHaveBeenCalledWith(false);
  });

  it("shows the cooldown note and disables author selection while busy", () => {
    render(
      <TopAuthorsPanel
        summary={makeSummary({
          cooldown_until: "2026-12-22T17:00:00Z",
          last_error: "Limit 429, pauza 24h.",
        })}
        disabled={true}
        togglingAuto={false}
        onSelectAuthor={vi.fn()}
        onToggleAuto={vi.fn()}
      />
    );

    // The hour depends on the time zone of the PC.
    expect(
      screen.getByText(/^Limit 429, pauza 24h\. Wznowienie indeksu: 22\.12, \d\d:00\.$/)
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /@creator_a/i })).toBeDisabled();
  });
});
