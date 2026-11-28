"""Fresh tool-retrieval comparison. Synthetic queries, no tool execution."""
import argparse
import json
import time
from pathlib import Path

from . import config
from .core import discovery
from .core.backends.openai_compat import _tool_schema
from .core.tool_retrieval import ToolRetriever, fuse_ranks
from .memory.embeddings import Embedder
from .tools.native import NATIVE_TOOLS
from .tools.registry import _BASE_TOOLS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queries', type=Path, default=config.ROOT / 'eval/tool_retrieval.jsonl')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    catalog = [_tool_schema(t) for t in {t.name: t for t in [*NATIVE_TOOLS, *_BASE_TOOLS]}.values()]
    examples = [json.loads(line) for line in args.queries.read_text().splitlines() if line.strip()]
    names = {s['function']['name'] for s in catalog}
    if any(not set(row['expect']) <= names for row in examples):
        parser.error('an expected tool is absent from the shipped built-in catalog')
    embedder = Embedder(config.EMBED_MODEL, revision=config.EMBED_REVISION, cache_dir=config.EMBED_CACHE)
    search = ToolRetriever()
    rows = []
    for example in examples:
        keyword, _ = discovery.search(catalog, example['query'], limit=len(catalog))
        started = time.perf_counter()
        ranked = search.rank(catalog, example['query'], embedder)
        if ranked is None:
            print(json.dumps({'error': 'Gemma retrieval unavailable', 'embedding': embedder.status()}))
            return 1
        hybrid = fuse_ranks(keyword, [discovery.catalog_line(s) for s in ranked])
        row = dict(example, latency_ms=round((time.perf_counter() - started) * 1000, 3))
        for key, lines in [('keyword', keyword[:8]), ('gemma_hybrid', hybrid)]:
            result = [discovery.line_name(line) for line in lines]
            row[key] = result
            row[key + '_rank'] = next((i for i, name in enumerate(result, 1) if name in example['expect']), None)
        rows.append(row)
    report = {'evidence': 'synthetic tool discovery only; no model-generated tool calls or task-completion measurement',
              'catalog_size': len(catalog), 'embedding': embedder.status(), 'queries': rows, 'summary': {}}
    for key in ('keyword', 'gemma_hybrid'):
        ranks = [r[key + '_rank'] for r in rows]
        report['summary'][key] = {'recall_at_1': sum(r == 1 for r in ranks) / len(ranks),
                                  'recall_at_8': sum(r is not None for r in ranks) / len(ranks),
                                  'mrr': sum(1 / r for r in ranks if r) / len(ranks)}
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text + '\n')
    print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
