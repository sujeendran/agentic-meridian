/**
 * Variables / dictionary table shared by the import wizard (always editable) and the package
 * detail (read-only, or the roles editor). Edits are kept by the caller as only the changed
 * fields per variable id, ready for edit_import_spec / edit_package_dictionary.
 */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { Raw } from "../api/client";
import { REASON_ROLES, ROLE_ORDER, type Role } from "./PackageBits";

export interface RoleRow {
  id: string;
  name: string;
  role: Role;
  driver?: string | null;
  channel_type?: string | null;
  period?: string | null;
  unit: string;
  /** excluded_reason */
  reason: string;
  /** Source column(s), display only. */
  columns: string;
  /** Read-only extra (a package's transform). */
  note?: string;
}

export interface RowEdit {
  role?: Role;
  name?: string;
  driver?: string | null;
  channel_type?: string | null;
  period?: string | null;
  unit?: string;
  excluded_reason?: string;
}
export type Edits = Record<string, RowEdit>;
export type EditField = keyof RowEdit;
export interface Highlight { id: string; n: number }

/** Nullable fields: an empty input means "no value" (null); the others stay strings. */
const NULLABLE = new Set<EditField>(["driver", "channel_type", "period"]);

/** Role not decided yet: 'other' with a reason starting "unassigned" (how suggest_import marks
 *  columns it could not classify). The build refuses a spec with any of these. */
export const isUnassigned = (r: { role: string; reason: string }) =>
  r.role === "other" && r.reason.trim().toLowerCase().startsWith("unassigned");

const origOf = (r: RoleRow, f: EditField): string | null | undefined => (f === "excluded_reason" ? r.reason : r[f]);
const same = (a: unknown, b: unknown) => (a ?? "") === (b ?? "");

/** The row with its edits applied. As on the server, moving into a model role clears the reason,
 *  and giving an unassigned row any other role drops its "unassigned: ..." hint. */
export function effective(r: RoleRow, e?: RowEdit): RoleRow {
  if (!e) return r;
  const out: RoleRow = { ...r };
  if (e.role !== undefined) out.role = e.role;
  if (e.name !== undefined) out.name = e.name;
  if (e.driver !== undefined) out.driver = e.driver;
  if (e.channel_type !== undefined) out.channel_type = e.channel_type;
  if (e.period !== undefined) out.period = e.period;
  if (e.unit !== undefined) out.unit = e.unit;
  if (e.excluded_reason !== undefined) out.reason = e.excluded_reason;
  else if (e.role !== undefined && (!REASON_ROLES.has(e.role) || (e.role !== "other" && isUnassigned(r)))) out.reason = "";
  return out;
}

/** Set one field of one row; a value equal to the original drops the field (and an empty edit drops the row). */
export function setEdit(edits: Edits, row: RoleRow, field: EditField, raw: string): Edits {
  const value = NULLABLE.has(field) && raw.trim() === "" ? null : raw;
  const cur: RowEdit = { ...edits[row.id] };
  if (same(value, origOf(row, field))) delete cur[field];
  else (cur as Record<string, unknown>)[field] = value;
  const next = { ...edits };
  if (Object.keys(cur).length) next[row.id] = cur;
  else delete next[row.id];
  return next;
}

export const toEdits = (edits: Edits): Raw["VariableEdit"][] => Object.entries(edits).map(([id, e]) => ({ id, ...e }));

/** Edited rows that end up excluded / other without a reason (the server requires one). */
export function missingReasons(rows: RoleRow[], edits: Edits): string[] {
  return rows.filter((r) => edits[r.id]).map((r) => effective(r, edits[r.id]))
    .filter((r) => REASON_ROLES.has(r.role) && !r.reason.trim()).map((r) => r.id);
}

/** Ask the table to switch its role filter (bump n to repeat the same request). */
export interface FilterRequest { role: string; n: number }

