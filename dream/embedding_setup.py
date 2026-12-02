"""Provision pinned Gemma weights explicitly; ordinary retrieval stays offline."""
import argparse
import json

from . import config
from .memory.embeddings import Embedder, GEMMA_REVISIONS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--download', action='store_true', help='download the selected pinned public checkpoint')
    parser.add_argument('--probe', action='store_true', help='load on CPU and encode synthetic text')
    parser.add_argument('--install', action='store_true',
                        help='install the optional packages, download the checkpoint and check it (what the '
                             'Semantic search switch in Settings runs)')
    args = parser.parse_args(argv)
    if args.install:
        # DREAM-828: the whole setup in one step, its progress recorded for the Settings row.
        from .memory import semantic_setup
        return semantic_setup.run_install()
    if config.EMBED_MODEL not in GEMMA_REVISIONS:
        parser.error('select google/embeddinggemma-2 or google/embeddinggemma-300m with DREAM_EMBED_MODEL')
    model = Embedder(config.EMBED_MODEL, revision=config.EMBED_REVISION, cache_dir=config.EMBED_CACHE)
    if args.download:
        from huggingface_hub import snapshot_download
        snapshot_download(model.model_name, revision=model.revision, cache_dir=config.EMBED_CACHE,
                          allow_patterns=['*.json', '*.safetensors', '*.model', '*.jinja'], max_workers=2)
    success = not args.probe or model.embed_query('Find a saved document') is not None
    print(json.dumps(model.status(), indent=2))
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
