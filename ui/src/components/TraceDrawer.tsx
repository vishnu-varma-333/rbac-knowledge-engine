import { useState } from "react";
import { trace, type Identity, type Result, type Trace } from "../api";
import { SupersededNotes } from "./SupersededNotes";

export function TraceDrawer({ identity, question }: { identity: Identity; question: string }) {
  const [result, setResult] = useState<Result<Trace>>();
  const [loading, setLoading] = useState(false);

  async function load() {
    if (loading || result) return;
    setLoading(true);
    setResult(await trace(identity, question));
    setLoading(false);
  }

  return (
    <details
      className="mt-3 rounded border border-slate-200 p-2 text-sm"
      onToggle={(event) => {
        if (event.currentTarget.open) void load();
      }}
    >
      <summary className="cursor-pointer font-semibold">Retrieval trace</summary>
      <p className="mt-1 text-xs text-slate-500">
        A separate retrieval run for this question, as you. It lists only chunks you may read;
        what was withheld is neither shown nor counted.
      </p>
      {loading && <p className="mt-1">Loading</p>}
      {result && !result.ok && (
        <p className="mt-1 text-red-700">
          {result.status === 404
            ? "Tracing is off (RBAC_DEV_TRACE)."
            : `${result.status} ${result.code}. ${result.message}`}
        </p>
      )}
      {result?.ok && (
        <>
          <table className="mt-2 w-full text-left text-xs">
            <thead>
              <tr>
                <th>#</th>
                <th>Section</th>
                <th>Reranker score</th>
              </tr>
            </thead>
            <tbody className="font-mono">
              {result.data.hits.map((hit) => (
                <tr key={hit.chunk_id}>
                  <td>{hit.rank}</td>
                  <td>
                    {hit.doc_id}#{hit.section_anchor}
                  </td>
                  <td>{hit.score === null ? "not shown" : hit.score.toFixed(2)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {result.data.hits.length === 0 && <p className="text-xs">No hits.</p>}
          <SupersededNotes notes={result.data.notes} />
          <dl className="mt-2 flex flex-wrap gap-x-3 font-mono text-xs">
            {Object.entries(result.data.timings_ms).map(([stage, ms]) => (
              <div key={stage} className="flex gap-1">
                <dt className="text-slate-500">{stage}</dt>
                <dd>{ms.toFixed(1)} ms</dd>
              </div>
            ))}
          </dl>
        </>
      )}
    </details>
  );
}
