import { useEffect, useRef, useState } from "react";
import { readDocument, type Citation, type DocumentView, type Identity, type Result } from "../api";

/** The cited document as the caller may read it now, as plain text, with the quote marked. */
export function DocumentViewer({ identity, citation }: { identity: Identity; citation: Citation }) {
  const [result, setResult] = useState<Result<DocumentView>>();
  const target = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let current = true;
    void readDocument(identity, citation.doc_id).then((r) => {
      if (current) setResult(r);
    });
    return () => {
      current = false;
    };
  }, [identity, citation]);

  useEffect(() => {
    target.current?.scrollIntoView?.({ block: "nearest" });
  }, [result]);

  if (!result) return <p className="mt-3 text-sm text-slate-500">Loading document</p>;
  if (!result.ok) {
    return (
      <p className="mt-3 text-sm text-red-700">
        {citation.doc_id}: {result.status} {result.code}. {result.message}
      </p>
    );
  }
  const { sections, title, doc_id, superseded_by } = result.data;
  // The cited chunk; after a re-index its id may be gone, so then the anchor.
  const cited =
    sections.find((s) => s.chunk_id === citation.chunk_id) ??
    sections.find((s) => s.section_anchor === citation.section_anchor);

  return (
    <article aria-label="Cited document" className="mt-3 rounded border border-slate-300">
      <h2 className="border-b border-slate-200 p-2 text-sm font-semibold">
        {title} <span className="font-mono text-xs text-slate-500">{doc_id}</span>
      </h2>
      {superseded_by && (
        <p className="border-b border-slate-200 bg-amber-50 p-2 text-xs text-amber-800">
          SUPERSEDED: replaced by <span className="font-mono">{superseded_by}</span>.
        </p>
      )}
      <div className="max-h-96 overflow-auto">
        {sections.map((section) => (
          <div
            key={section.chunk_id}
            ref={section === cited ? target : undefined}
            className={`p-2 ${section === cited ? "bg-sky-50" : ""}`}
          >
            <div className="font-mono text-xs text-slate-500">#{section.section_anchor}</div>
            <pre className="whitespace-pre-wrap break-words font-mono text-xs">
              {section === cited ? <Highlighted text={section.text} quote={citation.quote} /> : section.text}
            </pre>
          </div>
        ))}
      </div>
    </article>
  );
}

function Highlighted({ text, quote }: { text: string; quote: string }) {
  const at = text.indexOf(quote);
  if (at < 0 || !quote) return <>{text}</>;
  return (
    <>
      {text.slice(0, at)}
      <mark className="bg-yellow-200">{quote}</mark>
      {text.slice(at + quote.length)}
    </>
  );
}
