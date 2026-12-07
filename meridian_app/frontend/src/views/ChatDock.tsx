/**
 * Chat dock: history on open, then live chat_* SSE events. The input is never disabled:
 * messages sent mid-turn queue on the server; typing while an approval card is pending
 * denies it with the message as comment (server rule, mirrored locally).
 * Every SSE "hello" (connect or reconnect) refetches history + status, since chat events
 * missed while disconnected are not replayed.
 */
import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "../api/client";
import type { BusEvent } from "../api/models";
import { useConnected, useProjectEvent } from "../events";
import { errMsg } from "../lib";
import { Markdown } from "../markdown";
import { Button, IconButton } from "../components";
import { Badge } from "../ui";
import { ConfirmSummary } from "./ConfirmSummaries";

type Seg = { type: "text"; text: string } | { type: "tool"; id: string; name: string; args: unknown; response?: unknown; done: boolean; cancelled?: boolean };
type ConfStatus = "pending" | "approved" | "denied" | "expired";
type Item =
  | { kind: "user"; key: string; text: string }
  | { kind: "system"; key: string; text: string }
  | { kind: "assistant"; key: string; turnId?: string; segs: Seg[]; cancelled?: boolean }
  | { kind: "confirmation"; key: string; id: string; tool: string; args: Record<string, unknown>; hint: string; status: ConfStatus }
  | { kind: "error"; key: string; text: string };
type Queued = { text: string; source: string };

interface State { items: Item[] | null; buffer: BusEvent[]; busy: boolean; turnId: string | null; queue: Queued[]; resyncing: boolean }
type Action =
  | { type: "resync" }
  | { type: "history"; messages: Record<string, unknown>[] | null }
  | { type: "event"; e: BusEvent }
  | { type: "status"; busy: boolean; queued: number }
  | { type: "resolved"; id: string; status: ConfStatus }
  | { type: "deny_pending" }
  | { type: "local_error"; text: string };

let seq = 0;
const k = () => `i${++seq}`;

function fromHistory(messages: Record<string, unknown>[]): Item[] {
  const items: Item[] = [];
  for (const m of messages) {
    const role = m.role as string;
    if (role === "user") items.push({ kind: "user", key: k(), text: String(m.text ?? "") });
    else if (role === "system") items.push({ kind: "system", key: k(), text: String(m.text ?? "").replace(/^\[system\]\s*/, "") });
    else if (role === "assistant") {
      const calls = (m.tool_calls as { id: string; name: string; args: unknown; response: unknown }[]) ?? [];
      const segs: Seg[] = calls.map((c) => ({ type: "tool", id: c.id, name: c.name, args: c.args, response: c.response, done: c.response != null }));
      if (m.text) segs.push({ type: "text", text: String(m.text) });
      items.push({ kind: "assistant", key: k(), segs });
    } else if (role === "confirmation") {
      items.push({ kind: "confirmation", key: k(), id: String(m.function_call_id), tool: String(m.tool ?? ""),
        args: (m.args as Record<string, unknown>) ?? {}, hint: String(m.hint ?? ""), status: (m.status as ConfStatus) ?? "expired" });
    }
  }
  return items;
}

/** The assistant item for a turn (created on first content). */
function withAssistant(items: Item[], turnId: string, f: (segs: Seg[]) => Seg[]): Item[] {
  const idx = items.findLastIndex((it) => it.kind === "assistant" && it.turnId === turnId);
  if (idx < 0) return [...items, { kind: "assistant", key: k(), turnId, segs: f([]) }];
  const it = items[idx] as Extract<Item, { kind: "assistant" }>;
  const next = [...items];
  next[idx] = { ...it, segs: f(it.segs) };
  return next;
}

/** Update the tool seg with this call id in whichever assistant item shows it. */
function withToolSeg(items: Item[], id: string, f: (g: Extract<Seg, { type: "tool" }>) => Seg): Item[] | null {
  const idx = items.findLastIndex((it) => it.kind === "assistant" && it.segs.some((g) => g.type === "tool" && g.id === id));
  if (idx < 0) return null;
  const it = items[idx] as Extract<Item, { kind: "assistant" }>;
  const next = [...items];
  next[idx] = { ...it, segs: it.segs.map((g) => (g.type === "tool" && g.id === id ? f(g) : g)) };
  return next;
}

