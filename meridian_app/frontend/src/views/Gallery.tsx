/** Component gallery (#/gallery, not linked from the app): every shared component on synthetic demo data,
 *  for design review and the E2E checks. No client data belongs here. */
import { useMemo, useState } from "react";
import { theme, VegaChart, vlConfig, VL_SCHEMA } from "../charts";
import {
  Banner, Button, Card, DataTable, EmptyState, Field, Fieldset, IconButton, KeyStat, Logo, MenuButton,
  Skeleton, Spinner, SplitButton, StatusBadge, Stepper, Tabs, useConfirm, useDensity, useNotify, type Column,
} from "../components";

interface DemoRun { id: string; name: string; status: string; rhat: number | null; r2: number | null; roas: number | null; created: string }

const RUNS: DemoRun[] = [
  { id: "r12", name: "Demo brand, weekly, all media, wider TV prior", status: "succeeded", rhat: 1.004, r2: 0.912, roas: 1.84, created: "2026-11-30T10:12:00Z" },
  { id: "r11", name: "Demo brand, weekly, all media", status: "succeeded", rhat: 1.011, r2: 0.897, roas: 1.62, created: "2026-11-29T16:40:00Z" },
  { id: "r10", name: "Demo brand, organic search added", status: "failed", rhat: null, r2: null, roas: null, created: "2026-11-29T09:05:00Z" },
  { id: "r9", name: "Demo brand, quick screen", status: "running", rhat: null, r2: null, roas: null, created: "2026-12-01T08:30:00Z" },
  { id: "r8", name: "Demo brand, price and promo only", status: "succeeded", rhat: 1.032, r2: 0.784, roas: 0.92, created: "2026-11-27T14:22:00Z" },
];

const CHANNELS = [
  { channel: "TV", roas: 1.9, lo: 1.2, hi: 2.7 },
  { channel: "Paid search", roas: 3.4, lo: 2.6, hi: 4.1 },
  { channel: "Social", roas: 1.3, lo: 0.7, hi: 2.0 },
  { channel: "Online video", roas: 1.1, lo: 0.5, hi: 1.8 },
  { channel: "Radio", roas: 0.8, lo: 0.3, hi: 1.4 },
  { channel: "Print", roas: 0.6, lo: 0.2, hi: 1.1 },
];

const fmt3 = (x: number | null) => (x == null ? "—" : x.toFixed(3));
const fmt2 = (x: number | null) => (x == null ? "—" : x.toFixed(2));

const SWATCHES: [string, string, string][] = [
  ["Blue", "--c-blue", "Primary actions and links"], ["Teal", "--c-teal", "Chart series"],
  ["Amber", "--c-amber", "Warnings and chart series"], ["Red", "--c-red", "Errors and chart series"],
  ["Violet", "--c-violet", "Chart series"], ["Cyan", "--c-cyan", "Chart series"],
  ["Green", "--c-green", "Positive status"], ["Slate", "--c-slate", "Secondary text"],
];

const STEPS = [
  { id: "files", label: "Choose files" }, { id: "columns", label: "Map columns" },
  { id: "roles", label: "Assign roles" }, { id: "review", label: "Review" }, { id: "build", label: "Build package" },
];

