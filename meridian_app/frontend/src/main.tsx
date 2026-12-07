import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./styles/tokens.css";
import "./styles/legacy.css";
import "./styles/components.css";
import "./styles/shell.css";
import "./styles/pages.css";
import "./staleChunk";
import { App } from "./App";
import { applyDensity, applyTheme, loadPolyfills, readDensity, readTheme, watchTheme } from "./components";

applyDensity(readDensity());
applyTheme(readTheme()); // index.html already did this before paint; repeated in case that script was skipped
watchTheme();
loadPolyfills();

const queryClient = new QueryClient({
  // SSE events drive freshness; no focus refetch storms.
  defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: 1 } },
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
);
