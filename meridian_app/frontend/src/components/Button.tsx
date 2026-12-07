/** Buttons: one primary per view; secondary for the rest; ghost for low-emphasis; danger for destructive. */
import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import { Glyph, type GlyphName } from "./Glyph";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

type Native = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children">;

export interface ButtonProps extends Native {
  variant?: ButtonVariant;
  size?: "sm" | "md";
  children: ReactNode;
  "data-testid"?: string;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", type = "button", className, children, ...rest }, ref) {
  return (
    <button ref={ref} type={type} className={`ui-btn ${className ?? ""}`} data-variant={variant} data-size={size} {...rest}>
      {children}
    </button>
  );
});

export interface IconButtonProps extends Native {
  /** Accessible name: required, since the button shows only a glyph. */
  label: string;
  glyph: GlyphName;
  variant?: ButtonVariant;
  "data-testid"?: string;
}

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { label, glyph, variant = "ghost", type = "button", className, ...rest }, ref) {
  return (
    <button ref={ref} type={type} className={`ui-icon-btn ${className ?? ""}`} data-variant={variant} aria-label={label} title={label} {...rest}>
      <Glyph name={glyph} />
    </button>
  );
});
