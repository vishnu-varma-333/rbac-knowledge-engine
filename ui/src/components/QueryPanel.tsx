import { useState } from "react";
import { query, type Citation, type Identity, type QueryResponse, type Result } from "../api";
import { Badge } from "./Badge";
import { SupersededNotes } from "./SupersededNotes";
import { DocumentViewer } from "./DocumentViewer";
import { TraceDrawer } from "./TraceDrawer";

const EXAMPLES = [
  "Explain the bluefin detector.",
  "What do the docs say about ERR_PG_POOL_EXHAUSTED?",
];

const EXPLAIN: Record<string, string> = {
  ABSTAINED_INSUFFICIENT_EVIDENCE: "Nothing you may read answers this.",
  ABSTAINED_CONFLICTING_SOURCES: "Sources you may read disagree.",
  CITATION_CHECK_FAILED: "The drafted answer failed citation checking and was withheld.",
};

interface Props {
  identity: Identity;
  question: string;
  onQuestion: (question: string) => void;
  permissionsChanged?: boolean;
}

export function QueryPanel({ identity, question, onQuestion, permissionsChanged }: Props) {
  const [asked, setAsked] = useState<{ id: number; question: string }>();
  const [result, setResult] = useState<Result<QueryResponse>>();
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<{ id: number; citation: Citation }>();

  async function run(text: string) {
    if (busy || !text.trim()) return;
    setBusy(true);
    setResult(undefined);
    setOpen(undefined);
    const id = (asked?.id ?? 0) + 1;
    setAsked({ id, question: text });
    setResult(await query(identity, text));
    setBusy(false);
  }

  return (
    <section className="rounded border border-slate-200 bg-white p-3">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void run(question);
        }}
      >
        <label htmlFor="question" className="text-sm font-semibold">
          Question
        </label>
        <textarea
          id="question"
          rows={2}
          maxLength={2000}
          value={question}
          onChange={(event) => onQuestion(event.target.value)}
          className="mt-1 w-full rounded border border-slate-300 p-2 text-sm"
        />
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="submit"
            disabled={busy || !question.trim()}
            className="rounded bg-slate-900 px-3 py-1 text-sm text-white"
          >
            {busy ? "Running" : "Run query"}
          </button>
          {EXAMPLES.map((example) => (
            <button
              key={example}
              type="button"
              onClick={() => onQuestion(example)}
              className="text-xs text-slate-500 underline"
            >
              {example}
            </button>
          ))}
        </div>
      </form>

      {!result && !busy && permissionsChanged && (
        <p className="mt-3 text-sm text-amber-700">Permissions changed. Run the query again.</p>
      )}

      {result && (
        <div className="mt-3" aria-live="polite">
          {result.ok ? (
            <>
              <Badge outcome={result.data.outcome} />
              {EXPLAIN[result.data.outcome] && (
                <p className="mt-2 text-sm">{EXPLAIN[result.data.outcome]}</p>
              )}
              {/* Model and document text are React text nodes: never HTML, Markdown or links. */}
              <ul className="mt-2 space-y-2">
                {result.data.claims.map((claim, i) => (
                  <li key={i} className="text-sm">
                    <span className="whitespace-pre-wrap break-words">{claim.text}</span>{" "}
                    {claim.citations.map((citation, j) => (
                      <button
                        key={j}
                        onClick={() => setOpen((o) => ({ id: (o?.id ?? 0) + 1, citation }))}
                        className="mr-1 rounded bg-sky-100 px-1 font-mono text-xs text-sky-900"
                      >
                        [{citation.doc_id}#{citation.section_anchor}]
                      </button>
                    ))}
                  </li>
                ))}
              </ul>
              <SupersededNotes notes={result.data.notes} />
            </>
          ) : (
            <>
              <Badge outcome={result.code} status={result.status} />
              <p className="mt-2 text-sm">{result.message}</p>
            </>
          )}
        </div>
      )}

      {open && <DocumentViewer key={`document-${open.id}`} identity={identity} citation={open.citation} />}
      {asked && result && (
        <TraceDrawer key={`trace-${asked.id}`} identity={identity} question={asked.question} />
      )}
    </section>
  );
}
