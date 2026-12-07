/**
 * A package's dictionary: read-only table, or the roles editor (edit_package_dictionary) that
 * saves the edits as a new package version (same data, re-validated) and opens it.
 */
import { useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { navigate, useTaxonomy } from "../lib";
import { useConfirm } from "../components";
import { ErrorBox, Panel } from "../ui";
import { missingReasons, RolesTable, toEdits, type Edits, type Highlight, type RoleRow } from "./RolesTable";

type Var = S["VariableDef"];

export function dictRow(v: Var): RoleRow {
  const media = v.exposure_column || v.spend_column;
  return {
    id: v.id, name: v.name, role: v.role, driver: v.driver, channel_type: v.channel_type, period: v.period, unit: v.unit,
    reason: v.excluded_reason, note: v.transform,
    columns: media ? `${v.exposure_column ?? ""}${v.spend_column ? ` / ${v.spend_column}` : ""}` : v.column ?? "",
  };
}

export function DictionaryPanel({ pid, pkg, highlight }: { pid: string; pkg: S["PackageDetail"]; highlight?: Highlight | null }) {
  const qc = useQueryClient();
  const s = pkg.summary;
  const rows = useMemo(() => (pkg.dictionary ?? []).map(dictRow), [pkg.dictionary]);
  const channelTypes = (useTaxonomy(pid, s.id).data?.channel_types ?? []).map((t) => t.id);
  const [editing, setEditing] = useState(false);
  const [edits, setEdits] = useState<Edits>({});
  const [name, setName] = useState("");
  const [note, setNote] = useState("");
  const missing = missingReasons(rows, edits);
  const n = Object.keys(edits).length;
  const confirm = useConfirm();
  const save = useMutation({
    mutationFn: () => api.editPackageDictionary(pid, { package_id: s.id, edits: toEdits(edits), name: name.trim() || null, note }),
    onSuccess: (r) => {
      for (const k of ["packages", "package", "state", "taxonomy"]) qc.invalidateQueries({ queryKey: [k, pid] });
      setEdits({});
      setEditing(false);
      navigate({ pid, tab: "data", item: r.package_id, q: { from: r.parent_id } });
    },
  });
  const stop = async () => {
    if (n && !(await confirm({ title: `Discard ${n} edited variable${n === 1 ? "" : "s"}?`, tone: "danger", confirmLabel: "Discard",
                                 body: "The package stays as it is; only your unsaved edits are dropped." }))) return;
    setEdits({});
    setEditing(false);
  };

  return (
    <Panel title={<>Dictionary <span className="muted small">{rows.length} variables</span></>} actions={
      editing ? <button onClick={stop}>{n ? "Discard edits" : "Stop editing"}</button>
        : <button onClick={() => setEditing(true)} disabled={!rows.length} data-testid="edit-dictionary"
                  title="Change roles, names, drivers, types, periods; saves a new package version">Edit dictionary</button>
    }>
      {editing && (
        <div className="savebar-inline">
          <div className="row gap wrap">
            <b>{n ? `${n} variable${n === 1 ? "" : "s"} edited` : "Edit roles, names, drivers, types, periods, units and reasons below."}</b>
            <input placeholder={`New version name (default: ${s.name})`} value={name} onChange={(e) => setName(e.target.value)} />
            <input className="grow" placeholder="Note (why; kept in the package's prep.py)" value={note} onChange={(e) => setNote(e.target.value)} />
            <button className="primary" disabled={!n || missing.length > 0 || save.isPending} onClick={() => save.mutate()} data-testid="save-dictionary">
              {save.isPending ? "Saving…" : "Save as new version"}
            </button>
          </div>
          {missing.length > 0 && <div className="small bad-text">A reason is required for excluded / other variables: {missing.join(", ")}</div>}
          <div className="small muted">The package keeps its data; the new version gets its own id and is re-validated. This one stays as it is.</div>
          <ErrorBox error={save.error} />
        </div>
      )}
      <RolesTable rows={rows} edits={edits} onChange={setEdits} editable={editing} highlight={highlight}
                  channelTypes={channelTypes} testid="dictionary-table" />
    </Panel>
  );
}
