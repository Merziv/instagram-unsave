import "@testing-library/jest-dom/vitest";
import { useState, type JSX } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as api from "../api";
import { formatDuration, SelectionView, type Picks } from "../components/SelectionView";
import type { MediaKind, RunReport, SavedItemRecord } from "../types";

vi.mock("../api", () => ({
  chooseDownloadFolder: vi.fn(),
  downloadPost: vi.fn(),
  estimateUnsave: vi.fn(),
  getDownloadFolder: vi.fn(),
  openDownload: vi.fn(),
}));

// jsdom has the dialog element but not its methods.
HTMLDialogElement.prototype.showModal = function showModal() {
  this.open = true;
};
HTMLDialogElement.prototype.close = function close() {
  this.open = false;
  this.dispatchEvent(new Event("close"));
};

const mockedApi = vi.mocked(api);

function item(pk: string, kind: MediaKind = "post"): SavedItemRecord {
  return {
    media_pk: pk,
    code: `C${pk}`,
    kind,
    url: `https://www.instagram.com/p/C${pk}/`,
    initial_saved: true,
    current_saved: true,
    status: "detected_not_attempted",
    error_reason: null,
    thumbnail_url: `https://x.fbcdn.net/${pk}.jpg`,
  };
}

const report: RunReport = {
  run_id: "run-1",
  target_username: "creator",
  status: "success",
  phase: "review",
  safety_preset: "conservative",
  verify_after: true,
  review: true,
  can_select: true,
  scanned_posts: 40,
  scanned_reels: 5,
  initial_saved: { total: 5, posts: 4, reels: 1 },
  current_saved: { total: 5, posts: 4, reels: 1 },
  unsaved_items: [],
  remaining_items: [],
  kept_items: [item("1"), item("2"), item("3", "reel"), item("4"), item("5")],
  verification: { status: "pending", verified_saved: null, discrepancy_urls: [] },
  abort_code: null,
  abort_reason: null,
  resumable: false,
};

const onUnsave = vi.fn();
const onRefresh = vi.fn<(mediaPk: string) => Promise<SavedItemRecord>>();

function Harness({
  initial = [],
  kept = report.kept_items,
  lockNote = null,
}: {
  initial?: string[];
  kept?: SavedItemRecord[];
  lockNote?: string | null;
}): JSX.Element {
  const [picks, setPicks] = useState<Picks>({ pks: initial, kinds: [] });
  const [refreshed, setRefreshed] = useState<Record<string, SavedItemRecord>>({});
  return (
    <SelectionView
      report={{ ...report, kept_items: kept.map((old) => refreshed[old.media_pk] ?? old) }}
      picks={picks}
      busy={false}
      error={null}
      lockNote={lockNote}
      onPicksChange={setPicks}
      onRefreshLinks={async (mediaPk) => {
        const fresh = await onRefresh(mediaPk);
        setRefreshed((prev) => ({ ...prev, [mediaPk]: fresh }));
      }}
      onBack={() => undefined}
      onUnsave={onUnsave}
    />
  );
}

function selectedCodes(): string[] {
  return screen
    .getAllByRole("button", { pressed: true })
    .map((el) => el.getAttribute("aria-label")?.split(" ").pop() ?? "")
    .filter((code) => code.startsWith("C"));
}

const tile = (code: string) => screen.getByRole("button", { name: new RegExp(`${code}$`) });

