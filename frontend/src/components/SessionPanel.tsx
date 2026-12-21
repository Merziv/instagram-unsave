import type { JSX } from "react";
import type { FirefoxProfileInfo, SessionSummary } from "../types";

export interface SessionPanelProps {
  profiles: FirefoxProfileInfo[];
  loadingProfiles: boolean;
  profilesError: string | null;
  selectedProfile: string;
  selectedContainer: string;
  session: SessionSummary | null;
  verifying: boolean;
  disabled: boolean;
  onProfileChange: (profile: string) => void;
  onContainerChange: (container: string) => void;
  onVerify: () => void;
}

export function SessionPanel({
  profiles,
  loadingProfiles,
  profilesError,
  selectedProfile,
  selectedContainer,
  session,
  verifying,
  disabled,
  onProfileChange,
  onContainerChange,
  onVerify,
}: SessionPanelProps): JSX.Element {
  const currentProfile = profiles.find((p) => p.name === selectedProfile) ?? null;
  const containers = currentProfile?.containers ?? [];

  return (
    <section className="panel-group" aria-label="Sesja Firefox">
      {profilesError && (
        <div className="inline-alert inline-alert-error" role="alert">
          {profilesError}
        </div>
      )}

      <div className="session-row">
        <div className="field-group">
          <label htmlFor="firefox-profile" className="field-label">
            Profil Firefox
          </label>
          <select
            id="firefox-profile"
            className="field-control"
            value={selectedProfile}
            disabled={disabled || loadingProfiles || profiles.length === 0}
            onChange={(e) => onProfileChange(e.target.value)}
          >
            {loadingProfiles && <option value="">Wykrywanie...</option>}
            {!loadingProfiles && profiles.length === 0 && (
              <option value="">Brak profili Firefox</option>
            )}
            {profiles.map((profile) => (
              <option key={profile.path} value={profile.name}>
                {profile.name}
                {profile.is_default ? " (domyślny)" : ""}
              </option>
            ))}
          </select>
        </div>

        <div className="field-group">
          <label htmlFor="firefox-container" className="field-label">
            Kontener
          </label>
          <select
            id="firefox-container"
            className="field-control"
            value={selectedContainer}
            disabled={disabled || loadingProfiles || containers.length === 0}
            onChange={(e) => onContainerChange(e.target.value)}
          >
            <option value="">Domyślny</option>
            {containers.map((container) => (
              <option key={container} value={container}>
                {container}
              </option>
            ))}
          </select>
        </div>

        <button
          type="button"
          className="btn btn-subtle session-verify-btn"
          disabled={disabled || verifying}
          onClick={onVerify}
        >
          {verifying ? "Sprawdzanie..." : "Sprawdź sesję"}
        </button>
      </div>

      {!verifying && session && !session.valid && (
        <div
          className="inline-alert inline-alert-error"
          role="alert"
          data-testid="session-error"
        >
          <strong>Brak aktywnej sesji:</strong>{" "}
          {session.error ?? "Nie udało się zweryfikować sesji Instagram."}
          <div className="inline-alert-hint">
            Zaloguj się na instagram.com w wybranym profilu Firefox i kliknij
            „Sprawdź sesję”.
          </div>
        </div>
      )}
    </section>
  );
}
