import { useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { Card, DataTable, EmptyState, SectionNav, Skeleton, type Column } from "../components";
import { fmtBig, fmtTime, href, navigate, prepSessions, useFiles, useJobs, usePackages, type Route } from "../lib";
import { ErrorBox, Panel } from "../ui";
import { DataPrepPanel, prepRoute } from "./DataPrepPanel";
import { FileInspector } from "./FileInspector";
import { ImportWizard, importRoute } from "./ImportWizard";
import { IssueCountBadges, PackageStatusBadge, ReproMark, roleCounts } from "./PackageBits";
import { PackageDetail, SOURCE_LABEL } from "./PackageDetail";
import { OriginNote, PublicDataPanel } from "./PublicDataPanel";
import { JobNotice } from "./Jobs";

/**
 * Data area (UX slice U3). Pages (in-tab routes):
 *   #/p/{pid}/data                          packages (or files, while the project has no packages)
 *   #/p/{pid}/data/packages                 packages, always
 *   #/p/{pid}/data/{packageId}[?from=]      one package
 *   #/p/{pid}/data/files[?inspect=&sheet=]  uploaded files, file inspector, public data, recipes
 *   #/p/{pid}/data/import[?file=|?spec=]    import wizard
 *   #/p/{pid}/data/prep[?job=]              data-prep agent
 * Old links with ?inspect= and no page still open the file inspector.
 */
type Section = "packages" | "package" | "files" | "import" | "prep";

export const filesRoute = (pid: string, q: Route["q"] = {}): Route => ({ pid, tab: "data", item: "files", q });

export function DataView({ pid, item, q = {} }: { pid: string; item?: string; q?: Route["q"] }) {
  const pkgs = usePackages(pid);
  const num = (x?: string) => (x != null && x !== "" && Number.isFinite(Number(x)) ? Number(x) : undefined);
  const inspect = num(q.inspect);
  const section: Section | null =
    item === "import" ? "import" : item === "prep" ? "prep" : item === "packages" ? "packages"
      : item === "files" || (!item && inspect != null) ? "files"
        : item ? "package"
          // a new project starts with uploads; once there are packages, they are what matters
          : pkgs.data ? (pkgs.data.length ? "packages" : "files") : null;
  return (
    <div className="data-view">
      <DataNav pid={pid} section={section === "package" ? "packages" : section} />
      {section === null && <Skeleton lines={4} label="Loading the data" />}
      {section === "packages" && <PackagesPage pid={pid} />}
      {section === "package" && <PackageDetail key={item} pid={pid} id={item!} from={q.from} />}
      {section === "files" && <FilesPage pid={pid} inspect={inspect} sheet={q.sheet} />}
      {section === "import" && <ImportWizard pid={pid} specId={num(q.spec)} fileId={num(q.file)} />}
      {section === "prep" && <DataPrepPanel pid={pid} jobId={num(q.job)} />}
    </div>
  );
}

function DataNav({ pid, section }: { pid: string; section: Section | null }) {
  const running = prepSessions(useJobs(pid, false).data ?? []).filter((s) => s.active).length;
  const drafts = (usePackages(pid).data ?? []).filter((p) => p.status === "draft").length;
  return (
    <SectionNav label="Data pages" current={section ?? ""} items={[
      { id: "packages", label: "Packages", href: href({ pid, tab: "data", item: "packages" }),
        count: drafts, countTone: "attention", countLabel: `${drafts} draft${drafts === 1 ? "" : "s"} to review`, testid: "data-nav-packages" },
      { id: "files", label: "Files", href: href(filesRoute(pid)), testid: "data-nav-files" },
      { id: "import", label: "Import wizard", href: href(importRoute(pid)), testid: "data-nav-import" },
      { id: "prep", label: "Data-prep agent", href: href(prepRoute(pid)),
        count: running, countLabel: `${running} session${running === 1 ? "" : "s"} running`, testid: "data-nav-prep" },
    ]} />
  );
}

// ------------------------------------------------------------------ files

function FilesPage({ pid, inspect, sheet }: { pid: string; inspect?: number; sheet?: string }) {
  return (
    <div className="data-page">
      <FilesCard pid={pid} inspecting={inspect} />
      {inspect != null && (
        <FileInspector key={inspect} pid={pid} fileId={inspect} sheet={sheet}
                       onSheet={(sh) => navigate(filesRoute(pid, { inspect: String(inspect), sheet: sh }))}
                       onClose={() => navigate(filesRoute(pid))}
                       actions={<a className="button" href={href(importRoute(pid, { file: String(inspect) }))}>Import…</a>} />
      )}
      <RecipesIfAny pid={pid} />
      <PublicDataPanel pid={pid} />
    </div>
  );
}

type FileRow = S["FileOut"];

function FilesCard({ pid, inspecting }: { pid: string; inspecting?: number }) {
  const qc = useQueryClient();
  const files = useFiles(pid);
  const input = useRef<HTMLInputElement>(null);
  const upload = useMutation({
    mutationFn: (fs: File[]) => api.uploadFiles(pid, fs),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["files", pid] });
      if (input.current) input.current.value = "";
    },
  });
  const columns: Column<FileRow>[] = [
    { key: "name", header: "File", sortValue: (f) => f.filename,
      cell: (f) => <>{f.filename}<OriginNote origin={f.origin} /></> },
    { key: "size", header: "Size", numeric: true, sortValue: (f) => f.size, cell: (f) => `${fmtBig(f.size)}B` },
    { key: "uploaded", header: "Uploaded", sortValue: (f) => f.uploaded_at,
      cell: (f) => <span title={`sha256 ${f.sha256}`}>{fmtTime(f.uploaded_at)}</span> },
    { key: "actions", header: "Actions", cell: (f) => (
      <span className="ui-row">
        <a className="ui-btn" data-size="sm" href={href(filesRoute(pid, { inspect: String(f.id) }))} data-testid={`inspect-${f.id}`}
           title="Sheets, column profile and first rows">Inspect</a>
        <a className="ui-btn" data-size="sm" href={href(importRoute(pid, { file: String(f.id) }))} data-testid={`import-${f.id}`}
           title="Build packages from this file with the import wizard">Import…</a>
      </span>
    ) },
  ];
  return (
    <Card title="Files" flush testid="files-card" actions={
      <label className="ui-btn" data-variant="primary">
        {upload.isPending ? "Uploading…" : "Upload files"}
        <input ref={input} type="file" multiple hidden data-testid="file-input"
               onChange={(e) => { const fs = Array.from(e.target.files ?? []); if (fs.length) upload.mutate(fs); }} />
      </label>
    }>
      <div className="card-pad"><ErrorBox error={upload.error || files.error} /></div>
      {files.data?.length === 0
        ? <div className="card-pad"><EmptyState title="No files yet">Upload the model data file and, if you have one, the variable dictionary. Excel and CSV both work.</EmptyState></div>
        : <DataTable caption="Uploaded files" captionHidden columns={columns} rows={files.data ?? []} rowKey={(f) => String(f.id)}
                     selectedKey={inspecting != null ? String(inspecting) : null} initialSort={{ key: "uploaded", dir: "descending" }} />}
    </Card>
  );
}