beforeEach(() => {
  mockedApi.estimateUnsave.mockResolvedValue({ seconds: 8000 });
  mockedApi.getDownloadFolder.mockResolvedValue({ folder: "D:\\Foto" });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SelectionView", () => {
  it("selects a range with Shift and shows the count and time before anything is sent", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    expect(screen.getByRole("button", { name: /Usuń zaznaczone/ })).toBeDisabled();

    await user.click(tile("C1"));
    await user.keyboard("{Shift>}");
    await user.click(tile("C4"));
    await user.keyboard("{/Shift}");

    expect(selectedCodes()).toEqual(["C1", "C2", "C3", "C4"]);
    expect(screen.getByText("Zaznaczono 4 z 5")).toBeInTheDocument();
    expect(await screen.findByText(/ok\. 2 h 13 min/)).toBeInTheDocument();
    expect(mockedApi.estimateUnsave).toHaveBeenLastCalledWith("run-1", 4);
    expect(onUnsave).not.toHaveBeenCalled();
  });

  it("sends the selected items only after a confirmation, which a changed selection cancels", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["2"]} />);

    await user.click(screen.getByRole("button", { name: "Usuń zaznaczone (1)" }));
    expect(onUnsave).not.toHaveBeenCalled();
    await user.click(tile("C4"));
    expect(screen.queryByRole("button", { name: /^Tak, usuń/ })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Usuń zaznaczone (2)" }));
    await user.click(screen.getByRole("button", { name: "Anuluj" }));
    expect(onUnsave).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Usuń zaznaczone (2)" }));
    await user.click(screen.getByRole("button", { name: "Tak, usuń (2)" }));
    expect(onUnsave).toHaveBeenCalledExactlyOnceWith(["2", "4"]);
  });

  it("applies select all and invert only to the visible kind, and can take all items", async () => {
    const user = userEvent.setup();
    render(<Harness initial={["1"]} />);

    await user.click(screen.getByRole("button", { name: "Rolki (1)" }));
    await user.click(screen.getByRole("button", { name: "Zaznacz wszystkie" }));
    await user.click(screen.getByRole("button", { name: "Wszystkie (5)" }));
    expect(selectedCodes()).toEqual(["C1", "C3"]);

    await user.click(screen.getByRole("button", { name: "Posty (4)" }));
    await user.click(screen.getByRole("button", { name: "Odwróć" }));
    await user.click(screen.getByRole("button", { name: "Wszystkie (5)" }));
    expect(selectedCodes()).toEqual(["C2", "C3", "C4", "C5"]);

    await user.click(screen.getByRole("button", { name: "Usuń wszystkie (5)" }));
    await user.click(screen.getByRole("button", { name: "Tak, usuń (5)" }));
    expect(onUnsave).toHaveBeenCalledExactlyOnceWith(["1", "2", "3", "4", "5"]);
  });

  describe("after select all during a scan", () => {
    const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));

    function renderScan(...found: SavedItemRecord[]) {
      const { rerender } = render(<Harness kept={found} />);
      return (...more: SavedItemRecord[]) => {
        found = [...found, ...more];
        rerender(<Harness kept={found} />);
      };
    }

    it("picks the posts found later, only of the kind that was shown", () => {
      const find = renderScan(item("1"), item("2", "reel"));
      click("Posty (1)");
      click("Zaznacz wszystkie");
      find(item("3"), item("4", "reel"));
      click("Wszystkie (4)");
      expect(selectedCodes()).toEqual(["C1", "C3"]);

      fireEvent.click(tile("C2"));
      find(item("5"), item("6", "reel"));
      expect(selectedCodes()).toEqual(["C1", "C2", "C3", "C5"]);

      click("Zaznacz wszystkie");
      find(item("7"), item("8", "reel"));
      expect(screen.getByText("Zaznaczono 8 z 8")).toBeInTheDocument();
    });

    it.each([
      { step: "unpicking one post", change: () => fireEvent.click(tile("C1")), left: ["C2"] },
      { step: "Odwróć", change: () => click("Odwróć"), left: [] },
      { step: "Wyczyść", change: () => click("Wyczyść"), left: [] },
    ])("stops picking new posts after $step", ({ change, left }) => {
      const find = renderScan(item("1"), item("2"));
      click("Zaznacz wszystkie");
      change();
      find(item("3"), item("4", "reel"));
      expect(selectedCodes()).toEqual(left);
    });
  });

  it("loads images without cookies and keeps a tile usable when its image is gone", async () => {
    const user = userEvent.setup();
    const { container } = render(<Harness />);
    const image = container.querySelector("img");
    expect(image).toHaveAttribute("crossorigin", "anonymous");
    expect(image).toHaveAttribute("referrerpolicy", "no-referrer");
    expect(image).toHaveAttribute("loading", "lazy");

    fireEvent.error(image as HTMLImageElement);
    expect(screen.getByText("Brak zdjęcia")).toBeInTheDocument();
    await user.click(tile("C1"));
    expect(selectedCodes()).toEqual(["C1"]);
    expect(screen.getAllByRole("link", { name: "Otwórz" })[0]).toHaveAttribute(
      "href",
      "https://www.instagram.com/p/C1/"
    );
  });

  it("shows photos one by one in the largest size and lets the user pick there", async () => {
    const user = userEvent.setup();
    const photo = (name: string) => ({
      image: `https://x.fbcdn.net/${name}.jpg`,
      video: null,
      is_video: false,
    });
    render(
      <Harness kept={[item("1"), { ...item("2"), media: [photo("2a"), photo("2b")] }, item("3", "reel")]} />
    );
    const shown = () =>
      within(screen.getByRole("dialog")).getByRole("presentation").getAttribute("src");

    await user.click(screen.getAllByRole("button", { name: "Powiększ" })[0]);
    expect(selectedCodes()).toEqual([]);
    expect(shown()).toBe("https://x.fbcdn.net/1.jpg");
    // A scan of an older version has only the small photo, so the full one can be fetched.
    expect(screen.getByRole("button", { name: "Odśwież link" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Poprzednie" })).toBeDisabled();

    await user.keyboard("{ArrowRight}");
    expect(shown()).toBe("https://x.fbcdn.net/2a.jpg");
    await user.click(screen.getByRole("button", { name: "Następne" }));
    expect(shown()).toBe("https://x.fbcdn.net/2b.jpg");
    expect(screen.getByText(/Zdjęcie 2 z 2/)).toBeInTheDocument();
    // Space picks also right after a click on an arrow.
    await user.keyboard(" ");
    await user.keyboard("{ArrowRight}");
    expect(screen.getByText(/Rolka 3 z 3/)).toHaveTextContent("okładka");
    expect(screen.getByRole("button", { name: "Następne" })).toBeDisabled();
    await user.keyboard("{ArrowLeft}");
    expect(shown()).toBe("https://x.fbcdn.net/2b.jpg");

    await user.click(screen.getByRole("button", { name: "Zamknij" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(selectedCodes()).toEqual(["C2"]);
  });

  it("plays a film in the large view after a click, without taking over the arrows", async () => {
    const user = userEvent.setup();
    const film = (name: string, video: string | null) => ({
      image: `https://x.fbcdn.net/${name}.jpg`,
      video,
      is_video: true,
    });
    render(
      <Harness
        kept={[
          { ...item("1", "reel"), media: [film("a", "https://x.fbcdn.net/a.mp4")] },
          { ...item("2", "reel"), media: [film("b", null)] },
        ]}
      />
    );
    await user.click(screen.getAllByRole("button", { name: "Powiększ" })[0]);
    const dialog = screen.getByRole("dialog");
    const player = () => dialog.querySelector("video");
    expect(player()).toBeNull();

    await user.click(within(dialog).getByRole("button", { name: "Odtwórz film" }));
    expect(player()).toHaveAttribute("src", "https://x.fbcdn.net/a.mp4");
    expect(player()).toHaveAttribute("crossorigin", "anonymous");
    expect(player()).toHaveFocus();
    // Space belongs to the player now.
    await user.keyboard(" ");
    expect(within(dialog).getByRole("button", { name: "Zaznacz" })).toBeInTheDocument();

    fireEvent.error(player() as HTMLVideoElement);
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Nie udało się odtworzyć filmu");
    expect(player()).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Odtwórz film" }));
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();

    await user.keyboard("{ArrowRight}");
    expect(player()).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Odtwórz film" })).not.toBeInTheDocument();
    expect(within(dialog).getByText(/Brak linku do filmu/)).toBeInTheDocument();
    // Coming back does not start the film by itself.
    await user.keyboard("{ArrowLeft}");
    expect(player()).toBeNull();
    await user.keyboard("{ArrowRight}");
    await user.keyboard(" ");
    await user.click(within(dialog).getByRole("button", { name: "Zamknij" }));
    expect(selectedCodes()).toEqual(["C2"]);
  });

  it("says in the large view that the photo link expired", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await user.click(screen.getAllByRole("button", { name: "Powiększ" })[0]);
    const dialog = screen.getByRole("dialog");
    fireEvent.error(within(dialog).getByRole("presentation"));
    expect(within(dialog).getByText(/Link do zdjęcia wygasł/)).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: "Otwórz w Firefoksie" })).toHaveAttribute(
      "href",
      "https://www.instagram.com/p/C1/"
    );
  });

  it("refreshes one expired post from its tile, one post at a time", async () => {
    const user = userEvent.setup();
    let answer: (fresh: SavedItemRecord) => void = () => undefined;
    onRefresh
      .mockRejectedValueOnce(new Error("Instagram nie podał linków do tego posta."))
      .mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    render(<Harness initial={["4"]} />);
    for (const code of ["C1", "C2"]) {
      fireEvent.error(within(tile(code)).getByRole("presentation"));
    }
    const [first, second] = screen.getAllByRole("button", { name: "Odśwież" });

    await user.click(first);
    expect(await screen.findByRole("alert")).toHaveTextContent("Instagram nie podał linków");
    expect(tile("C1")).toHaveTextContent("Brak zdjęcia");

    await user.click(first);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(tile("C1")).toHaveTextContent("Odświeżanie...");
    expect(second).toBeDisabled();
    expect(screen.getByRole("button", { name: "Usuń zaznaczone (1)" })).toBeDisabled();

    // The same link can come back when only the connection was down before.
    await act(async () => answer(item("1")));
    expect(within(tile("C1")).getByRole("presentation")).toHaveAttribute("src", "https://x.fbcdn.net/1.jpg");
    expect(second).toBeEnabled();
    expect(onRefresh.mock.calls).toEqual([["1"], ["1"]]);
    expect(selectedCodes()).toEqual(["C4"]);
  });

  it("does not refresh links of a scan of another account", () => {
    render(<Harness lockNote="Skan z konta @other." />);
    fireEvent.error(within(tile("C1")).getByRole("presentation"));
    expect(screen.getByRole("button", { name: "Odśwież" })).toBeDisabled();
  });

  it("refreshes the shown post in the large view and only when a link is missing", async () => {
    const user = userEvent.setup();
    const slide = (name: string, video: string | null = null) => ({
      image: `https://x.fbcdn.net/${name}.jpg`,
      video,
      is_video: video !== null,
    });
    const film = "https://x.fbcdn.net/b.mp4";
    const full = { ...item("1"), media: [slide("a"), slide("b", film), slide("c")] };
    mockedApi.downloadPost.mockRejectedValueOnce(
      Object.assign(new Error("Link do pliku wygasł."), { status: 410 })
    );
    render(<Harness kept={[full, item("2", "reel")]} />);
    await user.click(screen.getAllByRole("button", { name: "Powiększ" })[0]);
    const dialog = within(screen.getByRole("dialog"));
    const refresh = () => dialog.queryByRole("button", { name: "Odśwież link" });
    const shown = () => dialog.getByRole("presentation").getAttribute("src");
    expect(refresh()).not.toBeInTheDocument();

    fireEvent.error(dialog.getByRole("presentation"));
    onRefresh.mockResolvedValueOnce({ ...full, media: [slide("a2"), slide("b", film), slide("c")] });
    await user.click(refresh() as HTMLElement);
    expect(shown()).toBe("https://x.fbcdn.net/a2.jpg");
    expect(refresh()).not.toBeInTheDocument();

    await user.keyboard("{ArrowRight}");
    await user.click(dialog.getByRole("button", { name: "Odtwórz film" }));
    fireEvent.error(screen.getByRole("dialog").querySelector("video") as HTMLVideoElement);
    expect(refresh()).toBeEnabled();

    await user.keyboard("{ArrowRight}");
    expect(refresh()).not.toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Pobierz to zdjęcie" }));
    // The author can remove a photo from the post, so the third one may be gone.
    onRefresh.mockResolvedValueOnce({ ...full, media: [slide("a3"), slide("b", film)] });
    await user.click(await dialog.findByRole("button", { name: "Odśwież link" }));
    expect(dialog.getByText(/Zdjęcie 2 z 2/)).toBeInTheDocument();
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();

    // A scan of an older version has only the cover of a reel.
    await user.keyboard("{ArrowRight}");
    onRefresh.mockRejectedValueOnce(new Error("Limit zapytań na godzinę jest wykorzystany."));
    await user.click(refresh() as HTMLElement);
    expect(await dialog.findByRole("alert")).toHaveTextContent("Limit zapytań");
    await user.keyboard("{ArrowLeft}");
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();
    await user.keyboard("{ArrowRight}");
    onRefresh.mockResolvedValueOnce({ ...item("2", "reel"), media: [slide("d", film)] });
    await user.click(refresh() as HTMLElement);
    expect(dialog.getByRole("button", { name: "Odtwórz film" })).toBeInTheDocument();
    expect(onRefresh.mock.calls).toEqual([["1"], ["1"], ["2"], ["2"]]);
  });

  it("downloads the picked posts one by one and tells what is missing", async () => {
    const user = userEvent.setup();
    const folder = "C:\\Pobrane\\Instagram Unsave\\@creator";
    mockedApi.downloadPost
      .mockResolvedValueOnce({ folder, saved: 3, skipped: 0, complete: true })
      .mockResolvedValueOnce({ folder, saved: 1, skipped: 0, complete: false })
      .mockRejectedValueOnce(new Error("Link do pliku wygasł."));
    render(<Harness initial={["1", "3", "4"]} />);

    await user.click(screen.getByRole("button", { name: "Pobierz zaznaczone (3)" }));
    const status = await screen.findByText(/Pobrane posty: 2 z 3/);
    expect(status).toHaveTextContent(/Niepełne: 1/);
    expect(status).toHaveTextContent(/Nieudane: 1\. Link do pliku wygasł\./);
    expect(mockedApi.downloadPost.mock.calls).toEqual([
      ["run-1", "1"],
      ["run-1", "3"],
      ["run-1", "4"],
    ]);
    expect(onUnsave).not.toHaveBeenCalled();
    expect(selectedCodes()).toEqual(["C1", "C3", "C4"]);

    const open = screen.getByRole("button", { name: "Otwórz folder" });
    expect(open).toHaveAttribute("title", folder);
    mockedApi.openDownload.mockRejectedValueOnce(new Error("Nie ma już tego folderu."));
    await user.click(open);
    expect(await screen.findByRole("alert")).toHaveTextContent("Nie ma już tego folderu.");
    mockedApi.openDownload.mockResolvedValueOnce({ ok: true });
    await user.click(open);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(mockedApi.openDownload.mock.calls).toEqual([["run-1"], ["run-1"]]);

    // The button would open the new folder, where these files are not.
    mockedApi.chooseDownloadFolder.mockResolvedValueOnce({ folder: "E:\\Nowy" });
    await user.click(screen.getByRole("button", { name: "Zmień folder pobierania" }));
    expect(await screen.findByText("E:\\Nowy")).toBeInTheDocument();
    expect(open).not.toBeInTheDocument();
  });

  it("stops a download after the current post and blocks unsaving until then", async () => {
    const user = userEvent.setup();
    let finish: (value: { folder: string; saved: number; skipped: number; complete: boolean }) => void =
      () => undefined;
    mockedApi.downloadPost.mockImplementation(
      () => new Promise((resolve) => (finish = resolve))
    );
    render(<Harness initial={["1", "2"]} />);
    await user.click(screen.getByRole("button", { name: "Pobierz zaznaczone (2)" }));

    expect(screen.getByRole("button", { name: "Usuń zaznaczone (2)" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Wróć" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Zatrzymaj pobieranie" }));
    await act(async () => finish({ folder: "F", saved: 1, skipped: 0, complete: true }));

    expect(screen.getByText(/Pobrane posty: 1 z 2/)).toBeInTheDocument();
    expect(mockedApi.downloadPost).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Usuń zaznaczone (2)" })).toBeEnabled();
  });

  it("downloads only the file shown in the large view", async () => {
    const user = userEvent.setup();
    const file = (name: string, video: string | null, isVideo: boolean) => ({
      image: `https://x.fbcdn.net/${name}.jpg`,
      video,
      is_video: isVideo,
    });
    const folder = "D:\\Foto\\@creator";
    mockedApi.downloadPost
      .mockResolvedValueOnce({ folder, saved: 1, skipped: 0, complete: true })
      .mockResolvedValueOnce({ folder, saved: 0, skipped: 1, complete: true })
      .mockRejectedValueOnce(new Error("Link do pliku wygasł."))
      .mockResolvedValueOnce({ folder, saved: 1, skipped: 0, complete: false });
    render(
      <Harness
        kept={[
          {
            ...item("1"),
            media: [
              file("a", null, false),
              file("b", "https://x.fbcdn.net/b.mp4", true),
              file("c", null, true),
            ],
          },
          item("2"),
        ]}
      />
    );
    await user.click(screen.getAllByRole("button", { name: "Powiększ" })[0]);
    const dialog = within(screen.getByRole("dialog"));

    await user.click(dialog.getByRole("button", { name: "Pobierz to zdjęcie" }));
    expect(mockedApi.downloadPost).toHaveBeenLastCalledWith("run-1", "1", 1);
    expect(await dialog.findByText(`Zapisano w ${folder}`)).toBeInTheDocument();
    const open = () => dialog.queryByRole("button", { name: "Otwórz plik" });
    expect(dialog.queryByRole("button", { name: "Pobierz to zdjęcie" })).not.toBeInTheDocument();
    mockedApi.openDownload.mockResolvedValueOnce({ ok: true });
    await user.click(open() as HTMLElement);
    expect(mockedApi.openDownload).toHaveBeenLastCalledWith("run-1", "1", 1);
    expect(open()).toBeEnabled();
    mockedApi.openDownload.mockRejectedValueOnce(new Error("Nie ma już tego pliku na dysku."));
    await user.click(open() as HTMLElement);
    expect(await dialog.findByRole("alert")).toHaveTextContent("Nie ma już tego pliku");
    expect(dialog.getByRole("button", { name: "Pobierz to zdjęcie" })).toBeEnabled();

    await user.keyboard("{ArrowRight}");
    expect(open()).not.toBeInTheDocument();
    expect(dialog.queryByText(/Zapisano w/)).not.toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Pobierz ten film" }));
    expect(mockedApi.downloadPost).toHaveBeenLastCalledWith("run-1", "1", 2);
    expect(await dialog.findByText(`Ten plik już jest w ${folder}`)).toBeInTheDocument();
    // The film in the app would play its sound over the opened file.
    await user.click(dialog.getByRole("button", { name: "Odtwórz film" }));
    const pause = vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
    mockedApi.openDownload.mockResolvedValueOnce({ ok: true });
    await user.click(open() as HTMLElement);
    expect(pause).toHaveBeenCalled();

    await user.keyboard("{ArrowRight}");
    await user.click(dialog.getByRole("button", { name: "Pobierz okładkę" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("Link do pliku wygasł.");

    // A scan of an older version has one small photo per post.
    await user.keyboard("{ArrowRight}");
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Pobierz to zdjęcie" }));
    expect(await dialog.findByText(/Pełne zdjęcie da odświeżenie linku/)).toBeInTheDocument();
    expect(selectedCodes()).toEqual([]);
  });

  it("shows the download folder and changes it, but not during a download", async () => {
    const user = userEvent.setup();
    mockedApi.chooseDownloadFolder
      .mockRejectedValueOnce(new Error("Nie udało się otworzyć okna wyboru folderu."))
      .mockResolvedValueOnce({ folder: "E:\\Nowy" });
    mockedApi.downloadPost.mockImplementation(() => new Promise(() => undefined));
    render(<Harness initial={["1"]} />);
    expect(await screen.findByText("D:\\Foto")).toBeInTheDocument();

    const change = screen.getByRole("button", { name: "Zmień folder pobierania" });
    await user.click(change);
    expect(await screen.findByRole("alert")).toHaveTextContent("Nie udało się otworzyć okna");
    expect(screen.getByText("D:\\Foto")).toBeInTheDocument();

    await user.click(change);
    expect(await screen.findByText("E:\\Nowy")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Pobierz zaznaczone (1)" }));
    expect(change).toBeDisabled();
  });

  it("formats short and long times", () => {
    expect([20, 80, 600, 3600, 8000].map(formatDuration)).toEqual([
      "20 s",
      "1,5 min",
      "10 min",
      "1 h",
      "2 h 13 min",
    ]);
  });
});
