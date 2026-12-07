/** Small functional affordances drawn in CSS (chevrons, close, more, check, sort). */
import type { ReactNode } from "react";

export type GlyphName = "chevron-down" | "chevron-right" | "chevron-left" | "close" | "more" | "check";

export function Glyph({ name }: { name: GlyphName }) {
  return <span className="ui-glyph" data-glyph={name} aria-hidden="true" />;
}

/** Text for screen readers only (clipped, not display:none, so live regions still announce). */
export function VisuallyHidden({ children, ...rest }: { children: ReactNode; role?: string; "aria-live"?: "polite" | "assertive"; id?: string }) {
  return <span className="ui-visually-hidden" {...rest}>{children}</span>;
}
