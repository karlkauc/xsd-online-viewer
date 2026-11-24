import React from "react";
import ReactDOM from "react-dom/client";
import "./index.css";
import "@xyflow/react/dist/style.css";
import App from "./App";
import { EmbedView } from "./components/EmbedView";
import { isEmbedRoute } from "./lib/modeRoute";
import { pingFeature } from "./api/client";

const rootElement = document.getElementById("root");
if (!rootElement) {
  throw new Error("root element missing");
}

const embed = isEmbedRoute();
// The SPA really started in a browser: the funnel's denominator. page_view counts the served
// shell, which link previews and crawlers fetch too (docs/USAGE_STATS.md).
if (!embed) pingFeature("app_open", { once: true });

ReactDOM.createRoot(rootElement).render(
  <React.StrictMode>
    {embed ? <EmbedView /> : <App />}
  </React.StrictMode>,
);
