"""python -m rbac_corpus --out DIR"""

import argparse
import json
from pathlib import Path

from rbac_corpus import build


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="rbac_corpus")
    parser.add_argument("--out", type=Path, required=True)
    out: Path = parser.parse_args(argv).out
    corpus = build()
    documents = []
    for doc in corpus.documents:
        path = Path(doc.tenant_id, *doc.folder_id.split("."), f"{doc.doc_id}.md")
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_text(doc.content, encoding="utf-8")
        documents.append(
            {
                **doc.model_dump(mode="json", exclude={"content"}),
                "path": path.as_posix(),
                "content_hash": doc.content_hash,
            }
        )
    manifest = {
        "documents": documents,
        **corpus.model_dump(mode="json", exclude={"documents"}),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(documents)} documents and manifest.json to {out}")


if __name__ == "__main__":
    main()