function removeFirst(q: Queued[], pred: (x: Queued) => boolean): Queued[] {
  const i = q.findIndex(pred);
  return i < 0 ? q : [...q.slice(0, i), ...q.slice(i + 1)];
}

function applyEvent(s: State, e: BusEvent): State {
  const items = s.items!;
  const turn = String(e.turn_id ?? "");
  switch (e.type) {
    case "chat_queued":
      return { ...s, queue: [...s.queue, { text: String(e.text ?? ""), source: String(e.source ?? "user") }] };
    case "chat_user_message":
      return { ...s, queue: removeFirst(s.queue, (q) => q.source !== "system" && q.text === e.text),
        items: [...items, { kind: "user", key: k(), text: String(e.text ?? "") }] };
    case "chat_turn_start": {
      let queue = s.queue;
      let next = items;
      if (e.source === "system") {
        queue = queue.filter((q) => q.source !== "system");
        if (e.notice) next = [...next, { kind: "system", key: k(), text: String(e.notice) }];
      } else if (e.source === "confirmation") queue = removeFirst(queue, (q) => q.source === "confirmation");
      return { ...s, busy: true, turnId: turn, queue, items: next };
    }
    case "chat_delta":
      return { ...s, items: withAssistant(items, turn, (segs) => {
        const last = segs[segs.length - 1];
        return last?.type === "text" ? [...segs.slice(0, -1), { ...last, text: last.text + String(e.text ?? "") }]
          : [...segs, { type: "text", text: String(e.text ?? "") }];
      }) };
    case "chat_tool_call":
      return { ...s, items: withAssistant(items, turn, (segs) =>
        [...segs, { type: "tool", id: String(e.id), name: String(e.name), args: e.args, done: false }]) };
    case "chat_tool_result": {
      // A gated call's result arrives in the resume turn; finish the card where the call was shown.
      const done = (g: Extract<Seg, { type: "tool" }>): Seg => ({ ...g, response: e.response, done: true, cancelled: false });
      return { ...s, items: withToolSeg(items, String(e.id), done) ?? withAssistant(items, turn, (segs) =>
        [...segs, { type: "tool", id: String(e.id), name: String(e.name), args: {}, response: e.response, done: true }]) };
    }
    case "chat_confirmation_resolved":
      return { ...s, items: items.map((it) => (it.kind === "confirmation" && it.id === e.function_call_id
        ? { ...it, status: e.confirmed ? "approved" as const : "denied" as const } : it)) };
    case "chat_confirmation":
      if (items.some((it) => it.kind === "confirmation" && it.id === e.function_call_id)) // back after a stopped resume
        return { ...s, items: items.map((it) => (it.kind === "confirmation" && it.id === e.function_call_id ? { ...it, status: "pending" as const } : it)) };
      return { ...s, items: [...items, { kind: "confirmation", key: k(), id: String(e.function_call_id), tool: String(e.tool ?? ""),
        args: (e.args as Record<string, unknown>) ?? {}, hint: String(e.hint ?? ""), status: "pending" }] };
    case "chat_error":
      return { ...s, items: [...items, { kind: "error", key: k(), text: String(e.message ?? "error") }] };
    case "chat_turn_end": {
      const next = e.cancelled ? items.map((it) => (it.kind === "assistant" && it.turnId === turn ? { ...it, cancelled: true,
        segs: it.segs.map((g) => (g.type === "tool" && !g.done ? { ...g, cancelled: true } : g)) } : it)) : items;
      const cancelledEmpty = e.cancelled && !next.some((it) => it.kind === "assistant" && it.turnId === turn);
      return { ...s, busy: s.turnId === turn || !s.turnId ? false : s.busy, turnId: s.turnId === turn ? null : s.turnId,
        items: cancelledEmpty ? [...next, { kind: "assistant", key: k(), turnId: turn, segs: [], cancelled: true }] : next };
    }
    default:
      return s;
  }
}

