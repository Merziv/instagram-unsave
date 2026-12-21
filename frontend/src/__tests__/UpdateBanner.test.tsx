import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { UpdateBanner } from "../components/UpdateBanner";
import type { AppInfo, UpdateCheckResult } from "../types";

afterEach(() => {
  cleanup();
});

const baseAppInfo: AppInfo = {
  version: "0.1.0",
  github_repo: "owner/instagram-unsave",
  is_frozen: true,
  can_self_update: true,
};

function makeUpdateCheck(
  overrides: Partial<UpdateCheckResult> = {}
): UpdateCheckResult {
  return {
    status: "update_available",
    current_version: "0.1.0",
    latest_version: "0.2.0",
    release_url: "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0",
    release_notes: "Poprawki stabilności i szybsze odświeżanie listy zapisanych.",
    asset_name: "InstagramUnsave-v0.2.0.exe",
    asset_size: 14_500_000,
    download_url:
      "https://github.com/owner/instagram-unsave/releases/download/v0.2.0/InstagramUnsave-v0.2.0.exe",
    checksum_url:
      "https://github.com/owner/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt",
    can_self_update: true,
    error: null,
    ...overrides,
  };
}

describe("UpdateBanner", () => {
  it("renders update_available with self-update button, release notes, GitHub link, and dismiss action", async () => {
    const user = userEvent.setup();
    const onCheck = vi.fn();
    const onApply = vi.fn();
    const onDismiss = vi.fn();

    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck()}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={onCheck}
        onApply={onApply}
        onDismiss={onDismiss}
      />
    );

    expect(screen.getByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();
    expect(screen.getByText(/v0\.1\.0/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Poprawki stabilności i szybsze odświeżanie listy zapisanych\./i)
    ).toBeInTheDocument();

    const releaseLink = screen.getByRole("link", { name: /GitHub/i });
    expect(releaseLink).toHaveAttribute(
      "href",
      "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0"
    );
    expect(releaseLink).toHaveAttribute("target", "_blank");
    expect(releaseLink).toHaveAttribute("rel", "noreferrer");

    const applyBtn = screen.getByRole("button", { name: /Pobierz i zaktualizuj/i });
    expect(applyBtn).toBeEnabled();
    await user.click(applyBtn);
    expect(onApply).toHaveBeenCalledTimes(1);

    const dismissBtn = screen.getByRole("button", { name: /Później/i });
    expect(dismissBtn).toBeEnabled();
    await user.click(dismissBtn);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("shows SHA-256 verification status and disables buttons while updating", () => {
    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck()}
        checking={false}
        updating={true}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    const applyBtn = screen.getByRole("button", {
      name: /Pobieranie i weryfikacja SHA-256\.\.\./i,
    });
    expect(applyBtn).toBeDisabled();
    expect(screen.getByRole("button", { name: /Później/i })).toBeDisabled();
  });

  it("disables Pobierz i zaktualizuj with clear Polish explanation while a scan is active", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();

    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck()}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={true}
        onCheck={vi.fn()}
        onApply={onApply}
        onDismiss={vi.fn()}
      />
    );

    const applyBtn = screen.getByRole("button", { name: /Pobierz i zaktualizuj/i });
    expect(applyBtn).toBeDisabled();
    expect(
      screen.getByText(/Zatrzymaj skanowanie przed aktualizacją/i)
    ).toBeInTheDocument();

    await user.click(applyBtn);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("renders external GitHub link without self-update button when can_self_update is false", () => {
    render(
      <UpdateBanner
        appInfo={{ ...baseAppInfo, is_frozen: false, can_self_update: false }}
        updateCheck={makeUpdateCheck({ can_self_update: false })}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    expect(screen.getByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Pobierz i zaktualizuj/i })
    ).not.toBeInTheDocument();

    const githubLink = screen.getByRole("link", {
      name: /Otwórz wydanie na GitHubie/i,
    });
    expect(githubLink).toHaveAttribute(
      "href",
      "https://github.com/owner/instagram-unsave/releases/tag/v0.2.0"
    );
    expect(githubLink).toHaveAttribute("target", "_blank");
    expect(githubLink).toHaveAttribute("rel", "noreferrer");
    expect(screen.getByRole("button", { name: /Później/i })).toBeEnabled();
  });

  it("returns null when up to date and no message or error is present", () => {
    const { container } = render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck({
          status: "up_to_date",
          latest_version: "0.1.0",
        })}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("renders non-blocking error notice with retry and dismiss actions when update check fails", async () => {
    const user = userEvent.setup();
    const onCheck = vi.fn();
    const onDismiss = vi.fn();

    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck({
          status: "error",
          latest_version: null,
          release_url: null,
          release_notes: null,
          can_self_update: false,
          error: "Brak połączenia z GitHub API.",
        })}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={onCheck}
        onApply={vi.fn()}
        onDismiss={onDismiss}
      />
    );

    expect(screen.getByText(/Brak połączenia z GitHub API\./i)).toBeInTheDocument();
    const retryBtn = screen.getByRole("button", { name: /Spróbuj ponownie/i });
    await user.click(retryBtn);
    expect(onCheck).toHaveBeenCalledTimes(1);

    const dismissBtn = screen.getByRole("button", { name: /Ukryj/i });
    await user.click(dismissBtn);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("renders confirmation message when updateMessage is set", () => {
    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck()}
        checking={false}
        updating={false}
        updateMessage="Pobrano i zweryfikowano wersję v0.2.0. Aplikacja uruchomi się ponownie..."
        updateError={null}
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    expect(
      screen.getByText(
        "Pobrano i zweryfikowano wersję v0.2.0. Aplikacja uruchomi się ponownie..."
      )
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Pobierz i zaktualizuj/i })
    ).not.toBeInTheDocument();
  });

  it("shows inline error inside update_available banner when applying an update fails", () => {
    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck()}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError="Niezgodność sumy kontrolnej SHA-256."
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    expect(screen.getByText(/Dostępna nowa wersja v0\.2\.0/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Niezgodność sumy kontrolnej SHA-256\./i)
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Pobierz i zaktualizuj/i })
    ).toBeEnabled();
  });

  it("trims long release notes with an expand/collapse toggle", async () => {
    const user = userEvent.setup();
    const longNotes =
      "Zmiana 1: " + "A".repeat(260) + " KONIEC_OPISU_ZMIAN";

    render(
      <UpdateBanner
        appInfo={baseAppInfo}
        updateCheck={makeUpdateCheck({ release_notes: longNotes })}
        checking={false}
        updating={false}
        updateMessage={null}
        updateError={null}
        scanActive={false}
        onCheck={vi.fn()}
        onApply={vi.fn()}
        onDismiss={vi.fn()}
      />
    );

    expect(screen.queryByText(/KONIEC_OPISU_ZMIAN/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Pokaż pełny opis zmian/i }));
    expect(screen.getByText(/KONIEC_OPISU_ZMIAN/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Zwiń opis zmian/i }));
    expect(screen.queryByText(/KONIEC_OPISU_ZMIAN/)).not.toBeInTheDocument();
  });
});
