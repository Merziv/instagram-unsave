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
    <section className="card panel-card" aria-label="Sesja Firefox">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">1. Sesja Firefox (Instagram)</h2>
          <p className="panel-subtitle">
            Odczytuje wyłącznie bieżącą sesję zalogowaną w Firefoxie w pamięci
            (bez zapisu ciasteczek na dysku).
          </p>
        </div>
      </div>

      {profilesError && (
        <div className="inline-alert inline-alert-error" role="alert">
          {profilesError}
        </div>
      )}

      <div className="form-grid-two">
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
            {loadingProfiles && <option value="">Wykrywanie profili...</option>}
            {!loadingProfiles && profiles.length === 0 && (
              <option value="">Nie wykryto profili Firefox</option>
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
            Kontener (Multi-Account Containers)
          </label>
          <select
            id="firefox-container"
            className="field-control"
            value={selectedContainer}
            disabled={disabled || loadingProfiles || containers.length === 0}
            onChange={(e) => onContainerChange(e.target.value)}
          >
            <option value="">Brak (domyślny kontener)</option>
            {containers.map((container) => (
              <option key={container} value={container}>
                {container}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="panel-actions-row">
        <button
          type="button"
          className="btn"
          disabled={disabled || verifying}
          onClick={onVerify}
        >
          {verifying ? "Sprawdzanie sesji..." : "Sprawdź sesję Firefox"}
        </button>

        {session?.valid && (
          <div className="session-status session-status-valid" data-testid="session-valid">
            <span>
              Aktywna sesja: <strong>@{session.username ?? "nieznany"}</strong>
              {session.user_id ? ` (ID: ${session.user_id})` : ""}
            </span>
            {session.container && (
              <span className="session-meta">Kontener: {session.container}</span>
            )}
          </div>
        )}
      </div>

      {session && !session.valid && (
        <div
          className="inline-alert inline-alert-error"
          role="alert"
          data-testid="session-error"
        >
          <strong>Nieaktywna sesja Firefox:</strong>{" "}
          {session.error ?? "Nie udało się zweryfikować sesji Instagram."}
          <div className="inline-alert-hint">
            Zaloguj się na instagram.com w wybranym profilu/kontenerze Firefox i
            kliknij ponownie „Sprawdź sesję Firefox”.
          </div>
        </div>
      )}
    </section>
  );
}
