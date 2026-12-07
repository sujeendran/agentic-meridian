/** Channel taxonomy (Brief tab): effective channel type per variable, with project overrides. */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type S } from "../api/client";
import { useTaxonomy } from "../lib";
import { Badge, Empty, ErrorBox, Panel, Toggle } from "../ui";

type Role = "all" | "media" | "non_media" | "control";
const ROLES: { id: Role; label: string }[] = [
  { id: "all", label: "all" }, { id: "media", label: "media" }, { id: "non_media", label: "non-media" }, { id: "control", label: "controls" },
];

export function TaxonomyPanel({ pid }: { pid: string }) {
  const qc = useQueryClient();
  const tax = useTaxonomy(pid);
  const [role, setRole] = useState<Role>("all");
  const [byDriver, setByDriver] = useState<Record<string, boolean>>({});
  const set = useMutation({
    mutationFn: (items: S["TaxonomyEntry"][]) => api.setChannelTypes(pid, { items }),
    onSuccess: (out) => {
      qc.setQueryData(["taxonomy", pid, null], out);
      qc.invalidateQueries({ queryKey: ["taxonomy", pid] });
      qc.invalidateQueries({ queryKey: ["expectation-check", pid] });
    },
  });
  const t = tax.data;
  const types = t?.channel_types ?? [];
  const all = t?.rows ?? [];
  const rows = all.filter((r) => role === "all" || r.role === role);
  const nOverrides = all.filter((r) => r.override).length;
  const label = (id?: string | null) => (id ? types.find((x) => x.id === id)?.label ?? id : "—");
  const driverKey = (r: S["TaxonomyRow"]) => byDriver[r.variable] ?? r.override === "driver";

  return (
    <Panel title={`Channel taxonomy${all.length ? ` (${all.length} variables, ${nOverrides} overridden)` : ""}`}
           actions={<Toggle label="Role" value={role} options={ROLES} onChange={setRole} />}>
      <ErrorBox error={tax.error || set.error} />
      {tax.isPending && <div className="muted small">Loading…</div>}
      {t && all.length === 0 && <Empty>No data package yet: build one in the Data tab.</Empty>}
      {rows.length > 0 && (
        <div className="scroll-x">
          <table className="grid dense" data-testid="taxonomy-table">
            <thead>
              <tr>
                <th>Variable</th><th>Role</th><th>Driver</th><th>Dictionary type</th><th>Channel type</th><th>Override</th>
                <th title="Set the type for every variable of this driver (e.g. all year splits)">Apply to driver</th><th />
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const toDriver = !!r.driver && driverKey(r);
                const known = types.some((x) => x.id === r.channel_type);
                return (
                  <tr key={r.variable}>
                    <td>{r.name} {r.name !== r.variable && <span className="mono muted small">{r.variable}</span>}</td>
                    <td><span className={`role role-${r.role}`}>{r.role}</span></td>
                    <td className="small">{r.driver ?? "—"}</td>
                    <td className="small muted">{label(r.dictionary_type)}</td>
                    <td>
                      <select value={r.channel_type ?? ""} disabled={set.isPending} aria-label={`Channel type of ${r.name}`}
                              onChange={(e) => e.target.value && set.mutate([{ key: toDriver ? r.driver! : r.variable, channel_type: e.target.value }])}>
                        {!r.channel_type && <option value="">— none —</option>}
                        {r.channel_type && !known && <option value={r.channel_type}>{r.channel_type} (unknown)</option>}
                        {types.map((x) => <option key={x.id} value={x.id} title={x.description || undefined}>{x.label}</option>)}
                      </select>
                    </td>
                    <td>{r.override && <Badge status="review">by {r.override === "driver" ? `driver ${r.driver}` : "variable"}</Badge>}</td>
                    <td>
                      <label className="inline small" title={r.driver ? `key = ${r.driver}` : "no driver"}>
                        <input type="checkbox" disabled={!r.driver} checked={toDriver}
                               onChange={(e) => setByDriver({ ...byDriver, [r.variable]: e.target.checked })} /> {r.driver ? "driver" : ""}
                      </label>
                    </td>
                    <td>
                      {r.override && (
                        <button className="ghost small" disabled={set.isPending} title="Remove the override (back to the dictionary type)"
                                onClick={() => set.mutate([{ key: r.override === "driver" ? r.driver! : r.variable, channel_type: "" }])}>reset</button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="muted small">
        Types drive type-level expectations (e.g. “ROAS of linear TV 1.5–4”) and prior proposals. Overrides are per project and
        don't change data packages. The vocabulary is edited in <a href="#/settings">Settings</a>.
      </p>
    </Panel>
  );
}