/** Filename hints per recipe input role; falls back to matching the role's words. */
const ROLE_HINTS: Record<string, RegExp> = {
  model_data: /model.?data/i,
  dictionary: /dictionary|response curve|report|meridian/i,
};

function guessFile(role: string, files: S["FileOut"][], taken: Set<number>): number | undefined {
  const free = files.filter((f) => !taken.has(f.id));
  const hint = ROLE_HINTS[role];
  const byHint = hint && free.find((f) => hint.test(f.filename));
  if (byHint) return byHint.id;
  const words = role.split(/[_\W]+/).filter(Boolean);
  return free.find((f) => words.some((w) => f.filename.toLowerCase().includes(w.toLowerCase())))?.id;
}

function useRecipes(pid: string) {
  return useQuery({ queryKey: ["recipes", pid], queryFn: () => api.listRecipes(pid), staleTime: 60_000 });
}

function RecipePanel({ pid }: { pid: string }) {
  const recipes = useRecipes(pid);
  const files = useFiles(pid).data ?? [];
  const [name, setName] = useState<string>("");
  const [chosen, setChosen] = useState<Record<string, number | undefined>>({});
  const [handle, setHandle] = useState<S["JobHandle"] | null>(null);
  // nothing preselected: a recipe is a deliberate choice
  const recipe = recipes.data?.find((r) => r.name === name);

  // Defaults per role: explicit choice, else a filename guess.
  const assignment = useMemo(() => {
    const out: Record<string, number | undefined> = {};
    const taken = new Set<number>();
    for (const role of recipe?.inputs ?? []) {
      const id = chosen[role] ?? guessFile(role, files, taken);
      out[role] = id;
      if (id != null) taken.add(id);
    }
    return out;
  }, [recipe, chosen, files]);

  const run = useMutation({
    mutationFn: () => api.runRecipe(pid, {
      recipe: recipe!.name,
      files: Object.entries(assignment).map(([role, file_id]) => ({ role, file_id: file_id! })),
    }),
    onSuccess: setHandle,
  });
  const ready = recipe && Object.values(assignment).every((v) => v != null);

  return (
    <Panel title="Run recipe">
      <form className="form" onSubmit={(e) => { e.preventDefault(); if (ready) run.mutate(); }}>
        <label>Recipe
          <select value={name} data-testid="recipe-select" onChange={(e) => { setName(e.target.value); setChosen({}); }}>
            <option value="">— choose a recipe —</option>
            {(recipes.data ?? []).map((r) => <option key={r.name} value={r.name}>{r.name}</option>)}
          </select>
        </label>
        {recipe && (
          <>
            <p className="muted small">{recipe.description}</p>
            {recipe.inputs.map((role) => (
              <label key={role}>{role}
                <select value={assignment[role] ?? ""} data-testid={`recipe-role-${role}`}
                        onChange={(e) => setChosen({ ...chosen, [role]: e.target.value ? Number(e.target.value) : undefined })}>
                  <option value="">— choose file —</option>
                  {files.map((f) => <option key={f.id} value={f.id}>{f.filename}</option>)}
                </select>
              </label>
            ))}
            <div className="row gap">
              <button className="primary" type="submit" disabled={!ready || run.isPending}>Run recipe</button>
              {!files.length && <span className="muted small">Upload files first.</span>}
            </div>
          </>
        )}
      </form>
      <ErrorBox error={run.error || recipes.error} />
      <JobNotice pid={pid} handle={handle} onClose={() => setHandle(null)} />
    </Panel>
  );
}