function reducer(s: State, a: Action): State {
  switch (a.type) {
    case "resync": // events from here on wait for the fresh history
      return { ...s, resyncing: true, buffer: [] };
    case "history": {
      // Server state replaces ours (busy/queue come from the status call that follows).
      let next: State = { ...s, items: a.messages ? fromHistory(a.messages) : (s.items ?? []), buffer: [],
        busy: false, turnId: null, queue: [], resyncing: false };
      for (const e of s.buffer) next = applyEvent(next, e);
      return next;
    }
    case "event":
      if (!a.e.type.startsWith("chat_")) return s;
      if (s.items === null || s.resyncing) return { ...s, buffer: [...s.buffer, a.e] };
      return applyEvent(s, a.e);
    case "status":
      return { ...s, busy: s.turnId ? s.busy : a.busy, queue: a.queued === 0 && !a.busy ? [] : s.queue };
    case "resolved":
      return { ...s, items: s.items?.map((it) => (it.kind === "confirmation" && it.id === a.id ? { ...it, status: a.status } : it)) ?? null };
    case "deny_pending":
      return { ...s, items: s.items?.map((it) => (it.kind === "confirmation" && it.status === "pending" ? { ...it, status: "denied" as const } : it)) ?? null };
    case "local_error":
      return { ...s, items: [...(s.items ?? []), { kind: "error", key: k(), text: a.text }] };
  }
}

export interface ChatSummary { busy: boolean; pending: number }

/** `hidden`: the panel is collapsed but stays mounted, so it keeps its history and keeps listening.
 *  `onStatus` tells the header about approvals waiting and whether the copilot is working. */
export function ChatDock({ pid, hidden = false, onStatus, onClose }: {
  pid: string; hidden?: boolean; onStatus?: (s: ChatSummary) => void; onClose?: () => void;
}) {
  const [s, dispatch] = useReducer(reducer, { items: null, buffer: [], busy: false, turnId: null, queue: [], resyncing: false });
  const [text, setText] = useState("");
  const scroller = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const connected = useConnected();
  const gen = useRef(0); // only the latest load may apply

  const load = useCallback(() => {
    const g = ++gen.current;
    const live = () => g === gen.current;
    // Sequential on purpose: the first chat call creates the ADK session, and concurrent
    // first calls race on that create server-side.
    api.chatHistory(pid).then((m) => live() && dispatch({ type: "history", messages: m }))
      .catch((e) => { if (live()) { dispatch({ type: "history", messages: null }); dispatch({ type: "local_error", text: `history: ${errMsg(e)}` }); } })
      .then(() => (live() ? api.chatStatus(pid) : null))
      .then((st) => live() && st && dispatch({ type: "status", busy: st.busy, queued: st.queued })).catch(() => {});
  }, [pid]);

  // Each hello (first connect or a reconnect after a drop) resyncs: events sent while the
  // stream was down are lost, so the turn may have ended or a card may be waiting.
  useProjectEvent((e) => {
    if (e.type === "hello") { dispatch({ type: "resync" }); load(); }
    else dispatch({ type: "event", e });
  });

  useEffect(() => {
    // Already connected (dock opened later): load now. Otherwise the first hello loads, so the
    // history snapshot is taken after we subscribed; fall back to a plain load if it's slow.
    let t: ReturnType<typeof setTimeout> | undefined;
    if (connected) load();
    else {
      const start = gen.current;
      t = setTimeout(() => { if (gen.current === start) load(); }, 3000);
    }
    return () => { clearTimeout(t); gen.current++; };
  }, [pid, load]); // not on `connected`: hello handles (re)connects

  // Reconcile the queued strip with the server after each turn.
  const loaded = s.items !== null;
  useEffect(() => {
    if (s.busy || !loaded) return;
    const t = setTimeout(() => api.chatStatus(pid).then((st) => dispatch({ type: "status", busy: st.busy, queued: st.queued })).catch(() => {}), 400);
    return () => clearTimeout(t);
  }, [s.busy, loaded, pid]);

  useEffect(() => {
    const el = scroller.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [s.items]);

  const pendingCount = s.items?.filter((it) => it.kind === "confirmation" && it.status === "pending").length ?? 0;
  const pending = pendingCount > 0;
  useEffect(() => { onStatus?.({ busy: s.busy, pending: pendingCount }); }, [onStatus, s.busy, pendingCount]);
  // shown again after being collapsed: jump to the newest message (a hidden log can't scroll)
  useEffect(() => {
    const el = scroller.current;
    if (!hidden && el) { el.scrollTop = el.scrollHeight; stick.current = true; }
  }, [hidden]);

  const send = useMutation({
    mutationFn: (t: string) => api.chatSend(pid, { text: t }),
    onError: (e) => dispatch({ type: "local_error", text: `send failed: ${errMsg(e)}` }),
  });
  const stop = useMutation({ mutationFn: () => api.chatStop(pid) });

  const submit = () => {
    const t = text.trim();
    if (!t) return;
    if (pending) dispatch({ type: "deny_pending" });
    send.mutate(t);
    setText("");
    stick.current = true;
  };

  return (
    <aside className="chat" id="copilot-panel" aria-labelledby="copilot-title" hidden={hidden} data-testid="chat-dock">
      <header className="chat-head">
        <h2 id="copilot-title" className="chat-title">Copilot</h2>
        {s.busy ? <Badge status="running">thinking…</Badge> : <span className="muted small">idle</span>}
        <span className="grow" />
        {s.busy && <button className="danger small" onClick={() => stop.mutate()} disabled={stop.isPending} data-testid="chat-stop">Stop</button>}
        {onClose && <IconButton label="Hide the copilot" glyph="close" onClick={onClose} data-testid="chat-close" />}
      </header>
      <div className="chat-log" ref={scroller}
           onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40; }}>
        {s.items === null && <div className="muted small">Loading history…</div>}
        {s.items?.length === 0 && <div className="muted small">Ask about the data, configs or runs. Jobs run in the background; you can keep chatting.</div>}
        {s.items?.map((it) => <ChatItem key={it.key} pid={pid} item={it} onResolved={(id, st) => dispatch({ type: "resolved", id, status: st })} />)}
      </div>
      {s.queue.length > 0 && (
        <div className="chat-queue" data-testid="chat-queue">
          {s.queue.map((q, i) => (
            <div key={i} className="queued-item"><Badge status="queued">queued</Badge> <span className="ellipsis">{q.source === "system" ? q.text.replace(/^\[system\]\s*/, "notice: ") : q.source === "confirmation" ? `approval ${q.text}` : q.text}</span></div>
          ))}
        </div>
      )}
      <form className="chat-input" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        {pending && <div className="small warn-text">An approval is pending: sending a message denies it with your text as the comment.</div>}
        <textarea value={text} rows={3} placeholder={s.busy ? "Agent is busy; your message will be queued…" : "Message the copilot (Enter to send, Shift+Enter for newline)"}
                  data-testid="chat-input"
                  onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); submit(); } }} />
        <div className="row between">
          <span className="muted small">{send.isPending ? "sending…" : ""}</span>
          <button className="primary" type="submit" disabled={!text.trim()}>Send</button>
        </div>
      </form>
    </aside>
  );
}

