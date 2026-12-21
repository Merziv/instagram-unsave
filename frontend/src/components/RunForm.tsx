import { useState, type FormEvent, type JSX } from "react";
import type { SafetyPresetName } from "../types";

export interface RunFormSubmitValues {
  targetUsername: string;
  safetyPreset: SafetyPresetName;
  verifyAfter: boolean;
}

export interface RunFormProps {
  disabled: boolean;
  sessionInvalid: boolean;
  submitError: string | null;
  onStart: (values: RunFormSubmitValues) => void;
}

export function RunForm({
  disabled,
  sessionInvalid,
  submitError,
  onStart,
}: RunFormProps): JSX.Element {
  const [targetUsername, setTargetUsername] = useState("");
  const [safetyPreset, setSafetyPreset] =
    useState<SafetyPresetName>("conservative");
  const [verifyAfter, setVerifyAfter] = useState(true);

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = targetUsername.trim();
    if (!trimmed || disabled || sessionInvalid) {
      return;
    }
    onStart({
      targetUsername: trimmed,
      safetyPreset,
      verifyAfter,
    });
  };

  const isSubmitDisabled = disabled || sessionInvalid || !targetUsername.trim();

  return (
    <section className="card panel-card" aria-label="Konfiguracja skanowania">
      <div className="panel-header">
        <div>
          <h2 className="panel-title">2. Cel i ustawienia bezpieczeństwa</h2>
          <p className="panel-subtitle">
            Skanuje wszystkie posty oraz rolki wskazanego profilu i od razu usuwa
            zapisane pozycje.
          </p>
        </div>
      </div>

      <form className="run-form" onSubmit={handleSubmit}>
        <div className="field-group">
          <label htmlFor="target-username" className="field-label">
            Konto docelowe (nazwa użytkownika, @handle lub link do profilu)
          </label>
          <input
            id="target-username"
            type="text"
            className="field-control"
            value={targetUsername}
            disabled={disabled}
            placeholder="np. nazwa_uzytkownika, @handle lub https://www.instagram.com/nazwa/"
            onChange={(e) => setTargetUsername(e.target.value)}
            autoComplete="off"
          />
        </div>

        <fieldset className="preset-fieldset" disabled={disabled}>
          <legend className="field-label">Tryb bezpieczeństwa (rate-limit)</legend>
          <div className="preset-options">
            <label className="preset-option">
              <input
                type="radio"
                name="safety-preset"
                value="conservative"
                checked={safetyPreset === "conservative"}
                onChange={() => setSafetyPreset("conservative")}
              />
              <div>
                <div className="preset-option-title">
                  Bezpieczny — zalecany dla &gt;1k postów
                </div>
                <div className="preset-option-desc">
                  Dłuższe losowe opóźnienia, częstsze przerwy bezpieczeństwa, limit
                  120 zapytań i 40 usunięć na godzinę.
                </div>
              </div>
            </label>

            <label className="preset-option">
              <input
                type="radio"
                name="safety-preset"
                value="balanced"
                checked={safetyPreset === "balanced"}
                onChange={() => setSafetyPreset("balanced")}
              />
              <div>
                <div className="preset-option-title">Zrównoważony</div>
                <div className="preset-option-desc">
                  Szybsze tempo dla mniejszych kont, limit 180 zapytań i 60 usunięć
                  na godzinę.
                </div>
              </div>
            </label>
          </div>
        </fieldset>

        <label className="checkbox-row" htmlFor="verify-after">
          <input
            id="verify-after"
            type="checkbox"
            checked={verifyAfter}
            disabled={disabled}
            onChange={(e) => setVerifyAfter(e.target.checked)}
          />
          <span>
            Zweryfikuj liczbę po zakończeniu (przegląd read-only bez operacji zapisu)
          </span>
        </label>

        {sessionInvalid && (
          <div
            className="inline-alert inline-alert-warning"
            role="status"
            data-testid="session-warning"
          >
            Nie można rozpocząć — wybrana sesja Firefox nie jest zalogowana na
            Instagramie. Zaloguj się w Firefoxie i zweryfikuj sesję powyżej.
          </div>
        )}

        {submitError && (
          <div className="inline-alert inline-alert-error" role="alert">
            {submitError}
          </div>
        )}

        <div className="form-submit-row">
          <button
            type="submit"
            className="btn btn-primary"
            disabled={isSubmitDisabled}
          >
            {disabled ? "Operacja w toku..." : "Rozpocznij usuwanie"}
          </button>
        </div>
      </form>
    </section>
  );
}
