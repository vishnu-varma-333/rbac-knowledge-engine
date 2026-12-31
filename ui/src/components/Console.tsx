import { useCallback, useEffect, useRef, useState } from "react";
import {
  accessOverview,
  changeAcl,
  type AccessEntry,
  type AccessOverview,
  type AclOp,
  type AclRecord,
  type Identity,
  type Result,
} from "../api";
import { PERSONAS } from "../personas";

export function Console({ tenant, onChanged }: { tenant: string; onChanged: () => void }) {
  const admin = PERSONAS.find((p) => p.tenant === tenant && p.admin);
  return (
    <section className="rounded border border-slate-200 bg-white p-3">
      <h2 className="text-sm font-semibold">Revocation console: {tenant}</h2>
      {admin ? (
        <Entries admin={admin} onChanged={onChanged} />
      ) : (
        <p className="mt-2 text-sm">No tenant admin is seeded in {tenant}.</p>
      )}
    </section>
  );
}

/** A membership gives access by being there; an exclusion takes it away by being there. */
function action(entry: AccessEntry): { op: AclOp; label: string; hasAccess: boolean } {
  const hasAccess = entry.kind === "membership" ? entry.present : !entry.present;
  const op: AclOp = entry.present ? "REVOKE" : "GRANT";
  return { op, label: hasAccess ? "Revoke access" : "Restore access", hasAccess };
}

const short = (ref: string) => ref.replace(/^(\w+):[^/]+\//, "$1:");
/** Without type and tenant, where the column already says both. */
const bare = (ref: string) => ref.replace(/^\w+:[^/]+\//, "");

function lag(record: AclRecord): string {
  const ms = record.revocation_lag_ms;
  return ms === null ? "" : `, revocation_lag_ms ${ms.toFixed(1)}`;
}

function Entries({ admin, onChanged }: { admin: Identity; onChanged: () => void }) {
  const [overview, setOverview] = useState<Result<AccessOverview>>();
  const [notice, setNotice] = useState("");
  const [filter, setFilter] = useState("");
  const [busy, setBusy] = useState(false);
  const latest = useRef(0);

  const refresh = useCallback(async () => {
    const mine = ++latest.current;
    const result = await accessOverview(admin);
    if (mine === latest.current) setOverview(result);
  }, [admin]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function apply(entry: AccessEntry) {
    const { op } = action(entry);
    setBusy(true);
    const result = await changeAcl(admin, op, entry.tuple_key);
    setNotice(
      result.ok
        ? `${op} ${short(entry.tuple_key.user)} ${entry.tuple_key.relation} ` +
            `${short(entry.tuple_key.object)}: ${result.data.status}${lag(result.data)}`
        : `${result.status} ${result.code}. ${result.message}`,
    );
    // Also after a failure: a revocation may be queued.
    onChanged();
    await refresh();
    if (result.ok && result.data.status !== "SYNCED") await settle(result.data);
    setBusy(false);
  }

  /** A grant is applied by the worker after the response: watch the outbox for a few seconds. */
  async function settle(queued: AclRecord) {
    for (let attempt = 0; attempt < 10; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      const now = await accessOverview(admin);
      const synced =
        now.ok &&
        now.data.entries.some(
          (e) => e.last_change?.seq === queued.seq && e.last_change.status === "SYNCED",
        );
      if (!synced) continue;
      setOverview(now);
      setNotice((text) => text.replace(queued.status, "SYNCED"));
      // An answer fetched while it was pending is out of date.
      onChanged();
      return;
    }
  }

  const rows = (kind: AccessEntry["kind"]) =>
    overview?.ok
      ? overview.data.entries.filter(
          (e) =>
            e.kind === kind &&
            `${e.tuple_key.user} ${e.tuple_key.object}`.includes(filter.trim()),
        )
      : [];

  return (
    <>
      <p className="text-xs text-slate-500">
        Acting as {admin.user}. Changes go through POST /acl; no document is re-embedded.
      </p>
      <div className="mt-2 flex gap-2">
        <input
          aria-label="Filter entries"
          placeholder="Filter by user, team or document"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          className="grow rounded border border-slate-300 px-2 py-1 text-sm"
        />
        <button onClick={() => void refresh()} className="rounded border border-slate-300 px-2 text-sm">
          Refresh
        </button>
      </div>
      {notice && (
        <p role="status" className="mt-2 rounded bg-slate-100 p-2 font-mono text-xs">
          {notice}
        </p>
      )}
      {!overview && <p className="mt-2 text-sm">Loading</p>}
      {overview && !overview.ok && (
        <p className="mt-2 text-sm text-red-700">
          {overview.status} {overview.code}. {overview.message}
        </p>
      )}
      {overview?.ok && (
        <div className="max-h-[32rem] overflow-auto text-xs">
          {overview.data.truncated && (
            <p className="text-xs text-amber-700">The listing is incomplete.</p>
          )}
          {(["membership", "exclusion"] as const).map((kind) => (
            <table key={kind} className="mt-3 w-full text-left text-xs [&_td]:pr-2 [&_th]:pr-2">
              <caption className="text-left font-semibold">
                {kind === "membership" ? "Team memberships" : "restricted_exclude entries"}
              </caption>
              <thead>
                <tr className="text-slate-500">
                  <th>User</th>
                  <th>{kind === "membership" ? "Team" : "Document"}</th>
                  <th>Access</th>
                  <th>Outbox</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {rows(kind).map((entry) => {
                  const { label, hasAccess } = action(entry);
                  const { user, object } = entry.tuple_key;
                  const change = entry.last_change;
                  return (
                    <tr key={`${user} ${object}`} className="border-t border-slate-100">
                      <td className="font-mono">{user.startsWith("team:") ? short(user) : bare(user)}</td>
                      <td className="font-mono">{bare(object)}</td>
                      <td className={hasAccess ? "text-emerald-700" : "text-red-700"}>
                        {hasAccess ? "allowed" : "removed"}
                      </td>
                      <td>
                        {change
                          ? `${change.status}${
                              change.revocation_lag_ms === null
                                ? ""
                                : ` ${change.revocation_lag_ms.toFixed(1)} ms`
                            }`
                          : "seeded"}
                      </td>
                      <td className="text-right">
                        <button
                          disabled={busy}
                          onClick={() => void apply(entry)}
                          aria-label={`${label}: ${short(user)} ${short(object)}`}
                          className="my-0.5 whitespace-nowrap rounded border border-slate-300 px-2"
                        >
                          {label}
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ))}
        </div>
      )}
    </>
  );
}
