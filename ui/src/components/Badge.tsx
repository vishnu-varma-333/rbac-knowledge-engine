const TONES: Record<string, string> = {
  ANSWERED: "bg-emerald-100 text-emerald-900",
  ABSTAINED_INSUFFICIENT_EVIDENCE: "bg-slate-200 text-slate-800",
  ABSTAINED_CONFLICTING_SOURCES: "bg-amber-100 text-amber-900",
  CITATION_CHECK_FAILED: "bg-red-100 text-red-900",
  AUTHZ_UNAVAILABLE: "bg-red-600 text-white",
};

export function Badge({ outcome, status }: { outcome: string; status?: number }) {
  return (
    <span
      data-testid="outcome"
      className={`inline-block rounded px-2 py-1 font-mono text-xs font-semibold ${
        TONES[outcome] ?? "bg-red-100 text-red-900"
      }`}
    >
      {status ? `${status} ` : ""}
      {outcome}
    </span>
  );
}
