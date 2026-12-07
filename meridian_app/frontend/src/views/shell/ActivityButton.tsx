/** Header "Activity": running jobs and what needs the user, in one popover with a count. */
import type { S } from "../../api/client";
import { PopoverButton } from "../../components";
import { href } from "../../lib";
import { JobsTray } from "../Jobs";
import { attentionItems, type Attention } from "./attention";

export function ActivityButton({ pid, state, chatPending, onOpenChat }: {
  pid: string; state?: S["ProjectState"]; chatPending: number; onOpenChat: () => void;
}) {
  const items = state ? attentionItems(pid, state, chatPending) : [];
  const running = state?.active_jobs.length ?? 0;
  const count = items.length + running;
  const name = ["Activity", running ? `${running} running` : "", items.length ? `${items.length} need${items.length === 1 ? "s" : ""} you` : ""]
    .filter(Boolean).join(", ");
  return (
    <PopoverButton title={name} testid="activity-button" panelTestid="activity-panel" panelLabel="Activity"
                   label={<>Activity{count > 0 && <span className="ui-count" data-tone={items.length ? "attention" : "run"} aria-hidden="true">{count}</span>}</>}>
      {(close) => (
        <div className="activity">
          <section aria-labelledby="activity-needs">
            <h3 id="activity-needs" className="activity-head">Needs you</h3>
            <AttentionList items={items} onOpenChat={() => { close(); onOpenChat(); }} empty="Nothing is waiting for you." />
          </section>
          <JobsTray pid={pid} />
          <a className="ui-popover-foot" href={href({ pid, tab: "jobs" })}>All jobs</a>
        </div>
      )}
    </PopoverButton>
  );
}

export function AttentionList({ items, onOpenChat, empty, testid }: { items: Attention[]; onOpenChat: () => void; empty: string; testid?: string }) {
  if (!items.length) return <p className="ui-muted attention-empty">{empty}</p>;
  return (
    <ul className="attention-list" data-testid={testid}>
      {items.map((it) => (
        <li key={it.key} data-tone={it.tone}>
          {it.target === "chat"
            ? <button type="button" className="attention-link" onClick={onOpenChat}>{it.text}</button>
            : <a className="attention-link" href={it.target.href}>{it.text}</a>}
        </li>
      ))}
    </ul>
  );
}
