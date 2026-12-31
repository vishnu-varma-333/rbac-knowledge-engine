import type { SupersededNote } from "../api";

export function SupersededNotes({ notes }: { notes?: SupersededNote[] }) {
  if (!notes?.length) return null;
  return (
    <ul aria-label="Superseded documents" className="mt-2 rounded bg-amber-50 p-2 text-xs">
      {notes.map((note) => (
        <li key={note.doc_id} className="text-amber-800">
          {note.status}: {note.doc_id} ({note.title}) was replaced by {note.replaced_by}.
        </li>
      ))}
    </ul>
  );
}