function ChatItem({ pid, item, onResolved }: { pid: string; item: Item; onResolved: (id: string, s: ConfStatus) => void }) {
  switch (item.kind) {
    case "user": return <div className="msg user"><div className="bubble">{item.text}</div></div>;
    case "system": return <div className="msg system"><span className="small">⚙ {item.text}</span></div>;
    case "error": return <div className="msg error small">{item.text}</div>;
    case "confirmation": return <ConfirmCard pid={pid} item={item} onResolved={onResolved} />;
    case "assistant":
      return (
        <div className="msg assistant">
          {item.segs.map((g, i) => g.type === "text"
            ? <Markdown key={i} text={g.text} />
            : <ToolCard key={g.id || i} seg={g} />)}
          {item.cancelled && <div className="small muted">⏹ stopped</div>}
        </div>
      );
  }
}

function ToolCard({ seg }: { seg: Extract<Seg, { type: "tool" }> }) {
  const [open, setOpen] = useState(false);
  const resp = seg.response as { status?: string; error?: string } | undefined;
  const failed = resp?.status === "error";
  return (
    <div className={`tool ${failed ? "failed" : ""}`}>
      <button type="button" className="tool-head" onClick={() => setOpen(!open)}>
        <span className="chev">{open ? "▾" : "▸"}</span>
        <span className="mono">{seg.name}</span>
        <span className="grow" />
        {!seg.done ? <span className="small muted">{seg.cancelled ? "stopped" : "running…"}</span> : failed ? <span className="small bad-text">error</span> : <span className="small ok-text">done</span>}
      </button>
      {failed && !open && <div className="small bad-text tool-err">{resp?.error}</div>}
      {open && (
        <div className="tool-body">
          <div className="small muted">args</div>
          <pre className="json">{JSON.stringify(seg.args ?? {}, null, 2)}</pre>
          {seg.done && <><div className="small muted">result</div><pre className="json">{JSON.stringify(seg.response, null, 2)?.slice(0, 8000)}</pre></>}
        </div>
      )}
    </div>
  );
}

