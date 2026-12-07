/** Project shell (UX slice U2): header with breadcrumbs, project switcher, Activity and the copilot
 *  toggle; grouped project navigation; the page in <main>; the copilot as a collapsible, resizable
 *  side panel that stays mounted (and listening) while collapsed. */
import { useCallback, useEffect, useState, type CSSProperties } from "react";
import { Banner, Button } from "../components";
import { ProjectEvents, useConnection, useProjectEvent } from "../events";
import { href, useDocumentTitle, useProjectState, type Route } from "../lib";
import { BriefView } from "./BriefView";
import { ChatDock, type ChatSummary } from "./ChatDock";
import { CurvesView } from "./CurvesView";
import { DataView } from "./DataView";
import { ExperimentsView } from "./ExperimentsView";
import { JobsView } from "./Jobs";
import { ModelView } from "./ModelView";
import { OptimizeView } from "./OptimizeView";
import { Overview } from "./Overview";
import { RunsView } from "./RunsView";
import { ActivityButton } from "./shell/ActivityButton";
import { AppHeader, MainRegion } from "./shell/AppHeader";
import { ChatSplitter, ChatToggle, useChatPanel } from "./shell/ChatPanel";
import { ProjectNav, SECTION_LABEL } from "./shell/ProjectNav";
import { ProjectSwitcher } from "./shell/ProjectSwitcher";

export function ProjectShell({ pid, route }: { pid: string; route: Route }) {
  return (
    <ProjectEvents pid={pid}>
      <Shell pid={pid} route={route} />
    </ProjectEvents>
  );
}

/** Sections whose pages render their own visible h1 (the rest get a hidden one from the shell). */
const OWN_HEADING = new Set(["overview", "runs", "model", "curves", "optimize", "experiments", "brief", "jobs"]);

function Shell({ pid, route }: { pid: string; route: Route }) {
  const state = useProjectState(pid);
  const p = state.data?.project;
  const tab = SECTION_LABEL[route.tab] ? route.tab : "overview";
  const section = SECTION_LABEL[tab];
  const item = itemTitle(route, state.data);
  useDocumentTitle(item, tab === "overview" ? undefined : section, p?.name ?? "Project");

  const chat = useChatPanel();
  const [chatStatus, setChatStatus] = useState<ChatSummary>({ busy: false, pending: 0 });
  const [unread, setUnread] = useState(false);
  useProjectEvent((e) => { if (!chat.open && e.type === "chat_turn_end") setUnread(true); });

  const openChat = useCallback(() => {
    chat.setOpen(true);
    setUnread(false);
    // the panel was display:none until this render: focus its input once it's shown
    requestAnimationFrame(() => document.querySelector<HTMLElement>("#copilot-panel [data-testid=chat-input]")?.focus());
  }, [chat]);
  const closeChat = useCallback(() => {
    chat.setOpen(false);
    document.querySelector<HTMLElement>("[data-testid=chat-toggle]")?.focus();
  }, [chat]);

  const crumbs = [
    { label: "Projects", href: "#/" },
    { label: p?.name ?? "Project", href: href({ pid, tab: "overview" }), current: tab === "overview",
      after: <ProjectSwitcher pid={pid} />, testid: "crumb-project" },
    ...(tab === "overview" ? [] : [{ label: section, href: href({ pid, tab }), current: !item }]),
    ...(item ? [{ label: item, href: href({ pid, tab, item: route.item }), current: true }] : []),
  ];

  return (
    <div className="app" data-chat={chat.open ? "open" : "closed"} style={{ "--chat-w": `${chat.width}px` } as CSSProperties}>
      <AppHeader crumbs={crumbs} actions={<>
        <ActivityButton pid={pid} state={state.data} chatPending={chatStatus.pending} onOpenChat={openChat} />
        <ChatToggle open={chat.open} onToggle={chat.open ? closeChat : openChat}
                    pending={chatStatus.pending} unread={unread} busy={chatStatus.busy} />
      </>} />
      <div className="app-body">
        <ProjectNav pid={pid} tab={tab} />
        <MainRegion className="app-main">
          <ConnectionBanner />
          {/* every page gets a level-1 heading; the Overview shows its own */}
          {!OWN_HEADING.has(tab) && <h1 className="ui-visually-hidden" id="page-title" tabIndex={-1}>{section}</h1>}
          {tab === "overview" && <Overview pid={pid} chatPending={chatStatus.pending} onOpenChat={openChat} />}
          {tab === "data" && <DataView pid={pid} item={route.item} q={route.q ?? {}} />}
          {tab === "brief" && <BriefView pid={pid} q={route.q} />}
          {tab === "model" && <ModelView pid={pid} item={route.item} q={route.q ?? {}} />}
          {tab === "runs" && <RunsView pid={pid} item={route.item} q={route.q ?? {}} />}
          {tab === "experiments" && <ExperimentsView pid={pid} item={route.item} />}
          {tab === "curves" && <CurvesView pid={pid} item={route.item} q={route.q ?? {}} />}
          {tab === "optimize" && <OptimizeView pid={pid} item={route.item} q={route.q ?? {}} />}
          {tab === "jobs" && <JobsView pid={pid} />}
        </MainRegion>
        {chat.open && <ChatSplitter width={chat.width} onWidth={chat.setWidth} onCollapse={closeChat} />}
        <ChatDock pid={pid} hidden={!chat.open} onStatus={setChatStatus} onClose={closeChat} />
      </div>
    </div>
  );
}

/** Shown when live updates have been down for a few seconds (brief blips stay silent). */
function ConnectionBanner() {
  const c = useConnection();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (c.connected) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [c.connected]);
  if (c.connected || c.downSince == null || now - c.downSince < 3000) return null;
  const secs = c.retryAt ? Math.max(0, Math.ceil((c.retryAt - now) / 1000)) : 0;
  return (
    <Banner tone="warn" testid="connection-banner"
            actions={<Button size="sm" onClick={c.retryNow} data-testid="connection-retry">Retry now</Button>}>
      Live updates paused: the app can't reach the server, so pages may show old numbers.{" "}
      {/* the countdown changes every second, so it stays out of the announced status */}
      <span aria-hidden="true" className="muted">{secs > 0 ? `Trying again in ${secs} s.` : "Reconnecting…"}</span>
    </Banner>
  );
}

/** The open item's name for the tab title ("Run 7 · Runs · Demo brand · Meridian"). Set here rather
 *  than in the page: a parent's effect runs after its children's and would overwrite theirs. */
function itemTitle(route: Route, st: ReturnType<typeof useProjectState>["data"]): string | undefined {
  const item = route.item;
  if (!item) return undefined;
  if (route.tab === "runs") return /^\d+$/.test(item) ? `Run ${item}` : undefined;
  if (route.tab === "model") return st?.configs.find((c) => c.id === item)?.name ?? item;
  if (route.tab === "data") return ["packages", "files", "import", "prep"].includes(item) ? undefined : st?.packages.find((x) => x.id === item)?.name ?? item;
  if (route.tab === "experiments") return st?.experiments.find((e) => String(e.id) === item)?.name;
  if (route.tab === "curves") return /^\d+$/.test(item) ? `Run ${item}` : undefined;
  if (route.tab === "optimize") return /^\d+$/.test(item) && route.q?.new !== "1" ? `Scenario ${item}` : undefined;
  return undefined;
}
