import { describe, expect, it, vi } from "vitest";
import { guard } from "../devGuard.ts";

const run = (url: string, headers: Record<string, string>, remoteAddress = "127.0.0.1") => {
  const next = vi.fn();
  const res = { statusCode: 200, end: vi.fn() };
  guard({ url, headers, socket: { remoteAddress } }, res, next);
  return { passed: next.mock.calls.length === 1, status: res.statusCode };
};

describe("dev proxy guard", () => {
  const local = { host: "127.0.0.1:5173" };
  const foreign = { host: "127.0.0.1:5173", origin: "http://evil.example" };

  it("lets this page through", () => {
    expect(run("/api/query", local).passed).toBe(true);
  });

  it.each(["/api/acl", "/apiacl", "/apiadmin/access", "/api?x=1"])(
    "refuses another origin on %s",
    (url) => {
      expect(run(url, foreign)).toEqual({ passed: false, status: 403 });
    },
  );

  it("refuses another machine", () => {
    expect(run("/api/query", local, "192.168.1.5").passed).toBe(false);
  });

  it("leaves the page itself alone", () => {
    expect(run("/index.html", foreign).passed).toBe(true);
  });
});
