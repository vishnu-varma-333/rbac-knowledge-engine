import { useState } from "react";
import { Console } from "./components/Console";
import { QueryPanel } from "./components/QueryPanel";
import { PERSONAS } from "./personas";

const TENANTS = [...new Set(PERSONAS.map((p) => p.tenant))];

export function App() {
  const [selected, setSelected] = useState(0);
  const [question, setQuestion] = useState("");
  const [permissions, setPermissions] = useState(0);
  const identity = PERSONAS[selected]!;

  return (
    <div className="mx-auto max-w-7xl p-4">
      <header className="mb-4">
        <h1 className="text-lg font-semibold">rbac-knowledge-engine</h1>
        <p className="text-sm text-slate-500">
          Local development identities. Every request below is made as the persona you pick.
        </p>
        <nav aria-label="Identity" className="mt-2 flex flex-wrap gap-4">
          {TENANTS.map((tenant) => (
            <div key={tenant} className="flex flex-wrap items-center gap-1">
              <span className="mr-1 text-xs font-semibold text-slate-500">{tenant}</span>
              {PERSONAS.map(
                (p, index) =>
                  p.tenant === tenant && (
                    <button
                      key={p.user}
                      aria-pressed={index === selected}
                      title={p.label}
                      onClick={() => setSelected(index)}
                      className={`rounded border px-2 py-1 text-sm ${
                        index === selected
                          ? "border-slate-900 bg-slate-900 text-white"
                          : "border-slate-300 bg-white"
                      }`}
                    >
                      {p.user}
                    </button>
                  ),
              )}
            </div>
          ))}
        </nav>
        <p className="mt-1 text-sm">
          Asking as <strong>{`${identity.tenant}/${identity.user}`}</strong>: {identity.label}
        </p>
      </header>
      <main className="grid gap-4 lg:grid-cols-2">
        {/* A new key drops everything fetched as another identity or under older permissions. */}
        <QueryPanel
          key={`${identity.tenant}/${identity.user}/${permissions}`}
          identity={identity}
          question={question}
          onQuestion={setQuestion}
          permissionsChanged={permissions > 0}
        />
        <Console
          key={identity.tenant}
          tenant={identity.tenant}
          onChanged={() => setPermissions((n) => n + 1)}
        />
      </main>
    </div>
  );
}
