/* Attributes React passes through but @types/react doesn't list yet. */
import "react";

declare module "react" {
  interface HTMLAttributes<T> {
    /** Arrow-key navigation inside a group: native in Chromium 150+, else @microsoft/focusgroup-polyfill. */
    focusgroup?: string;
    /** The item focus lands on when entering the group (used with `nomemory`). */
    focusgroupstart?: "";
  }
  interface ButtonHTMLAttributes<T> {
    /** Invoker commands: id of the element the command acts on. */
    commandfor?: string;
    command?: string;
  }
}
