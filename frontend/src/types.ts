export type MediaKind = "post" | "reel";

export type RunStatus = "running" | "success" | "partial_success" | "failed";

export type RunPhase =
  | "initializing"
  | "scanning_posts"
  | "scanning_reels"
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
  error?: string | null;
}

export interface CountBreakdown {
  total: number;
  posts: number;
  reels: number;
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
  status: RunStatus;
  phase: RunPhase;
  safety_preset: SafetyPresetName;
  verify_after: boolean;
  scanned_posts: number;
  scanned_reels: number;
  initial_saved: CountBreakdown;
  current_saved: CountBreakdown;
  unsaved_items: SavedItemRecord[];
  remaining_items: SavedItemRecord[];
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
