import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { devGuard } from "./devGuard.ts";

export default defineConfig(({ command, isPreview, mode }) => {
  // Neither a build nor `vite preview` gets the proxy.
  const dev = command === "serve" && !isPreview && mode !== "test";
  const api = `http://127.0.0.1:${process.env.RBAC_PORT || "8000"}`;
  return {
    plugins: [react(), tailwindcss(), ...(dev ? [devGuard()] : [])],
    server: {
      host: "127.0.0.1",
      port: Number(process.env.UI_PORT || 5173),
      strictPort: true,
      cors: false,
      proxy: dev
        ? {
            "^/api/": {
              target: api,
              changeOrigin: true,
              rewrite: (path: string) => path.replace(/^\/api/, ""),
            },
          }
        : undefined,
    },
  };
});
