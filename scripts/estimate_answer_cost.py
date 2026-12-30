"""What an answer evaluation would cost. Calls no model and needs no key.

    uv run python scripts/estimate_answer_cost.py [--limit N] [--offline]

With `make up` running it retrieves for every golden query and measures the real prompts.
The reranker is off by default (much faster, and the prompt size hardly depends on which
chunks win), so no query is stopped by the score floor: the number of calls is an upper bound.
With --offline, prompt size is approximated from chunk sizes instead.
"""

import argparse
import asyncio
import json
import statistics
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals"))

from answer_eval import environment
from rbac_authz import Principal
from rbac_corpus import build
from rbac_domain import Split
from rbac_grounding import DEFAULT_MODEL, Usage, build_prompt
from rbac_grounding.openai_model import MAX_OUTPUT_TOKENS, draft_schema
from rbac_grounding.pricing import CHECKED, PRICES, SOURCE
from rbac_parsing import chunk_document
from rbac_retrieval import RetrievalConfig

ASSUMED_OUTPUT_TOKENS = 500
"""A guess for a few short claims plus low-effort reasoning. Not measured."""
_BLOCK_OVERHEAD_CHARS = 200


try:
    import tiktoken  # type: ignore[import-not-found, unused-ignore]
except ImportError:
    tiktoken = None

COUNTING = "tiktoken o200k_base" if tiktoken else "characters / 4 (tiktoken is not installed)"


def tokens(text: str) -> int:
    if tiktoken:
        return len(tiktoken.get_encoding("o200k_base").encode(text))
    return (len(text) + 3) // 4


def report(name: str, inputs: list[int], model: str) -> None:
    price = PRICES[model]
    expected = sum(
        price.cost(Usage(input_tokens=n, output_tokens=ASSUMED_OUTPUT_TOKENS)) for n in inputs
    )
    worst = sum(price.ceiling(n, MAX_OUTPUT_TOKENS) for n in inputs)
    print(
        f"{name}: {len(inputs)} calls, mean input {statistics.mean(inputs):.0f} tokens, "
        f"max {max(inputs)}; expected ${expected:.4f} "
        f"({ASSUMED_OUTPUT_TOKENS} output tokens each, assumed), "
        f"at most ${worst:.4f} ({MAX_OUTPUT_TOKENS} each)"
    )


async def run(args: argparse.Namespace) -> None:
    schema = tokens(json.dumps(draft_schema()))
    top_k = RetrievalConfig().top_k
    print(f"model {args.model}; tokens counted as {COUNTING}; prices {CHECKED} from {SOURCE}")
    if args.offline:
        corpus = build()
        sizes = [len(c.text) for d in corpus.documents for c in chunk_document(d, 1600)]
        fixed = len(build_prompt("x" * 80, []).system)
        chars = fixed + top_k * (statistics.mean(sizes) + _BLOCK_OVERHEAD_CHARS)
        for split in Split:
            n = len([q for q in corpus.queries if q.split == split][: args.limit])
            report(f"{split.value} (offline)", [int(chars / 4) + schema] * n, args.model)
        return
    async with environment(args.embedder, "none") as env:
        for split in Split:
            inputs = []
            for query in [q for q in env.corpus.queries if q.split == split][: args.limit]:
                principal = Principal(tenant_id=query.tenant_id, user_id=query.user_id)
                found = await env.retriever.retrieve(
                    principal, query.text, RetrievalConfig(rerank=False)
                )
                if found.chunks:
                    prompt = build_prompt(query.text, found.chunks)
                    inputs.append(tokens(prompt.system) + tokens(prompt.user) + schema)
            report(split.value, inputs, args.model)


def main() -> None:
    parser = argparse.ArgumentParser(prog="estimate_answer_cost")
    parser.add_argument("--limit", type=int, help="first N queries of each split")
    parser.add_argument("--model", choices=sorted(PRICES), default=DEFAULT_MODEL)
    parser.add_argument("--embedder", choices=("fastembed", "fake"), default="fastembed")
    parser.add_argument("--offline", action="store_true")
    warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
