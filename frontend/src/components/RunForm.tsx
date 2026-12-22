import { useState, type FormEvent, type JSX, type RefObject } from "react";
import type { SafetyPresetName, SavedAuthorStat } from "../types";

export interface RunFormSubmitValues {
  targetUsername: string;
  safetyPreset: SafetyPresetName;
  verifyAfter: boolean;
  review: boolean;
}

export interface RunFormProps {
  disabled: boolean;
  sessionInvalid: boolean;
  submitError: string | null;
  targetUsername: string;
  onTargetUsernameChange: (value: string) => void;
  targetInputRef: RefObject<HTMLInputElement | null>;
  authorHints: SavedAuthorStat[];
  onTargetFocus: () => void;
  onStart: (values: RunFormSubmitValues) => void;
}

export function RunForm({
  disabled,
  sessionInvalid,
  submitError,
  targetUsername,
  onTargetUsernameChange,
  targetInputRef,
  authorHints,
  onTargetFocus,
  onStart,
}: RunFormProps): JSX.Element {
  const [safetyPreset, setSafetyPreset] =
    useState<SafetyPresetName>("conservative");
  const [verifyAfter, setVerifyAfter] = useState(true);

  const start = (review: boolean) => {
    const trimmed = targetUsername.trim();
    if (!trimmed || disabled || sessionInvalid) {
      return;
    }
    onStart({
      targetUsername: trimmed,
      safetyPreset,
      verifyAfter,
      review,
    });
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    start(false);
  };

  const isSubmitDisabled = disabled || sessionInvalid || !targetUsername.trim();

  return (
    <section className="panel-group" aria-label="Konfiguracja skanowania">
      <form className="run-form" onSubmit={handleSubmit}>
        <div className="target-row">
          <div className="field-group target-field">
            <label htmlFor="target-username" className="field-label">
              Konto docelowe
            </label>
            <div className="input-with-prefix">
              <span className="input-prefix" aria-hidden="true">
                @
              </span>
              <input
                ref={targetInputRef}
                id="target-username"
                type="text"
                className="field-control field-control-prefixed"
                value={targetUsername}
                disabled={disabled}
                placeholder="nazwa lub link do profilu"
                onChange={(e) => onTargetUsernameChange(e.target.value)}
                onFocus={onTargetFocus}
                list="author-hints"
                autoComplete="off"
              />
              <datalist id="author-hints">
                {authorHints.map((author) => (
                  <option
                    key={author.username}
                    value={author.username}
                    label={`zapisane: ${author.total}`}
                  />
                ))}
              </datalist>
            </div>
          </div>

          <button
            type="button"
            className="btn target-submit-btn"
            disabled={isSubmitDisabled}
            title="Skan pokaże zdjęcia zapisanych postów. Usuniesz tylko te, które zaznaczysz."
            onClick={() => start(true)}
          >
            Skanuj i wybierz
          </button>

          <button
            type="submit"
            className="btn btn-primary target-submit-btn"
            disabled={isSubmitDisabled}
            title={
              sessionInvalid
                ? "Zaloguj się na instagram.com w wybranym profilu Firefox i sprawdź sesję"
                : undefined
            }
          >
            {disabled ? "W toku..." : "Rozpocznij usuwanie"}
          </button>
        </div>

        <div className="options-row">
          <fieldset className="segmented-fieldset" disabled={disabled}>
            <legend className="sr-only">Tempo skanowania</legend>
            <span className="options-label" aria-hidden="true">
              Tempo
            </span>
            <div className="segmented-control">
              <label
                className={`segmented-option${
                  safetyPreset === "conservative"
                    ? " segmented-option-active"
                    : ""
                }`}
                title="120 zapytań/h, 40 usunięć/h, częste przerwy bezpieczeństwa"
              >
                <input
                  type="radio"
                  name="safety-preset"
                  value="conservative"
                  checked={safetyPreset === "conservative"}
                  onChange={() => setSafetyPreset("conservative")}
                />
                <span>Bezpieczny (&gt;1k)</span>
              </label>

              <label
                className={`segmented-option${
                  safetyPreset === "balanced" ? " segmented-option-active" : ""
                }`}
                title="180 zapytań/h, 60 usunięć/h, dla mniejszych kont"
              >
                <input
                  type="radio"
                  name="safety-preset"
                  value="balanced"
                  checked={safetyPreset === "balanced"}
                  onChange={() => setSafetyPreset("balanced")}
                />
                <span>Zrównoważony</span>
              </label>
            </div>
          </fieldset>

          <label
            className="checkbox-row"
            htmlFor="verify-after"
            title="Dodatkowy przegląd read-only po zakończeniu, potwierdzający liczbę zapisanych"
          >
            <input
              id="verify-after"
              type="checkbox"
              checked={verifyAfter}
              disabled={disabled}
              onChange={(e) => setVerifyAfter(e.target.checked)}
            />
            <span>Weryfikuj wynik (read-only)</span>
          </label>
        </div>

        {submitError && (
          <div className="inline-alert inline-alert-error" role="alert">
            {submitError}
          </div>
        )}
      </form>
    </section>
  );
}
