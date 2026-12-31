import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./index.css";

const root = document.getElementById("root");
if (root) {
  createRoot(root).render(
    <StrictMode>
      {import.meta.env.DEV ? (
        <App />
      ) : (
        <p className="p-6">
          This build has no sign-in. The persona switcher works only on the local dev server; see
          ui/DEMO.md.
        </p>
      )}
    </StrictMode>,
  );
}
