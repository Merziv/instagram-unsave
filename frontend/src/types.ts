export type MediaKind = "post" | "reel";

export type RunStatus = "running" | "success" | "partial_success" | "failed";

export type RunPhase =
  | "initializing"
  | "scanning_posts"
  | "scanning_reels"
  | "review"
  | "unsaving"
  | "cooldown"
  | "verifying"
  | "completed"
  | "aborted";

export type ItemStatus =
  | "unsaved_verified"
  | "unsaved_unverified"
  | "still_saved"
  | "unsave_failed"
  | "detected_not_attempted";

export type SafetyPresetName = "conservative" | "balanced";

export type VerificationStatus =
  | "pending"
  | "completed"
  | "skipped_disabled"
  | "skipped_abort"
  | "failed";

export type AbortCode =
  | "RATE_LIMITED"
  | "CHECKPOINT_REQUIRED"
  | "CHALLENGE_REQUIRED"
  | "SESSION_EXPIRED"
  | "FEEDBACK_REQUIRED"
  | "SENTRY_BLOCK"
  | "LOGIN_REDIRECT"
  | "PROFILE_NOT_FOUND"
  | "PROFILE_PRIVATE"
  | "SCHEMA_MISSING_SAVED_FLAG"
  | "NETWORK_ERROR"
  | "USER_CANCELLED"
  | "VERIFICATION_FAILED";

export interface FirefoxProfileInfo {
  name: string;
  path: string;
  is_default: boolean;
  containers: string[];
}

export interface SessionVerifyRequest {
  profile?: string | null;
  container?: string | null;
}

export interface SessionSummary {
  valid: boolean;
  user_id?: string | null;
  username?: string | null;
  profile_name?: string | null;
  container?: string | null;
  saved_total_count?: number | null;
  error?: string | null;
}

export interface SavedAuthorStat {
  username: string;
  total: number;
  posts: number;
  reels: number;
}

export interface SavedIndexSummary {
  viewer_user_id: string | null;
  viewer_username: string | null;
  total_saved_count: number | null;
  indexed_count: number;
  indexed_posts: number;
  indexed_reels: number;
  coverage_percent: number | null;
  auto_enabled: boolean;
  running: boolean;
  tail_complete: boolean;
  requests_last_24h: number;
  last_batch_at: string | null;
  cooldown_until: string | null;
  scan_paused_until?: string | null;
  scan_blocked?: boolean;
  last_error: string | null;
  top_authors: SavedAuthorStat[];
}

export interface SavedIndexTickResponse {
  started: boolean;
  reason: string | null;
  summary: SavedIndexSummary | null;
}

export interface CountBreakdown {
  total: number;
  posts: number;
  reels: number;
}

export interface MediaFile {
  image: string | null;
  video: string | null;
  is_video: boolean;
}

export interface PostDownload {
  folder: string;
  saved: number;
  skipped: number;
  complete: boolean;
}

export interface SavedItemRecord {
  media_pk: string;
  code: string;
  kind: MediaKind;
  url: string;
  initial_saved: boolean;
  current_saved: boolean;
  status: ItemStatus;
  error_reason: string | null;
  thumbnail_url?: string | null;
  media?: MediaFile[];
}

export interface VerificationReport {
  status: VerificationStatus;
  verified_saved: CountBreakdown | null;
  scanned_posts?: number;
  scanned_reels?: number;
  discrepancy_urls: string[];
  error?: string | null;
  verified_at?: string | null;
}

export interface RunReport {
  run_id: string;
  target_username: string;
  target_user_id?: string | null;
  viewer_user_id?: string | null;
  viewer_username?: string | null;
  status: RunStatus;
  phase: RunPhase;
  safety_preset: SafetyPresetName;
  verify_after: boolean;
  review: boolean;
  can_select: boolean;
  scanned_posts: number;
  scanned_reels: number;
  initial_saved: CountBreakdown;
  current_saved: CountBreakdown;
  unsaved_items: SavedItemRecord[];
  remaining_items: SavedItemRecord[];
  kept_items: SavedItemRecord[];
  verification: VerificationReport;
  abort_code: AbortCode | null;
  abort_reason: string | null;
  resumable: boolean;
  created_at?: string | null;
  updated_at?: string | null;
  finished_at?: string | null;
}

export interface RunCreateRequest {
  target_username: string;
  profile?: string | null;
  container?: string | null;
  safety_preset?: SafetyPresetName;
  verify_after?: boolean;
  review?: boolean;
}

export interface RunEvent {
  run_id: string;
  event_type: string;
  phase: RunPhase;
  status: RunStatus;
  message: string;
  scanned_posts: number;
  scanned_reels: number;
  detected_saved: number;
  unsaved_count: number;
  failed_count: number;
  cooldown_seconds: number | null;
  report: RunReport | null;
  timestamp?: string;
}

export interface AppInfo {
  version: string;
  github_repo: string;
  is_frozen: boolean;
  can_self_update: boolean;
}

export type UpdateStatus = "up_to_date" | "update_available" | "error";

export interface UpdateCheckResult {
  status: UpdateStatus;
  current_version: string;
  latest_version: string | null;
  release_url: string | null;
  release_notes: string | null;
  asset_name: string | null;
  asset_size: number | null;
  download_url: string | null;
  checksum_url: string | null;
  can_self_update: boolean;
  error: string | null;
}

export interface UpdateApplyResult {
  status: "updating" | "manual_required";
  target_version: string;
  message: string;
  release_url: string | null;
}
