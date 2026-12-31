// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { allowed } from "../devGuard";
import { App } from "./App";

const QUOTE = "rotate the <b>key</b> at https://evil.test/now";

type Handler = (path: string, as: string, body: unknown) => [number, unknown];

function serve(handler: Handler) {
  const calls: { path: string; as: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const headers = init.headers as Record<string, string>;
    const body: unknown = init.body ? JSON.parse(init.body as string) : undefined;
    const call = { path: url.replace("/api", ""), as: headers["X-Test-Principal"]!, body };
    calls.push(call);
    const [status, data] = handler(call.path, call.as, body);
    return new Response(JSON.stringify(data), { status });
  });
  return calls;
}

const citation = {
  doc_id: "runbook-x",
  title: "Runbook",
  section_anchor: "fix",
  chunk_id: "c1",
  quote: QUOTE,
  start_line: 1,
  end_line: 1,
};

const answered = {
  request_id: "r",
  outcome: "ANSWERED",
  claims: [{ text: "<img src=x onerror=alert(1)> [click](https://evil.test)", citations: [citation] }],
};

const membership = {
  kind: "membership",
  tuple_key: {
    user: "user:meridian-eng/sec-lead",
    relation: "member",
    object: "team:meridian-eng/security-eng",
  },
  present: true,
  last_change: null,
};

function ask(text = "a question") {
  fireEvent.change(screen.getByLabelText("Question"), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: "Run query" }));
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("query panel", () => {
  it("renders model and document text as text and highlights the quote", async () => {
    serve((path) => {
      if (path === "/query") return [200, answered];
      if (path === "/documents/runbook-x") {
        const section = { ...citation, heading_path: ["Fix"], text: `## Fix\n${QUOTE}\n` };
        return [200, { doc_id: "runbook-x", title: "Runbook", sections: [section] }];
      }
      return [200, { entries: [], truncated: false }];
    });
    const { container } = render(<App />);
    ask();
    fireEvent.click(await screen.findByRole("button", { name: "[runbook-x#fix]" }));
    await waitFor(() => expect(container.querySelector("mark")?.textContent).toBe(QUOTE));
    expect(container.querySelectorAll("img, a, b")).toHaveLength(0);
    expect(container.textContent).toContain("[click](https://evil.test)");
  });

  it("shows the superseded note on the answer and on the replaced document", async () => {
    const note = {
      doc_id: "runbook-old",
      title: "<b>Old runbook</b>",
      status: "SUPERSEDED",
      replaced_by: "runbook-x",
    };
    serve((path) => {
      if (path === "/query") return [200, { ...answered, notes: [note] }];
      if (path === "/documents/runbook-x") {
        const section = { ...citation, heading_path: ["Fix"], text: QUOTE };
        const view = { doc_id: "runbook-x", title: "Runbook", sections: [section] };
        return [200, { ...view, superseded_by: "runbook-newer" }];
      }
      return [200, { entries: [], truncated: false }];
    });
    const { container } = render(<App />);
    ask();
    const shown = await screen.findByRole("list", { name: "Superseded documents" });
    expect(shown.textContent).toBe(
      "SUPERSEDED: runbook-old (<b>Old runbook</b>) was replaced by runbook-x.",
    );
    fireEvent.click(screen.getByRole("button", { name: "[runbook-x#fix]" }));
    await waitFor(() => expect(container.textContent).toContain("replaced by runbook-newer."));
    expect(container.querySelectorAll("b")).toHaveLength(0);
  });

  it("shows 503 AUTHZ_UNAVAILABLE", async () => {
    serve(() => [503, { error: { code: "AUTHZ_UNAVAILABLE", message: "Nothing is returned." } }]);
    render(<App />);
    ask();
    await waitFor(() =>
      expect(screen.getByTestId("outcome").textContent).toBe("503 AUTHZ_UNAVAILABLE"),
    );
  });

  it("drops the previous identity's answer on switching and asks as the new one", async () => {
    const calls = serve((path) =>
      path === "/query" ? [200, answered] : [200, { entries: [], truncated: false }],
    );
    render(<App />);
    ask();
    await screen.findByRole("button", { name: "[runbook-x#fix]" });
    fireEvent.click(screen.getByRole("button", { name: "orbit-eng" }));
    expect(screen.queryByRole("button", { name: "[runbook-x#fix]" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Run query" }));
    await screen.findByRole("button", { name: "[runbook-x#fix]" });
    expect(calls.filter((c) => c.path === "/query").map((c) => c.as)).toEqual([
      "meridian-eng/dev-maya",
      "orbit-labs/orbit-eng",
    ]);
  });
});

describe("revocation console", () => {
  it("revokes as the admin, shows the lag and clears the old answer", async () => {
    const record = { seq: 1, op: "REVOKE", status: "SYNCED", revocation_lag_ms: 12.34 };
    let present = true;
    const calls = serve((path) => {
      if (path === "/query") return [200, answered];
      if (path === "/acl") {
        present = false;
        return [200, { ...record, tuple_key: membership.tuple_key }];
      }
      const last_change = present ? null : record;
      return [200, { entries: [{ ...membership, present, last_change }], truncated: false }];
    });
    render(<App />);
    ask();
    await screen.findByRole("button", { name: "[runbook-x#fix]" });
    fireEvent.click(await screen.findByRole("button", { name: /^Revoke access: user:sec-lead/ }));
    await screen.findByRole("button", { name: /^Restore access: user:sec-lead/ });
    expect(screen.getByRole("status").textContent).toContain("revocation_lag_ms 12.3");
    expect(screen.queryByRole("button", { name: "[runbook-x#fix]" })).toBeNull();
    const change = calls.find((c) => c.path === "/acl")!;
    expect(change.as).toBe("meridian-eng/admin-ada");
    expect(change.body).toEqual({ op: "REVOKE", tuple_key: membership.tuple_key });
  });
});

describe("dev proxy guard", () => {
  const own = { host: "127.0.0.1:5173", "sec-fetch-site": "same-origin" };
  it("lets only this server's own page through", () => {
    expect(allowed({ peer: "127.0.0.1", headers: own })).toBe(true);
    for (const headers of [
      { ...own, origin: "http://127.0.0.1:3000" },
      { ...own, "sec-fetch-site": "cross-site" },
      { ...own, "sec-fetch-site": "same-site" },
      { host: "evil.example:5173" },
    ]) {
      expect(allowed({ peer: "127.0.0.1", headers })).toBe(false);
    }
    expect(allowed({ peer: "10.0.0.5", headers: own })).toBe(false);
  });
});
