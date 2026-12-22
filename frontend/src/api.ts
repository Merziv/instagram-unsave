import type {
  AppInfo,
  FirefoxProfileInfo,
  PostDownload,
  RunCreateRequest,
  RunEvent,
  RunReport,
  SavedIndexSummary,
  SavedIndexTickResponse,
  SessionSummary,
  SessionVerifyRequest,
  UpdateApplyResult,
  UpdateCheckResult,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function parseErrorDetail(response: Response): Promise<string> {
  const fallback = `Błąd HTTP ${response.status}`;
  try {
    const data: unknown = await response.json();
    if (data && typeof data === "object" && "detail" in data) {
      const detail = (data as { detail: unknown }).detail;
      if (typeof detail === "string" && detail.trim()) {
        return detail;
      }
      if (Array.isArray(detail)) {
        const messages = detail
          .map((item) =>
            item && typeof item === "object" && "msg" in item
              ? String((item as { msg: unknown }).msg)
              : ""
          )
          .filter(Boolean);
        if (messages.length > 0) {
          return messages.join("; ");
        }
      }
    }
  } catch {
    // Response was not JSON; fall through to text/fallback.
  }
  return fallback;
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(path, {
    ...init,
    headers,
  });

  if (!response.ok) {
    const detail = await parseErrorDetail(response);
    throw new ApiError(response.status, detail);
  }

  return (await response.json()) as T;
}

export async function getAppInfo(): Promise<AppInfo> {
  return apiFetch<AppInfo>("/api/app/info");
}

export async function sendHeartbeat(): Promise<{ ok: boolean }> {
  return apiFetch<{ ok: boolean }>("/api/app/heartbeat", {
    method: "POST",
  });
}

export async function checkForUpdate(): Promise<UpdateCheckResult> {
  return apiFetch<UpdateCheckResult>("/api/update/check");
}

export async function applyUpdate(): Promise<UpdateApplyResult> {
  return apiFetch<UpdateApplyResult>("/api/update/apply", {
    method: "POST",
  });
}

export async function listProfiles(): Promise<FirefoxProfileInfo[]> {
  return apiFetch<FirefoxProfileInfo[]>("/api/session/profiles");
}

export async function verifySession(
  profile?: string | null,
  container?: string | null
): Promise<SessionSummary> {
  const payload: SessionVerifyRequest = {
    profile: profile ?? null,
    container: container ?? null,
  };
  return apiFetch<SessionSummary>("/api/session/verify", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getSavedIndex(
  viewerUserId?: string | null,
  limit = 15
): Promise<SavedIndexSummary> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (viewerUserId) {
    params.set("viewer_user_id", viewerUserId);
  }
  return apiFetch<SavedIndexSummary>(`/api/saved-index?${params.toString()}`);
}

export async function updateSavedIndexSettings(
  autoEnabled: boolean,
  viewerUserId?: string | null
): Promise<SavedIndexSummary> {
  return apiFetch<SavedIndexSummary>("/api/saved-index/settings", {
    method: "POST",
    body: JSON.stringify({
      viewer_user_id: viewerUserId ?? null,
      auto_enabled: autoEnabled,
    }),
  });
}

export async function triggerSavedIndexTick(
  profile?: string | null,
  container?: string | null
): Promise<SavedIndexTickResponse> {
  return apiFetch<SavedIndexTickResponse>("/api/saved-index/tick", {
    method: "POST",
    body: JSON.stringify({
      profile: profile ?? null,
      container: container ?? null,
    }),
  });
}

export async function cancelSavedIndex(): Promise<{ cancelled: boolean }> {
  return apiFetch<{ cancelled: boolean }>("/api/saved-index/cancel", {
    method: "POST",
  });
}

export async function startRun(payload: RunCreateRequest): Promise<RunReport> {
  return apiFetch<RunReport>("/api/runs", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function listRuns(): Promise<RunReport[]> {
  return apiFetch<RunReport[]>("/api/runs");
}

export async function getRun(runId: string): Promise<RunReport> {
  return apiFetch<RunReport>(`/api/runs/${encodeURIComponent(runId)}`);
}

export async function stopRun(runId: string): Promise<Record<string, boolean>> {
  return apiFetch<Record<string, boolean>>(
    `/api/runs/${encodeURIComponent(runId)}/stop`,
    { method: "POST" }
  );
}

export async function resumeRun(
  runId: string,
  profile?: string | null,
  container?: string | null
): Promise<RunReport> {
  const payload: SessionVerifyRequest = {
    profile: profile ?? null,
    container: container ?? null,
  };
  return apiFetch<RunReport>(`/api/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function verifyRun(
  runId: string,
  profile?: string | null,
  container?: string | null
): Promise<RunReport> {
  const payload: SessionVerifyRequest = {
    profile: profile ?? null,
    container: container ?? null,
  };
  return apiFetch<RunReport>(`/api/runs/${encodeURIComponent(runId)}/verify`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function unsaveSelected(
  runId: string,
  mediaPks: string[],
  profile?: string | null,
  container?: string | null
): Promise<RunReport> {
  return apiFetch<RunReport>(`/api/runs/${encodeURIComponent(runId)}/unsave`, {
    method: "POST",
    body: JSON.stringify({
      media_pks: mediaPks,
      profile: profile ?? null,
      container: container ?? null,
    }),
  });
}

/** Reads the links of one post from Instagram again. Takes about 10 s and two requests. */
export async function refreshLinks(
  runId: string,
  mediaPk: string,
  profile?: string | null,
  container?: string | null
): Promise<RunReport> {
  return apiFetch<RunReport>(
    `/api/runs/${encodeURIComponent(runId)}/refresh-links/${encodeURIComponent(mediaPk)}`,
    {
      method: "POST",
      body: JSON.stringify({ profile: profile ?? null, container: container ?? null }),
    }
  );
}

export async function estimateUnsave(
  runId: string,
  count: number
): Promise<{ seconds: number }> {
  return apiFetch<{ seconds: number }>(
    `/api/runs/${encodeURIComponent(runId)}/estimate?count=${count}`
  );
}

export async function deleteRun(runId: string): Promise<{ deleted: boolean }> {
  return apiFetch<{ deleted: boolean }>(`/api/runs/${encodeURIComponent(runId)}/delete`, {
    method: "POST",
  });
}

/** Without `file`, the number of one photo or video counted from 1, the whole post is saved. */
export async function downloadPost(
  runId: string,
  mediaPk: string,
  file?: number
): Promise<PostDownload> {
  return apiFetch<PostDownload>(
    `/api/runs/${encodeURIComponent(runId)}/download/${encodeURIComponent(mediaPk)}${
      file === undefined ? "" : `?file=${file}`
    }`,
    { method: "POST" }
  );
}

/** Opens one downloaded file, or the folder of the scanned account when no post is given. */
export async function openDownload(
  runId: string,
  mediaPk?: string,
  file = 1
): Promise<{ ok: boolean }> {
  return apiFetch<{ ok: boolean }>(
    `/api/runs/${encodeURIComponent(runId)}/open-download${
      mediaPk === undefined ? "" : `?media_pk=${encodeURIComponent(mediaPk)}&file=${file}`
    }`,
    { method: "POST" }
  );
}

export async function getDownloadFolder(): Promise<{ folder: string }> {
  return apiFetch<{ folder: string }>("/api/download-folder");
}

export async function chooseDownloadFolder(): Promise<{ folder: string }> {
  return apiFetch<{ folder: string }>("/api/download-folder/choose", { method: "POST" });
}

export async function openPost(
  url: string,
  profile?: string | null
): Promise<{ ok: boolean }> {
  return apiFetch<{ ok: boolean }>("/api/open-post", {
    method: "POST",
    body: JSON.stringify({ url, profile: profile ?? null }),
  });
}

export function subscribeRunEvents(
  runId: string,
  onEvent: (event: RunEvent) => void,
  onError?: (error: Event) => void
): () => void {
  const source = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
  let closed = false;

  const close = () => {
    if (!closed) {
      closed = true;
      source.close();
    }
  };

  const handleMessage = (evt: Event) => {
    if (closed) {
      return;
    }
    const messageEvent = evt as MessageEvent<string>;
    if (typeof messageEvent.data !== "string" || !messageEvent.data.trim()) {
      return;
    }
    try {
      const parsed = JSON.parse(messageEvent.data) as RunEvent;
      onEvent(parsed);
      if (parsed.event_type === "done") {
        close();
      }
    } catch {
      // Ignore malformed SSE frames.
    }
  };

  source.onmessage = handleMessage;
  for (const eventName of ["progress", "cooldown", "item", "verification", "done"]) {
    source.addEventListener(eventName, handleMessage);
  }

  source.onerror = (err) => {
    if (!closed) {
      onError?.(err);
    }
  };

  return close;
}