/** Recipes only for projects that have them (client-specific recipes are opt-in, see recipes.available). */
function RecipesIfAny({ pid }: { pid: string }) {
  const recipes = useRecipes(pid);
  return recipes.data?.length ? <RecipePanel pid={pid} /> : null;
}

// ------------------------------------------------------------------ packages

type Pkg = S["PackageSummary"];

function PackagesPage({ pid }: { pid: string }) {
  const pkgs = usePackages(pid);
  const [showRejected, setShowRejected] = useState(false);
  const all = pkgs.data ?? [];
  const nRejected = all.filter((p) => p.status === "rejected").length;
  const shown = all.filter((p) => showRejected || p.status !== "rejected");
  const nVars = (p: Pkg) => Object.values(p.roles ?? {}).reduce((a, b) => a + b, 0);
  const columns: Column<Pkg>[] = [
    { key: "name", header: "Package", sortValue: (p) => p.name,
      cell: (p) => <><a href={href({ pid, tab: "data", item: p.id })}>{p.name}</a><div className="ui-mono ui-muted">{p.id}</div></> },
    { key: "status", header: "Status", sortValue: (p) => p.status, cell: (p) => <PackageStatusBadge status={p.status} /> },
    { key: "variant", header: "Variant", sortValue: (p) => p.variant, cell: (p) => p.variant },
    { key: "period", header: "Period", sortValue: (p) => p.start, cell: (p) => <span className="nowrap">{p.start} → {p.end}</span> },
    { key: "weeks", header: "Weeks", numeric: true, sortValue: (p) => p.n_times, cell: (p) => p.n_times },
    { key: "geos", header: "Geos", numeric: true, sortValue: (p) => p.n_geos, cell: (p) => p.n_geos },
    { key: "vars", header: "Variables", numeric: true, sortValue: nVars,
      cell: (p) => <span title={roleCounts(p.roles)}>{nVars(p)}</span> },
    { key: "validation", header: "Validation", sortValue: (p) => p.n_errors * 1000 + p.n_warnings,
      cell: (p) => <IssueCountBadges errors={p.n_errors} warnings={p.n_warnings} /> },
    { key: "source", header: "Source", sortValue: (p) => p.source,
      cell: (p) => <span className="nowrap">{SOURCE_LABEL[p.source] ?? p.source} <ReproMark value={p.reproducible} /></span> },
    { key: "created", header: "Created", sortValue: (p) => p.created_at, cell: (p) => <span className="nowrap">{fmtTime(p.created_at)}</span> },
  ];
  return (
    <div className="data-page">
      <Card title="Data packages" flush testid="packages-card" actions={<>
        {nRejected > 0 && (
          <label className="ui-check"><input type="checkbox" checked={showRejected} onChange={(e) => setShowRejected(e.target.checked)} data-testid="show-rejected" /> Show rejected ({nRejected})</label>
        )}
        <a className="ui-btn" href={href(prepRoute(pid))}>Ask the data-prep agent</a>
        <a className="ui-btn" data-variant="primary" href={href(importRoute(pid))}>Import data</a>
      </>}>
        <div className="card-pad"><ErrorBox error={pkgs.error} /></div>
        {all.length === 0 && pkgs.data ? (
          <div className="card-pad">
            <EmptyState title="No packages yet"
                        action={<a className="ui-btn" data-variant="primary" href={href(filesRoute(pid))}>Upload files</a>}>
              A package is the model-ready version of your data. Upload files, then build one with the import wizard or the data-prep agent.
            </EmptyState>
          </div>
        ) : (
          <DataTable caption="Data packages" captionHidden columns={columns} rows={shown} rowKey={(p) => p.id}
                     initialSort={{ key: "created", dir: "descending" }} testid="packages-table"
                     rowClassName={(p) => (p.status === "rejected" ? "dim" : undefined)} />
        )}
      </Card>
    </div>
  );
}
