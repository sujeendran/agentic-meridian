/** Jump to another project from the breadcrumbs: a separate button next to the project crumb, so the
 *  crumb itself stays a plain link (per the "breadcrumbs" guide). */
import { useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import { Glyph, PopoverButton } from "../../components";
import { href } from "../../lib";

export function ProjectSwitcher({ pid }: { pid: string }) {
  return (
    <PopoverButton label={<Glyph name="chevron-down" />} title="Switch project" align="start" className="crumb-switch"
                   testid="project-switcher" panelTestid="project-switcher-panel" panelLabel="Projects">
      <ProjectLinks pid={pid} />
    </PopoverButton>
  );
}

function ProjectLinks({ pid }: { pid: string }) {
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api.listProjects() });
  const list = [...(projects.data ?? [])].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  return (
    <>
      <ul className="ui-popover-links">
        {list.map((p) => (
          <li key={p.id}>
            <a href={href({ pid: p.id, tab: "overview" })} aria-current={p.id === pid ? "true" : undefined}>
              <span>{p.name}</span>
              {(p.client || p.brand) && <span className="ui-muted">{[p.client, p.brand].filter(Boolean).join(" · ")}</span>}
            </a>
          </li>
        ))}
      </ul>
      <a className="ui-popover-foot" href="#/">All projects and new project</a>
    </>
  );
}