export function RolesTable({ rows, edits = {}, onChange, editable = false, highlight, filterRequest, channelTypes = [], testid }: {
  rows: RoleRow[];
  edits?: Edits;
  onChange?: (next: Edits) => void;
  editable?: boolean;
  highlight?: Highlight | null;
  filterRequest?: FilterRequest | null;
  channelTypes?: string[];
  testid?: string;
}) {
  const [role, setRole] = useState<string>("all");
  const [q, setQ] = useState("");
  const [editedOnly, setEditedOnly] = useState(false);
  const refs = useRef(new Map<string, HTMLTableRowElement>());
  const top = useRef<HTMLDivElement>(null);
  const listId = useId();

  const eff = useMemo(() => rows.map((r) => ({ orig: r, row: effective(r, edits[r.id]), edited: !!edits[r.id] })), [rows, edits]);
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    for (const x of eff) c[x.row.role] = (c[x.row.role] ?? 0) + 1;
    return c;
  }, [eff]);
  const nEdited = Object.keys(edits).length;
  const nUnassigned = eff.filter((x) => isUnassigned(x.row)).length;
  // the unassigned filter keeps rows that started unassigned, so they stay put while being decided
  const roleMatch = (x: RoleRow, orig: RoleRow) =>
    role === "all" || (role === "unassigned" ? isUnassigned(orig) || isUnassigned(x) : x.role === role);
  const needle = q.trim().toLowerCase();
  // the highlighted row is always shown, whatever the filters
  const shown = eff.filter((x) => x.orig.id === highlight?.id || (
    roleMatch(x.row, x.orig) && (!editedOnly || x.edited) &&
    (!needle || `${x.row.id} ${x.row.name} ${x.row.driver ?? ""} ${x.row.channel_type ?? ""} ${x.row.unit} ${x.row.columns}`.toLowerCase().includes(needle))));

  useEffect(() => {
    if (!filterRequest) return;
    setRole(filterRequest.role);
    setEditedOnly(false);
    setQ("");
    top.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [filterRequest]);

  useEffect(() => {
    if (highlight) refs.current.get(highlight.id)?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [highlight]);

  const change = (r: RoleRow, f: EditField, v: string) => {
    // choosing 'other' for an unassigned row keeps the role but asks for a real reason
    if (f === "role" && v === "other" && isUnassigned(r)) onChange?.(setEdit(edits, r, "excluded_reason", ""));
    else onChange?.(setEdit(edits, r, f, v));
  };
  const input = (r: RoleRow, x: RoleRow, f: EditField, cls = "", extra: Record<string, unknown> = {}) => {
    const value = f === "excluded_reason" ? x.reason : (x[f] ?? "");
    const changed = edits[r.id]?.[f] !== undefined;
    return <input className={`${cls} ${changed ? "changed" : ""}`} value={value} aria-label={`${f} of ${r.id}`}
                  onChange={(e) => change(r, f, e.target.value)} {...extra} />;
  };

  return (
    <div data-testid={testid} ref={top}>
      <div className="row gap wrap filters">
        <button type="button" className={`chip ${role === "all" ? "on" : ""}`} onClick={() => setRole("all")}>all {rows.length}</button>
        {(nUnassigned > 0 || role === "unassigned") && (
          <button type="button" className={`chip bad ${role === "unassigned" ? "on" : ""}`} onClick={() => setRole("unassigned")}
                  title="Role not decided yet: the build is blocked until each one has a role">unassigned {nUnassigned}</button>
        )}
        {ROLE_ORDER.filter((r) => counts[r]).map((r) => (
          <button type="button" key={r} className={`chip ${role === r ? "on" : ""}`} onClick={() => setRole(r)}>{r} {counts[r]}</button>
        ))}
        {nEdited > 0 && (
          <button type="button" className={`chip ${editedOnly ? "on" : ""}`} onClick={() => setEditedOnly(!editedOnly)}>edited {nEdited}</button>
        )}
        <input placeholder="Search id, name, driver, column…" value={q} onChange={(e) => setQ(e.target.value)} />
        <span className="muted small">{shown.length} shown</span>
      </div>
      {editable && <datalist id={listId}>{channelTypes.map((t) => <option key={t} value={t} />)}</datalist>}
      <div className="scroll-x">
        <table className={`grid dense ${editable ? "roles-edit" : ""}`}>
          <thead>
            <tr><th>ID</th><th>Name</th><th>Role</th><th>Driver</th><th>Type</th><th>Period</th><th>Unit</th><th>Column(s)</th><th>{editable ? "Reason" : "Note"}</th></tr>
          </thead>
          <tbody>
            {shown.map(({ orig: r, row: x, edited }) => {
              const needsReason = REASON_ROLES.has(x.role);
              const undecided = isUnassigned(x);
              const cls = [highlight?.id === r.id ? "hl-target" : "", undecided ? "hl-bad" : edited ? "hl-warn" : "",
                !editable && x.role === "excluded" ? "dim" : ""].join(" ");
              return (
                <tr key={r.id} className={cls} ref={(el) => { if (el) refs.current.set(r.id, el); else refs.current.delete(r.id); }}>
                  <td className="mono nowrap">{r.id}</td>
                  {editable ? (
                    <>
                      <td>{input(r, x, "name", "w-name")}</td>
                      <td>
                        <select className={`role-${x.role} ${edits[r.id]?.role !== undefined ? "changed" : ""} ${undecided ? "invalid" : ""}`}
                                value={undecided ? "" : x.role} aria-label={`role of ${r.id}`}
                                onChange={(e) => change(r, "role", e.target.value)}>
                          {undecided && <option value="" disabled>unassigned: choose…</option>}
                          {ROLE_ORDER.map((o) => <option key={o} value={o}>{o}</option>)}
                        </select>
                      </td>
                      <td>{input(r, x, "driver", "w-mid")}</td>
                      <td>{input(r, x, "channel_type", "w-mid", { list: listId })}</td>
                      <td>{input(r, x, "period", "w-short")}</td>
                      <td>{input(r, x, "unit", "w-mid")}</td>
                      <td className="mono small">{x.columns}</td>
                      <td>
                        {input(r, x, "excluded_reason", `w-reason ${(needsReason && !x.reason.trim()) || undecided ? "invalid" : ""}`,
                          { placeholder: needsReason ? "required: why not in the model" : "" })}
                      </td>
                    </>
                  ) : (
                    <>
                      <td>{x.name}</td>
                      <td>{undecided ? <span className="role role-unassigned">unassigned</span> : <span className={`role role-${x.role}`}>{x.role}</span>}</td>
                      <td>{x.driver}</td><td>{x.channel_type}</td><td>{x.period}</td><td>{x.unit}</td>
                      <td className="mono small">{x.columns}</td>
                      <td className="small muted">{x.reason || x.note}</td>
                    </>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
