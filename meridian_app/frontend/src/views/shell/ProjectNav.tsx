/** Project navigation grouped by workflow (Prepare, Model, Results). Links in the Tab order, the current
 *  page marked with aria-current and a bar (never colour alone), per the "navbar" guide. */
import { useId } from "react";
import { href } from "../../lib";

export const SECTION_LABEL: Record<string, string> = {
  overview: "Overview", data: "Data", brief: "Brief", model: "Configs", experiments: "Experiments",
  runs: "Runs", curves: "Curves", optimize: "Optimize", jobs: "Jobs",
};

const GROUPS: { label: string; tabs: string[] }[] = [
  { label: "Prepare", tabs: ["data", "brief"] },
  { label: "Model", tabs: ["model", "experiments"] },
  { label: "Results", tabs: ["runs", "curves", "optimize"] },
];

export function ProjectNav({ pid, tab }: { pid: string; tab: string }) {
  const base = useId();
  const link = (t: string) => (
    <a href={href({ pid, tab: t })} aria-current={tab === t ? "page" : undefined} data-testid={`nav-${t}`}>{SECTION_LABEL[t]}</a>
  );
  return (
    <nav className="app-nav" aria-label="Project">
      <ul className="app-nav-list"><li>{link("overview")}</li></ul>
      {GROUPS.map((g) => (
        <div key={g.label} className="app-nav-group">
          <span className="app-nav-heading" id={`${base}${g.label}`}>{g.label}</span>
          <ul className="app-nav-list" aria-labelledby={`${base}${g.label}`}>
            {g.tabs.map((t) => <li key={t}>{link(t)}</li>)}
          </ul>
        </div>
      ))}
      <ul className="app-nav-list app-nav-foot"><li>{link("jobs")}</li></ul>
    </nav>
  );
}
