/** Progress through a multi-step flow (the import wizard). Circles, per the brand's shapes; state is
 *  given by text and aria-current, never by colour alone. */
import type { ReactNode } from "react";

export interface Step { id: string; label: ReactNode }

export function Stepper({ steps, current, label = "Progress", onSelect, testid }: {
  steps: Step[];
  current: string;
  label?: string;
  /** Lets the user jump back to finished steps. */
  onSelect?: (id: string) => void;
  testid?: string;
}) {
  const at = Math.max(0, steps.findIndex((s) => s.id === current));
  return (
    <nav aria-label={label} data-testid={testid}>
      <ol className="ui-stepper">
        {steps.map((s, i) => {
          const state = i < at ? "done" : i === at ? "current" : "todo";
          const body = (
            <>
              <span className="ui-step-dot" aria-hidden="true">{state === "done" ? "" : i + 1}</span>
              <span className="ui-step-label">{s.label}</span>
              {state === "done" && <span className="ui-visually-hidden">(done)</span>}
            </>
          );
          return (
            <li key={s.id} data-state={state} aria-current={state === "current" ? "step" : undefined}>
              {onSelect && state === "done"
                ? <button type="button" className="ui-step-btn" onClick={() => onSelect(s.id)}>{body}</button>
                : <span className="ui-step-btn">{body}</span>}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