export function Gallery() {
  const [density, setDensity] = useDensity();
  const confirm = useConfirm();
  const { toast, announce } = useNotify();
  const [lastAction, setLastAction] = useState("none yet");
  const [confirmResult, setConfirmResult] = useState("not asked");
  const [step, setStep] = useState("roles");
  const [tab, setTab] = useState("overview");

  const act = (what: string) => {
    setLastAction(what);
    toast({ message: `${what} (demo: nothing was queued)`, tone: "info", timeout: 6000 });
  };

  const columns = useMemo<Column<DemoRun>[]>(() => [
    { key: "name", header: "Run", cell: (r) => <a href="#/gallery">{r.name}</a>, sortValue: (r) => r.name, truncate: (r) => r.name, width: "40%" },
    { key: "status", header: "Status", cell: (r) => <StatusBadge status={r.status} />, sortValue: (r) => r.status },
    { key: "rhat", header: "Max R-hat", numeric: true, sortValue: (r) => r.rhat,
      cell: (r) => (r.status === "failed" ? <span className="ui-text-bad">diverged</span> : fmt3(r.rhat)) },
    { key: "r2", header: "R²", numeric: true, cell: (r) => fmt3(r.r2), sortValue: (r) => r.r2 },
    { key: "roas", header: "Total ROAS", numeric: true, cell: (r) => fmt2(r.roas), sortValue: (r) => r.roas },
    { key: "created", header: "Created", cell: (r) => new Date(r.created).toLocaleDateString(undefined, { month: "short", day: "numeric" }),
      sortValue: (r) => r.created },
  ], []);

  const roasSpec = useMemo(() => {
    const t = theme();
    // explicit order: a field sort conflicts across layers and Vega falls back to alphabetical
    const order = [...CHANNELS].sort((a, b) => b.roas - a.roas).map((c) => c.channel);
    const y = { field: "channel", type: "nominal", sort: order, title: null };
    return {
      $schema: VL_SCHEMA, width: "container", height: CHANNELS.length * 28, background: "transparent", config: vlConfig(t),
      data: { values: CHANNELS },
      layer: [
        { mark: { type: "rule", strokeWidth: 2, color: t.band, opacity: 0.6 }, encoding: { y, x: { field: "lo", type: "quantitative" }, x2: { field: "hi" } } },
        { mark: { type: "point", filled: true, size: 70, color: t.curve }, encoding: { y, x: { field: "roas", type: "quantitative", title: "ROAS (mean, 90% CI)" } } },
        { data: { values: [{ x: 1 }] }, mark: { type: "rule", strokeDash: [4, 4], color: t.breakeven }, encoding: { x: { field: "x", type: "quantitative" } } },
      ],
    };
  }, []);

  const shareSpec = useMemo(() => {
    const t = theme();
    const weeks = Array.from({ length: 26 }, (_, i) => i);
    // stack order: baseline at the bottom
    const rows = weeks.flatMap((w) => [
      { week: w, part: "Baseline", k: 0, value: 60 + 4 * Math.sin(w / 4) },
      { week: w, part: "Media", k: 1, value: 18 + 6 * Math.max(0, Math.sin(w / 3)) },
      { week: w, part: "Promo & price", k: 2, value: 9 + 3 * Math.cos(w / 5) },
      { week: w, part: "Organic", k: 3, value: 5 + (w % 6 === 0 ? 3 : 0) },
    ]);
    return {
      $schema: VL_SCHEMA, width: "container", height: 220, background: "transparent", config: vlConfig(t),
      data: { values: rows }, mark: { type: "area" },
      encoding: {
        x: { field: "week", type: "quantitative", title: "Week" },
        y: { field: "value", type: "quantitative", stack: "zero", title: "Sales (demo units)" },
        color: { field: "part", type: "nominal", title: null, sort: ["Baseline", "Media", "Promo & price", "Organic"],
                 scale: { domain: ["Baseline", "Media", "Promo & price", "Organic"], range: [t.baseline, t.media, t.nonMedia, t.organic] } },
        order: { field: "k", sort: "ascending" },
      },
    };
  }, []);

  return (
    <div className="gallery" data-testid="gallery">
      <header className="gallery-head">
        <Logo />
        <div className="gallery-title">
          <h1>Component gallery</h1>
          <p className="ui-muted">Shared components for the UX plan (slice U1), on demo data. Not linked from the app.</p>
        </div>
        <div role="group" aria-label="Density" className="ui-segmented">
          {(["comfortable", "compact"] as const).map((d) => (
            <button key={d} type="button" aria-pressed={density === d} onClick={() => setDensity(d)} data-testid={`g-density-${d}`}>
              {d === "comfortable" ? "Comfortable" : "Compact"}
            </button>
          ))}
        </div>
      </header>

      <div className="gallery-grid">
        <Card title="Theme" testid="g-brand">
          <div className="gallery-swatches">
            {SWATCHES.map(([name, token, role]) => (
              <div key={token} className="gallery-swatch">
                <span style={{ background: `var(${token})` }} aria-hidden="true" />
                <div><strong>{name}</strong> <span className="ui-mono">{token}</span><div className="ui-muted">{role}</div></div>
              </div>
            ))}
          </div>
          <div className="gallery-type">
            <h2>System UI typography</h2>
            <p>A platform-native sans-serif font is used throughout the application.</p>
            <div className="gallery-stats">
              <KeyStat label="Total ROAS" value="1.84" sub="90% CI 1.41 to 2.30" />
              <KeyStat label="Media share of sales" value="21.4%" sub="up from 18.9% last run" tone="ok" />
              <KeyStat label="Holdout MAPE" value="7.2%" sub="target under 10%" />
            </div>
          </div>
        </Card>

        <Card title="Actions" testid="g-actions">
          <div className="ui-row">
            <Button variant="primary" onClick={() => act("Primary")}>Primary</Button>
            <Button onClick={() => act("Secondary")}>Secondary</Button>
            <Button variant="ghost" onClick={() => act("Ghost")}>Ghost</Button>
            <Button variant="danger" onClick={() => act("Danger")}>Danger</Button>
            <Button disabled>Disabled</Button>
            <Button size="sm">Small</Button>
            <IconButton label="More options" glyph="more" onClick={() => act("More options")} />
            <IconButton label="Close" glyph="close" onClick={() => act("Close")} />
          </div>
          <div className="ui-row">
            <SplitButton label="Fit quick" groupLabel="Fit" moreLabel="More fit options" onClick={() => act("Fit quick")}
                         testid="g-split-main" moreTestid="g-split-more" menuTestid="g-split-menu"
                         items={[
                           { id: "full", label: "Fit full", hint: "about 40 min", onSelect: () => act("Fit full"), testid: "g-fit-full" },
                           { id: "custom", label: "Fit custom…", onSelect: () => act("Fit custom"), testid: "g-fit-custom" },
                           "separator",
                           { id: "off", label: "Fit on holdout weeks", disabled: true, onSelect: () => {} },
                         ]} />
            <MenuButton label="Actions" testid="g-menu" menuTestid="g-menu-list"
                        items={[
                          { id: "copy", label: "Copy to new config", onSelect: () => act("Copy"), testid: "g-menu-copy" },
                          { id: "rename", label: "Rename", onSelect: () => act("Rename"), testid: "g-menu-rename" },
                          "separator",
                          { id: "delete", label: "Delete", tone: "danger", onSelect: () => act("Delete"), testid: "g-menu-delete" },
                        ]} />
          </div>
          <p>Last action: <strong data-testid="g-last-action">{lastAction}</strong></p>
        </Card>

        <Card title="Dialog" testid="g-dialog">
          <p>Replaces the browser's own confirm pop-ups. Focus starts on Cancel for destructive actions.</p>
          <div className="ui-row">
            <Button variant="danger" data-testid="g-confirm-open" onClick={async () => {
              const ok = await confirm({
                title: "Delete the demo reference?", tone: "danger", confirmLabel: "Delete",
                body: "Its comparison numbers go with it. This can't be undone.",
              });
              setConfirmResult(ok ? "deleted" : "kept");
            }}>Delete reference…</Button>
            <span>Result: <strong data-testid="g-confirm-result">{confirmResult}</strong></span>
          </div>
        </Card>

        <Card title="Tabs" testid="g-tabs-card">
          <Tabs label="Config sections" value={tab} onChange={setTab} testid="g-tabs"
                tabs={[
                  { id: "overview", label: "Overview", testid: "g-tab-overview", content: <p>Package, KPI, weeks and the latest run for this config.</p> },
                  { id: "variables", label: "Variables", testid: "g-tab-variables", content: <p>Media, promo and control variables with their roles.</p> },
                  { id: "priors", label: "Priors", testid: "g-tab-priors", content: <p>ROI priors per channel, with the range each one allows.</p> },
                  { id: "stage0", label: "Stage-0", testid: "g-tab-stage0", content: <p>What the priors imply before any data is used.</p> },
                  { id: "runs", label: "Runs", testid: "g-tab-runs", content: <p>Every fit of this config, newest first.</p> },
                ]} />
        </Card>

        <Card title="Runs" flush testid="g-table-card" className="gallery-wide">
          <DataTable caption="Demo runs" captionHidden columns={columns} rows={RUNS} rowKey={(r) => r.id}
                     selectedKey="r11" testid="g-table" rowTestid={(r) => `g-row-${r.id}`} />
        </Card>

        <Card title="Form fields" testid="g-fields">
          <div className="ui-stack">
            <Field label="Config name" required hint="Shown in lists and run names.">
              {(p) => <input {...p} defaultValue="Demo brand, weekly" />}
            </Field>
            <Field label="Holdout weeks" hint="Between 4 and 26." >
              {(p) => <input {...p} type="number" min={4} max={26} defaultValue={13} />}
            </Field>
            <Field label="KPI" error="Revenue needs a price column in the package.">
              {(p) => <select {...p} defaultValue="revenue"><option value="units">Units</option><option value="revenue">Revenue</option></select>}
            </Field>
            <Fieldset legend="Include" hint="Variables the fit may use.">
              <label className="ui-check"><input type="checkbox" defaultChecked /> Paid media</label>
              <label className="ui-check"><input type="checkbox" defaultChecked /> Price and promotions</label>
              <label className="ui-check"><input type="checkbox" /> Organic media</label>
            </Fieldset>
          </div>
        </Card>

        <Card title="Steps" testid="g-steps">
          <Stepper steps={STEPS} current={step} label="Import progress" onSelect={setStep} />
          <div className="ui-row">
            <Button size="sm" onClick={() => setStep(STEPS[Math.max(0, STEPS.findIndex((s) => s.id === step) - 1)].id)}>Back</Button>
            <Button size="sm" variant="primary" onClick={() => setStep(STEPS[Math.min(STEPS.length - 1, STEPS.findIndex((s) => s.id === step) + 1)].id)}>Next</Button>
          </div>
        </Card>

        <Card title="Status and feedback" testid="g-feedback">
          <div className="ui-row">
            {["succeeded", "running", "queued", "review", "failed", "cancelled"].map((s) => <StatusBadge key={s} status={s} />)}
          </div>
          <div className="ui-row"><Spinner /> <span className="ui-muted">Computing curves…</span></div>
          <Skeleton lines={3} label="Loading demo rows" />
          <EmptyState title="No runs yet" action={<Button variant="primary" size="sm">Fit quick</Button>}>
            Fit a config to see its results here.
          </EmptyState>
          <div className="ui-stack">
            <Banner tone="info">The copilot is waiting for your approval in the chat.</Banner>
            <Banner tone="ok">Package approved. Configs can use it now.</Banner>
            <Banner tone="warn" actions={<Button size="sm">Review</Button>}>Two channels mostly echo their prior.</Banner>
            <Banner tone="bad">The fit diverged: R-hat is far above 1.1.</Banner>
          </div>
          <div className="ui-row">
            <Button size="sm" onClick={() => toast({ message: "Run 12 finished.", tone: "ok" })} data-testid="g-toast">Show a toast</Button>
            <Button size="sm" onClick={() => toast({ message: "Curves are ready.", tone: "info", timeout: 5000 })}>Timed toast</Button>
            <Button size="sm" variant="ghost" onClick={() => announce("Demo announcement for screen readers.")}>Announce only</Button>
          </div>
        </Card>

        <Card title="Charts" testid="g-charts" className="gallery-wide">
          <div className="gallery-charts">
            <figure>
              <figcaption>ROAS by channel (demo)</figcaption>
              <VegaChart spec={roasSpec} testid="g-chart-roas" />
            </figure>
            <figure>
              <figcaption>Where sales come from (demo)</figcaption>
              <VegaChart spec={shareSpec} testid="g-chart-share" />
            </figure>
          </div>
        </Card>
      </div>
    </div>
  );
}