/** Plain names for the tools that need approval (fallback: the tool name in words). */
const TOOL_LABEL: Record<string, string> = {
  submit_fit: "Start a fit", start_experiment: "Start an experiment", set_priors: "Set priors",
  approve_prior_proposal: "Approve a prior proposal", approve_config_priors: "Approve a config's priors",
  approve_package: "Approve a data package", save_brief: "Save the brief", approve_brief: "Approve the brief",
  add_expectations: "Add expectations", update_expectation: "Change an expectation", remove_expectations: "Remove expectations",
  fetch_public_series: "Fetch public data",
};
const toolLabel = (tool: string) => TOOL_LABEL[tool] ?? tool.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());

/** An approval asked for by the copilot: what it wants to do and why, the details folded away,
 *  then Approve / Deny (and Edit for the raw arguments). */
function ConfirmCard({ pid, item, onResolved }: { pid: string; item: Extract<Item, { kind: "confirmation" }>; onResolved: (id: string, s: ConfStatus) => void }) {
  const [comment, setComment] = useState("");
  const [editing, setEditing] = useState(false);
  const [argsText, setArgsText] = useState(() => JSON.stringify(item.args, null, 2));
  const [parseErr, setParseErr] = useState<string | null>(null);
  const resolve = useMutation({
    mutationFn: (confirmed: boolean) => {
      let payload: Record<string, unknown> | null = null;
      if (confirmed && editing) {
        const parsed = JSON.parse(argsText); // validated in onClick
        if (JSON.stringify(parsed) !== JSON.stringify(item.args)) payload = { args: parsed };
      }
      return api.chatConfirm(pid, item.id, { confirmed, comment: comment.trim() || null, payload });
    },
    onSuccess: (_, confirmed) => onResolved(item.id, confirmed ? "approved" : "denied"),
  });
  const approve = () => {
    if (editing) {
      try { JSON.parse(argsText); setParseErr(null); } catch (e) { setParseErr(errMsg(e)); return; }
    }
    resolve.mutate(true);
  };
  const isPending = item.status === "pending";
  const label = toolLabel(item.tool);
  return (
    <article className="approval-card" data-status={item.status} data-testid="confirm-card" aria-label={`Approval: ${label}`}>
      <div className="approval-head">
        <span className="approval-kicker">{isPending ? "Needs your approval" : "Approval"}</span>
        <Badge status={item.status} />
      </div>
      <h3 className="approval-title">{label}</h3>
      {item.hint && <p className="approval-why">{item.hint}</p>}
      <ConfirmSummary pid={pid} tool={item.tool} args={item.args} />
      <details className="approval-args" open={editing || undefined}>
        <summary>Details for <span className="mono">{item.tool}</span></summary>
        {editing && isPending ? (
          <textarea className="mono small" aria-label="Tool arguments (JSON)" rows={Math.min(12, argsText.split("\n").length + 1)} value={argsText} onChange={(e) => setArgsText(e.target.value)} />
        ) : (
          <pre className="json">{JSON.stringify(item.args, null, 2)}</pre>
        )}
      </details>
      {parseErr && <div className="small bad-text">Invalid JSON: {parseErr}</div>}
      {isPending && (
        <>
          <input className="approval-comment" placeholder="Comment (optional, sent with your answer)" aria-label="Comment" value={comment} onChange={(e) => setComment(e.target.value)} />
          <div className="approval-actions">
            <Button variant="primary" size="sm" onClick={approve} disabled={resolve.isPending}>Approve{editing ? " with edits" : ""}</Button>
            <Button variant="danger" size="sm" onClick={() => resolve.mutate(false)} disabled={resolve.isPending}>Deny</Button>
            <Button variant="ghost" size="sm" onClick={() => setEditing(!editing)}>{editing ? "Cancel edit" : "Edit"}</Button>
          </div>
          {resolve.error && <div className="small bad-text">{errMsg(resolve.error)}</div>}
        </>
      )}
    </article>
  );
}
