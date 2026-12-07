/** What needs the user and what to do next, derived from the project state (no extra requests). */
import type { S } from "../../api/client";
import { ACTIVE, href } from "../../lib";

type State = S["ProjectState"];

export interface Attention {
  key: string;
  text: string;
  tone: "warn" | "info" | "bad";
  /** A page to open, or "chat" for an approval waiting in the copilot panel. */
  target: { href: string } | "chat";
}

export function attentionItems(pid: string, st: State, chatPending: number): Attention[] {
  const out: Attention[] = [];
  if (chatPending > 0) {
    out.push({ key: "chat", tone: "warn", target: "chat",
               text: chatPending === 1 ? "The copilot is waiting for your approval" : `${chatPending} approvals are waiting in the copilot` });
  }
  for (const p of st.packages.filter((x) => x.status === "draft")) {
    out.push({ key: `pkg-${p.id}`, tone: "warn", target: { href: href({ pid, tab: "data", item: p.id }) },
               text: `Review the draft package “${p.name}”` });
  }
  for (const pr of st.open_proposals.filter((x) => x.status === "ready")) {
    const cfg = st.configs.find((c) => c.id === pr.config_id);
    out.push({ key: `prop-${pr.id}`, tone: "info",
               target: { href: href({ pid, tab: "model", item: pr.config_id, q: { proposal: String(pr.id) } }) },
               text: `Prior proposal ${pr.id}${cfg ? ` for “${cfg.name}”` : ""} is ready to review` });
  }
  for (const c of st.configs.filter((x) => x.stage0_ok === false)) {
    out.push({ key: `s0-${c.id}`, tone: "bad", target: { href: href({ pid, tab: "model", item: c.id }) },
               text: `Stage-0 found problems in “${c.name}”` });
  }
  const last = latestRun(st);
  if (last?.status === "failed") {
    out.push({ key: `run-${last.id}`, tone: "bad", target: { href: href({ pid, tab: "runs", item: String(last.id) }) },
               text: `Run ${last.id} failed` });
  }
  return out;
}

export interface NextStep { text: string; detail: string; href: string; cta: string }

/** One suggestion, following the workflow: data → package → config → stage-0 → priors → fit → reference → budget. */
export function nextStep(pid: string, st: State): NextStep {
  const approved = st.packages.filter((p) => p.status === "approved");
  if (!st.packages.length) {
    return st.files.length
      ? { text: "Build a data package", detail: "Map the uploaded files with the import wizard, or ask the copilot's data-prep agent to do it.",
          href: href({ pid, tab: "data", item: "import" }), cta: "Open the import wizard" }
      : { text: "Upload your data", detail: "Add the model data file and, if you have one, the variable dictionary.",
          href: href({ pid, tab: "data" }), cta: "Go to Data" };
  }
  if (!approved.length) {
    const draft = st.packages.find((p) => p.status === "draft") ?? st.packages[0];
    return { text: "Approve a data package", detail: "Configs can only use approved packages.",
             href: href({ pid, tab: "data", item: draft.id }), cta: "Review the package" };
  }
  if (!st.configs.length) {
    return { text: "Create a config", detail: "A config says which variables, priors and settings a fit uses. Start from the approved package.",
             href: href({ pid, tab: "data", item: approved[0].id }), cta: "Open the package" };
  }
  const noStage0 = st.configs.find((c) => c.stage0_ok == null);
  const usable = st.configs.filter((c) => c.stage0_ok);
  if (!usable.length && noStage0) {
    return { text: `Run stage-0 for “${noStage0.name}”`, detail: "It checks the data and shows what the priors imply before any fit.",
             href: href({ pid, tab: "model", item: noStage0.id }), cta: "Open the config" };
  }
  const unapproved = usable.find((c) => !c.priors_approved);
  if (!st.runs.length && unapproved) {
    return { text: `Approve the priors for “${unapproved.name}”`, detail: "Fits use approved priors only. Review them, or ask the copilot to propose some.",
             href: href({ pid, tab: "model", item: unapproved.id }), cta: "Review the priors" };
  }
  if (!st.runs.length) {
    const ready = usable.find((c) => c.priors_approved) ?? usable[0] ?? st.configs[0];
    return { text: `Fit “${ready.name}”`, detail: "A quick fit takes a few minutes and runs in the background.",
             href: href({ pid, tab: "model", item: ready.id }), cta: "Open the config" };
  }
  if (st.runs.some((r) => ACTIVE.has(r.status))) {
    return { text: "A fit is running", detail: "You can keep working; the results appear under Runs when it finishes.",
             href: href({ pid, tab: "runs" }), cta: "See runs" };
  }
  if (!st.runs.some((r) => r.promoted)) {
    return { text: "Pick a reference run", detail: "Compare runs, or let an experiment screen variants and promote the best one.",
             href: href({ pid, tab: "experiments" }), cta: "Open experiments" };
  }
  return { text: "Plan the budget", detail: "Use the reference run's response curves to find a better split of spend.",
           href: href({ pid, tab: "optimize" }), cta: "Open the optimizer" };
}

export function latestRun(st: State) {
  return [...st.runs].sort((a, b) => b.created_at.localeCompare(a.created_at))[0];
}
