/** The API, reached through the dev server's proxy. Types mirror the Pydantic models. */

export interface Identity {
  tenant: string;
  user: string;
  label: string;
  admin?: boolean;
}

export interface Citation {
  doc_id: string;
  title: string;
  section_anchor: string;
  chunk_id: string;
  quote: string;
  start_line: number;
  end_line: number;
  start_byte?: number | null;
  end_byte?: number | null;
}

/** An older document that a newer one replaced. Sent only if the caller may read both. */
export interface SupersededNote {
  doc_id: string;
  title: string;
  status: "SUPERSEDED";
  replaced_by: string;
}

export interface QueryResponse {
  request_id: string;
  outcome: string;
  claims: { text: string; citations: Citation[] }[];
  notes?: SupersededNote[];
}

export interface DocumentView {
  doc_id: string;
  superseded_by?: string | null;
  title: string;
  sections: {
    section_anchor: string;
    chunk_id: string;
    heading_path: string[];
    text: string;
    start_line: number;
    end_line: number;
    start_byte?: number | null;
    end_byte?: number | null;
  }[];
}

export interface Trace {
  reranked: boolean;
  hits: {
    rank: number;
    doc_id: string;
    section_anchor: string;
    chunk_id: string;
    score: number | null;
  }[];
  timings_ms: Record<string, number>;
  notes?: SupersededNote[];
}

export type AclOp = "GRANT" | "REVOKE";

export interface TupleKey {
  user: string;
  relation: string;
  object: string;
}

export interface AclRecord {
  seq: number;
  op: AclOp;
  tuple_key: TupleKey;
  status: "PENDING_SYNC" | "SYNCED" | "SYNC_FAILED";
  revocation_lag_ms: number | null;
}

export interface AccessEntry {
  kind: "membership" | "exclusion";
  tuple_key: TupleKey;
  present: boolean;
  last_change: AclRecord | null;
}

export interface AccessOverview {
  entries: AccessEntry[];
  truncated: boolean;
}

export type Result<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; code: string; message: string };

async function call<T>(as: Identity, path: string, body?: unknown): Promise<Result<T>> {
  const headers: Record<string, string> = {};
  // Accepted by a loopback API with RBAC_DEV_TEST_PRINCIPAL only.
  if (import.meta.env.DEV) headers["X-Test-Principal"] = `${as.tenant}/${as.user}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  try {
    const response = await fetch(`/api${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
    const data: unknown = await response.json().catch(() => null);
    if (response.ok && data !== null) return { ok: true, data: data as T };
    const error = (data as { error?: { code?: string; message?: string } } | null)?.error;
    return {
      ok: false,
      status: response.status,
      code: error?.code ?? "UNREACHABLE",
      message: error?.message ?? "The API did not answer.",
    };
  } catch {
    return { ok: false, status: 0, code: "UNREACHABLE", message: "The API did not answer." };
  }
}

export const query = (as: Identity, question: string) =>
  call<QueryResponse>(as, "/query", { question });
export const trace = (as: Identity, question: string) => call<Trace>(as, "/trace", { question });
export const readDocument = (as: Identity, docId: string) =>
  call<DocumentView>(as, `/documents/${encodeURIComponent(docId)}`);
export const accessOverview = (as: Identity) => call<AccessOverview>(as, "/admin/access");
export const changeAcl = (as: Identity, op: AclOp, tuple_key: TupleKey) =>
  call<AclRecord>(as, "/acl", { op, tuple_key });
