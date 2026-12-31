import type { Identity } from "./api";
import personas from "./personas.json";

/** Seeded users of packages/corpus_gen; apps/api/tests/test_admin.py checks they exist. */
export const PERSONAS: Identity[] = personas;
