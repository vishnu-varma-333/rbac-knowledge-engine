/**
 * The dev server's /api proxy reaches the API from loopback, which is what the API's
 * X-Test-Principal flag requires. So the proxy must not do that for anyone else: only a page
 * this server served, on this machine, may use it. The API's own checks are unchanged.
 */
import type { IncomingMessage } from "node:http";
import type { Plugin } from "vite";

const LOOPBACK = new Set(["127.0.0.1", "::1", "localhost", "[::1]"]);
const PEERS = new Set(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);

export function allowed(req: Pick<IncomingMessage, "headers"> & { peer?: string }): boolean {
  const { host, origin } = req.headers;
  const site = req.headers["sec-fetch-site"];
  if (!req.peer || !PEERS.has(req.peer) || !host) return false;
  if (!LOOPBACK.has(host.replace(/:\d+$/, ""))) return false;
  // Another page, including one on another localhost port.
  if (origin !== undefined && origin !== `http://${host}`) return false;
  return site === undefined || site === "same-origin" || site === "none";
}

/** Every path the proxy could forward, and no narrower: "/apiacl" must not slip past. */
export function guard(
  req: Pick<IncomingMessage, "headers" | "url"> & { socket: { remoteAddress?: string } },
  res: { statusCode: number; end: () => void },
  next: () => void,
): void {
  const peer = req.socket.remoteAddress;
  if (!req.url?.startsWith("/api") || allowed({ headers: req.headers, peer })) return next();
  res.statusCode = 403;
  res.end();
}

export function devGuard(): Plugin {
  return {
    name: "rbac-dev-guard",
    configResolved(config) {
      const bound = config.server.host;
      if (typeof bound !== "string" || !LOOPBACK.has(bound)) {
        throw new Error("The dev server signs requests in as any persona: bind it to 127.0.0.1.");
      }
    },
    configureServer(server) {
      // Registered before the proxy.
      server.middlewares.use(guard);
    },
  };
}
