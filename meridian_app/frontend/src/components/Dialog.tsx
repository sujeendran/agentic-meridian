/** Modal dialogs on the native <dialog> (per the "dialog" guide): showModal() gives the inert page, focus
 *  containment, Esc, top layer and focus return to the opener, so none of that is rebuilt here.
 *  `useConfirm()` replaces window.confirm() with a branded, accessible equivalent. */
import { createContext, useCallback, useContext, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useNotifyOptional } from "./Notify";

export function Dialog({ open, onClose, title, children, footer, closedby = "closerequest", width = "md", testid }: {
  open: boolean;
  /** Called once the dialog has closed, with the value of the button that closed it ("" for Esc). */
  onClose: (returnValue: string) => void;
  title: ReactNode;
  children?: ReactNode;
  /** Buttons for a <form method="dialog">: give each a `value`; mark the one to focus first with `data-autofocus`. */
  footer?: ReactNode;
  closedby?: "any" | "closerequest" | "none";
  width?: "sm" | "md" | "lg";
  testid?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const enterModal = useNotifyOptional()?.enterModal;

  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) {
      d.showModal();
      // React handles autoFocus itself (before the dialog opens), so focus the chosen control here
      d.querySelector<HTMLElement>("[data-autofocus]")?.focus();
    } else if (!open && d.open) d.close();
  }, [open]);

  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    const onCloseEvt = () => {
      const value = d.returnValue;
      d.returnValue = ""; // Esc sets no value; a stale one must not leak into the next close
      onCloseRef.current(value);
    };
    d.addEventListener("close", onCloseEvt);
    return () => d.removeEventListener("close", onCloseEvt);
  }, []);

  useEffect(() => (open && enterModal ? enterModal() : undefined), [open, enterModal]);

  return (
    <dialog ref={ref} className="ui-dialog" data-width={width} aria-labelledby={titleId} closedby={closedby} data-testid={testid}>
      {/* level 1: the first heading in scope of a modal */}
      <h1 id={titleId} className="ui-dialog-title">{title}</h1>
      {children != null && <div className="ui-dialog-body">{children}</div>}
      {footer != null && <form method="dialog" className="ui-dialog-footer">{footer}</form>}
    </dialog>
  );
}

export interface ConfirmOptions {
  title: ReactNode;
  body?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** danger: red confirm button and focus starts on Cancel (the safe action). */
  tone?: "primary" | "danger";
}

type Pending = ConfirmOptions & { resolve: (ok: boolean) => void };
const ConfirmContext = createContext<((o: ConfirmOptions) => Promise<boolean>) | null>(null);

export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState<Pending | null>(null);
  const confirm = useCallback((o: ConfirmOptions) => new Promise<boolean>((resolve) => setPending({ ...o, resolve })), []);
  const danger = pending?.tone === "danger";
  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      <Dialog open={!!pending} title={pending?.title} width="sm" testid="confirm-dialog"
              onClose={(v) => { pending?.resolve(v === "confirm"); setPending(null); }}
              footer={pending && (
                <>
                  <button value="cancel" className="ui-btn" data-variant="secondary" data-autofocus={danger ? "" : undefined}
                          data-testid="confirm-cancel">{pending.cancelLabel ?? "Cancel"}</button>
                  <button value="confirm" className="ui-btn" data-variant={danger ? "danger" : "primary"}
                          data-autofocus={danger ? undefined : ""} data-testid="confirm-ok">{pending.confirmLabel ?? "OK"}</button>
                </>
              )}>
        {pending?.body}
      </Dialog>
    </ConfirmContext.Provider>
  );
}

/** `if (await confirm({ title: "Delete this reference?", tone: "danger", confirmLabel: "Delete" })) …` */
export function useConfirm() {
  const confirm = useContext(ConfirmContext);
  if (!confirm) throw new Error("useConfirm needs <ConfirmProvider>");
  return confirm;
}
