/** Form fields with visible labels; hints and errors are tied to the control with aria-describedby.
 *  Invalid styling uses :user-invalid, so a field turns red only after the user has interacted with it. */
import { useId, type ReactNode } from "react";

export interface FieldControlProps {
  id: string;
  "aria-describedby"?: string;
  "aria-invalid"?: true;
  required?: boolean;
  className: string;
}

export function Field({ label, hint, error, required, children, testid }: {
  label: ReactNode;
  hint?: ReactNode;
  /** A server-side or cross-field error; shown under the control and announced with it. */
  error?: ReactNode;
  required?: boolean;
  /** Render the control with these props: `{(p) => <input {...p} />}`. */
  children: (p: FieldControlProps) => ReactNode;
  testid?: string;
}) {
  const id = useId();
  const hintId = hint != null ? `${id}hint` : undefined;
  const errorId = error != null ? `${id}error` : undefined;
  const describedBy = [errorId, hintId].filter(Boolean).join(" ") || undefined;
  return (
    <div className="ui-field" data-invalid={error != null ? "" : undefined} data-testid={testid}>
      <label htmlFor={id} className="ui-label">
        {label}
        {required && <span className="ui-required" aria-hidden="true">*</span>}
      </label>
      {children({ id, "aria-describedby": describedBy, "aria-invalid": error != null ? true : undefined, required, className: "ui-input" })}
      {error != null && <p id={errorId} className="ui-error">{error}</p>}
      {hint != null && <p id={hintId} className="ui-hint">{hint}</p>}
    </div>
  );
}

export function Fieldset({ legend, hint, children, testid }: { legend: ReactNode; hint?: ReactNode; children: ReactNode; testid?: string }) {
  return (
    <fieldset className="ui-fieldset" data-testid={testid}>
      <legend>{legend}</legend>
      {hint != null && <p className="ui-hint">{hint}</p>}
      <div className="ui-fieldset-body">{children}</div>
    </fieldset>
  );
}
