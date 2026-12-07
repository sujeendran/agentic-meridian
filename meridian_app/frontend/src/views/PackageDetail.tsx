/**
 * One data package (UX slice U3): its own page with key facts, the review (approve / reject drafts),
 * "New config from package" (approved only), and tabs for the dictionary (roles editor), validation
 * (issues link to dictionary rows) and comparison with another package.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { Banner, Glyph, Skeleton, Tabs } from "../components";
import { fmtTime, href, navigate, usePackage } from "../lib";
import { ErrorBox } from "../ui";
import { DictionaryPanel } from "./DictionaryEditor";
import { PackageCompare } from "./PackageCompare";
import { PackageStatusBadge, ReproMark } from "./PackageBits";
import type { Highlight } from "./RolesTable";
import { ValidationPanel } from "./ValidationPanel";

export const SOURCE_LABEL: Record<string, string> = {
  recipe: "recipe run", import: "import wizard", agent: "data-prep agent", edit: "dictionary edit", legacy: "before review (legacy)",
};

export function PackageDetail({ pid, id, from }: { pid: string; id: string; from?: string }) {
  const pkg = usePackage(pid, id);
  const qc = useQueryClient();
  const [cfgName, setCfgName] = useState("");
  const [highlight, setHighlight] = useState<Highlight | null>(null);
  // a freshly saved version opens on the comparison with the version it came from
  const [tab, setTab] = useState(from && from !== id ? "compare" : "variables");
  const create = useMutation({
    mutationFn: () => api.createConfig(pid, { package_id: id, name: cfgName || `${pkg.data?.summary.variant || pkg.data?.summary.name} default` }),
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: ["configs", pid] });
      navigate({ pid, tab: "model", item: c.id });
    },
  });
  const s = pkg.data?.summary;
  const status = s?.status || "approved";
  const usable = status === "approved";
  const blockedWhy = status === "draft" ? "Draft package: approve it first (configs can only use approved packages)"
    : status === "rejected" ? "Rejected package: configs can't use it (approve it to restore)" : undefined;
  const issues = pkg.data?.validation?.issues ?? [];
  const nErr = issues.filter((i) => i.severity === "error").length;
  const nWarn = issues.filter((i) => i.severity === "warning").length;
  // an issue names a variable id, or sometimes a source column: find its dictionary row
  const pick = (v: string) => {
    const dict = pkg.data?.dictionary ?? [];
    const row = dict.find((d) => d.id === v) ?? dict.find((d) => [d.column, d.exposure_column, d.spend_column].includes(v));
    setHighlight((h) => ({ id: row?.id ?? v, n: (h?.n ?? 0) + 1 }));
    setTab("variables");
  };

  return (
    <div className="data-page" data-testid="package-detail">
      <a className="back-link" href={href({ pid, tab: "data", item: "packages" })}><Glyph name="chevron-left" /> All packages</a>
      <ErrorBox error={pkg.error || create.error} />
      {!s && !pkg.error && <Skeleton lines={4} label="Loading the package" />}
      {s && (
        <>
          <header className="detail-head">
            <div className="detail-title-block">
              <h2 className="detail-title">{s.name} <PackageStatusBadge status={status} /></h2>
              <span className="ui-mono ui-muted">{s.id}</span>
            </div>
            <form className="detail-actions" onSubmit={(e) => { e.preventDefault(); if (usable) create.mutate(); }}>
              <input placeholder="Config name (optional)" aria-label="Name for the new config" value={cfgName}
                     onChange={(e) => setCfgName(e.target.value)} disabled={!usable} />
              <span title={blockedWhy}>
                <button className="ui-btn" data-variant="primary" type="submit" disabled={create.isPending || !usable} data-testid="create-config">
                  New config from package
                </button>
              </span>
            </form>
          </header>

          {from && from !== id && (
            <Banner tone="info">
              Saved as a new version of <a className="ui-mono" href={href({ pid, tab: "data", item: from })}>{from}</a> ({status}).
              The Compare tab shows what changed.
            </Banner>
          )}
          {from && from === id && <Banner tone="info">No change: the edits give the same package.</Banner>}

          <dl className="facts">
            <div><dt>Weeks</dt><dd>{s.n_times}</dd></div>
            <div><dt>Period</dt><dd>{s.start} → {s.end}</dd></div>
            <div><dt>Geography</dt><dd>{s.geo_column ? `${s.n_geos} geos` : "national"}</dd></div>
            {s.variant && <div><dt>Variant</dt><dd>{s.variant}</dd></div>}
            <div><dt>Source</dt><dd>{SOURCE_LABEL[s.source] ?? s.source}{s.recipe && s.source === "recipe" ? ` (${s.recipe})` : ""}</dd></div>
            <div><dt>Reproducible</dt><dd><ReproMark value={s.reproducible} /></dd></div>
            {s.raw_files.length > 0 && <div><dt>Raw files</dt><dd>{s.raw_files.map((f) => f.name).join(", ")}</dd></div>}
            <div><dt>Created</dt><dd>{s.created_by} · {fmtTime(s.created_at)}</dd></div>
          </dl>
          {s.description && <p className="ui-muted">{s.description}</p>}

          <PackageReview pid={pid} id={id} status={status} />

          <Tabs label="Package sections" value={tab} onChange={setTab} testid="package-tabs" tabs={[
            { id: "variables", label: `Variables (${pkg.data?.dictionary?.length ?? 0})`, testid: "package-tab-variables",
              content: pkg.data && <DictionaryPanel pid={pid} pkg={pkg.data} highlight={highlight} /> },
            { id: "validation", testid: "package-tab-validation",
              label: nErr ? `Validation: ${nErr} error${nErr === 1 ? "" : "s"}` : nWarn ? `Validation: ${nWarn} warning${nWarn === 1 ? "" : "s"}` : "Validation",
              content: pkg.data && <ValidationPanel issues={issues} ok={pkg.data.validation_ok} onPick={pick} /> },
            { id: "compare", label: "Compare", testid: "package-tab-compare",
              content: <PackageCompare pid={pid} id={id} initial={from} /> },
          ]} />
        </>
      )}
    </div>
  );
}

/** Approve / reject (with a reason). Drafts get both; approved can be rejected; rejected can be restored. */
function PackageReview({ pid, id, status }: { pid: string; id: string; status: string }) {
  const qc = useQueryClient();
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [note, setNote] = useState("");
  const refresh = () => { for (const k of ["packages", "package", "state"]) qc.invalidateQueries({ queryKey: [k, pid] }); };
  const approve = useMutation({ mutationFn: () => api.approvePackage(pid, { package_id: id, note }), onSuccess: () => { refresh(); setNote(""); } });
  const reject = useMutation({
    mutationFn: () => api.rejectPackage(pid, { package_id: id, reason }),
    onSuccess: () => { refresh(); setRejecting(false); setReason(""); },
  });
  const busy = approve.isPending || reject.isPending;
  return (
    <div className="ui-stack review-bar">
      {status === "draft" && (
        <Banner tone="warn" testid="package-review" actions={<>
          <input placeholder="Approval note (optional)" aria-label="Approval note" value={note} onChange={(e) => setNote(e.target.value)} />
          <button className="ui-btn" data-variant="primary" disabled={busy} onClick={() => approve.mutate()} data-testid="approve-package">Approve</button>
          <button className="ui-btn" disabled={busy} onClick={() => setRejecting(!rejecting)}>Reject…</button>
        </>}>
          <b>Draft.</b> Review the variables and validation below, then approve it so configs can use it.
        </Banner>
      )}
      {status === "rejected" && (
        <Banner tone="bad" actions={<button className="ui-btn" data-size="sm" disabled={busy} onClick={() => approve.mutate()}>Approve (restore)</button>}>
          Rejected: configs can't use it, and it's hidden from the config picker.
        </Banner>
      )}
      {status === "approved" && !rejecting && (
        <div><button className="ui-btn" data-variant="ghost" data-size="sm" disabled={busy} onClick={() => setRejecting(true)}>Reject this package…</button></div>
      )}
      {rejecting && (
        <form className="row gap" onSubmit={(e) => { e.preventDefault(); reject.mutate(); }}>
          <input className="grow" autoFocus placeholder="Reason (kept with the package status)" value={reason} onChange={(e) => setReason(e.target.value)} />
          <button className="danger" type="submit" disabled={busy || !reason.trim()} data-testid="reject-package">Reject package</button>
          <button type="button" onClick={() => setRejecting(false)}>Cancel</button>
        </form>
      )}
      <ErrorBox error={approve.error || reject.error} />
    </div>
  );
}
