import { Banner, Button, ConfirmProvider, NotifyProvider } from "./components";
import { useRoute } from "./lib";
import { useStale } from "./staleChunk";
import { Gallery } from "./views/Gallery";
import { ProjectList } from "./views/ProjectList";
import { ProjectShell } from "./views/ProjectShell";
import { SettingsView } from "./views/SettingsView";

export function App() {
  const route = useRoute();
  return (
    <NotifyProvider>
      <ConfirmProvider>
        {route.pid ? <ProjectShell key={route.pid} pid={route.pid} route={route} />
          : route.tab === "settings" ? <SettingsView />
          : route.tab === "gallery" ? <Gallery />
          : <ProjectList />}
        <StaleNotice />
      </ConfirmProvider>
    </NotifyProvider>
  );
}

/** After a rebuild the open tab can't load new chart code; offer a reload rather than forcing one. */
function StaleNotice() {
  const stale = useStale();
  if (!stale) return null;
  return (
    <Banner tone="info" floating testid="stale-notice"
            actions={<Button variant="primary" size="sm" onClick={() => window.location.reload()}>Reload</Button>}>
      A newer version of the app is on the server. Reload to finish loading this page.
    </Banner>
  );
}
