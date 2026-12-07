/** The project's expectations (Brief tab): add / edit / remove, restore company defaults. */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { toExpectation } from "../expectations";
import { fmtTime, useExpectations } from "../lib";
import { ErrorBox, Panel } from "../ui";
import { ExpectationList, type TargetOptions } from "./ExpectationEditor";

export function ExpectationsPanel({ pid, options, nameOf }: { pid: string; options: TargetOptions; nameOf?: (id: string) => string | undefined }) {
  const qc = useQueryClient();
  const [showRemoved, setShowRemoved] = useState(false);
  const list = useExpectations(pid, showRemoved);
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["expectations", pid] });
    qc.invalidateQueries({ queryKey: ["expectation-check", pid] });
  };
  const restoreDefaults = useMutation({ mutationFn: () => api.restoreCompanyDefaults(pid), onSuccess: refresh });
  const data = list.data ?? [];
  const byKey = new Map(data.map((x) => [String(x.id), x]));
  const rows = data.map((x) => ({
    key: String(x.id), e: toExpectation(x), active: x.active,
    title: `#${x.id} · added by ${x.created_by} ${fmtTime(x.created_at)} · updated ${fmtTime(x.updated_at)}`,
  }));
  const nActive = data.filter((x) => x.active).length;
  return (
    <Panel title={`Expectations (${nActive})`} actions={
      <label className="inline small">
        <input type="checkbox" checked={showRemoved} onChange={(e) => setShowRemoved(e.target.checked)} /> show removed
      </label>
    }>
      <ErrorBox error={list.error || restoreDefaults.error} />
      {list.isPending && <div className="muted small">Loading…</div>}
      {list.data && (
        <ExpectationList
          rows={rows} options={options} nameOf={nameOf}
          save={async (key, e) => {
            await (key == null ? api.addExpectations(pid, { items: [e] }) : api.updateExpectation(pid, { id: Number(key), expectation: e }));
            refresh();
          }}
          remove={async (key) => { await api.removeExpectations(pid, { ids: [Number(key)] }); refresh(); }}
          restore={async (key) => {
            const x = byKey.get(key);
            if (!x) return;
            await api.updateExpectation(pid, { id: x.id, expectation: toExpectation(x), active: true });
            refresh();
          }}
          toolbar={
            <button onClick={() => restoreDefaults.mutate()} disabled={restoreDefaults.isPending}
                    title="Re-add company-default expectations missing from this project (restores removed ones)">
              Restore company defaults
            </button>
          }
          emptyText="No expectations yet. Add them here, or tell the co-pilot what you expect (e.g. “TV ROAS 1.5–4, above display”)."
        />
      )}
      <p className="muted small">
        Pass = the model's mean lies in the range. ROAS is in outcome units per unit of spend; contribution, MAPE and wMAPE are in %;
        R² is a fraction. Checked against the prior (stage-0, Model tab) and each run's posterior (Runs tab).
      </p>
    </Panel>
  );
}
