"""Local CPU embeddings, with explicit retrieval roles and model identity.

Gemma loads pinned, already provisioned weights only. Missing weights/runtime or
invalid vectors leave keyword retrieval available and expose a diagnostic.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from functools import lru_cache

DEFAULT_MODEL = "google/embeddinggemma-2"
GEMMA_REVISIONS = {
    "google/embeddinggemma-2": "914f7f89142e33e77833254d9c9b90c3cef7303b",
    "google/embeddinggemma-300m": "57c266a740f537b4dc058e1b0cda161fd15afa75",
}
QUERY_PREFIX = "task: search result | query: "


def embed_thread_count(ceiling: int, load: float | None = None, cpus: int | None = None) -> int:
    """DREAM-669: threads for the next encode. `ceiling` on a quiet machine, fewer as other work takes the
    processors, one when they are all taken. Measured with the machine saturated (load about 30 of 20): 4 and 8
    threads stalled outright, 1 and 2 finished 203 one-liners steadily in under 30 s; on a quieter machine 8 took
    about 3 s. A parallel step waits for every one of its threads to get a processor, so a count that suits a quiet
    machine stalls a busy one."""
    ceiling = max(1, ceiling)
    try:
        cpus = _usable_cpus() if cpus is None else cpus
    except Exception:
        return ceiling
    try:
        load = os.getloadavg()[0] if load is None else load
        return max(1, min(ceiling, int(cpus - load)))       # processors nothing else is asking for
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return max(1, min(ceiling, cpus)) if type(cpus) is int else ceiling    # no load average on this system


def _usable_cpus(quota_file: str = '/sys/fs/cgroup/cpu.max') -> int:
    """DREAM-676: processors this process may really use: its affinity (not every processor of the machine), and
    its container's quota where one is set."""
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    try:
        with open(quota_file, encoding='ascii') as handle:
            quota, period = handle.read().split()[:2]
        if quota != 'max' and int(period) > 0 and int(quota) > 0:
            count = min(count, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return max(1, count)
_LOG = logging.getLogger(__name__)


class Embedder:
    def __init__(self, model_name: str = DEFAULT_MODEL, *, revision: str | None = None,
                 cache_dir: str | None = None):
        self.model_name = model_name
        self.revision = revision or GEMMA_REVISIONS.get(model_name)
        self.cache_dir = cache_dir
        self._gemma = model_name in GEMMA_REVISIONS
        # DREAM-654: its vectors may be kept on disk only when the weights cannot change under the same name
        # (the revision is a full commit id, part of the fingerprint below) and the width is known in advance.
        # A local folder of the same name would be loaded instead of the pinned snapshot: nothing is kept then.
        self.persistent_index = bool(self._gemma and re.fullmatch(r'[0-9a-f]{40}', self.revision or '')
                                     and not os.path.isdir(model_name))
        self.index_width = 768 if self._gemma else None
        self._model = None
        self._failed = False
        self._error = None
        self.dim: int | None = None
        self._lock = threading.RLock()
        identity = {"model": model_name, "revision": self.revision,
                    "runtime": "sentence-transformers" if self._gemma else "fastembed",
                    "query": QUERY_PREFIX if self._gemma else "legacy-unprefixed",
                    "document": "title: {title or none} | text: {text}" if self._gemma else "legacy-unprefixed",
                    "dimension": 768 if self._gemma else "model-default",
                    "dtype": "float32", "normalization": "l2", "protocol": 1}
        self.fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    def _failure(self, reason: str) -> None:
        if self._error != reason:
            _LOG.warning("Embedding retrieval unavailable: %s", reason)
        self._error = reason

    def _ensure(self) -> None:
        if self._model is not None or self._failed:
            return
        with self._lock:
            if self._model is not None or self._failed:
                return
            try:
                if self._gemma:
                    from sentence_transformers import SentenceTransformer
                    options = dict(device="cpu", revision=self.revision, local_files_only=True,
                                   trust_remote_code=False, model_kwargs={"torch_dtype": "float32"})
                    if self.cache_dir:
                        options["cache_folder"] = self.cache_dir
                    if self.model_name == "google/embeddinggemma-2":
                        options["config_kwargs"] = {"vision_config": None, "audio_config": None}
                    self._bound_threads()            # before the model is built (DREAM-668)
                    self._model = SentenceTransformer(self.model_name, **options)
                else:
                    from fastembed import TextEmbedding
                    self._model = TextEmbedding(model_name=self.model_name, providers=["CPUExecutionProvider"])
                probe = self.embed_document("probe")
                if probe is None:
                    raise ValueError("invalid probe vector")
                self.dim = len(probe)
            except Exception as error:
                self._failed = True
                self._model = None
                self._failure(f"{self.model_name}: {type(error).__name__}; check installed runtime and local checkpoint")

    _torch_default = None        # PyTorch's own thread count, as it was before Dream first changed it

    @classmethod
    def _bound_threads(cls) -> None:
        """DREAM-665, DREAM-669: compute on as many threads as the machine can give right now, up to
        config.EMBED_THREADS (see embed_thread_count). Never above PyTorch's own default; never fails a load or an
        encode; 0 leaves PyTorch alone."""
        try:
            import torch
            from .. import config
            ceiling = getattr(config, 'EMBED_THREADS', 8)
            if type(ceiling) is not int or ceiling <= 0:
                return
            if cls._torch_default is None:
                cls._torch_default = torch.get_num_threads()
            wanted = embed_thread_count(min(ceiling, cls._torch_default))
            if wanted != torch.get_num_threads():
                torch.set_num_threads(wanted)
        except Exception:
            pass

    def available(self) -> bool:
        self._ensure()
        return self._model is not None

    def status(self) -> dict:
        """No loading or inference during status inspection."""
        return {"model": self.model_name, "revision": self.revision, "device": "cpu",
                "available": self._model is not None and not self._failed,
                "loaded": self._model is not None, "dimension": self.dim,
                "fingerprint": self.fingerprint, "error": self._error}

    def _encode(self, texts: list[str]):
        self._ensure()
        if self._model is None:
            return None
        try:
            import numpy as np
            with self._lock:
                if self._gemma:
                    self._bound_threads()            # for the machine as it is now (DREAM-669)
                    raw = self._model.encode(texts, prompt="", convert_to_numpy=True,
                                             normalize_embeddings=False, show_progress_bar=False,
                                             batch_size=8)
                else:
                    raw = list(self._model.embed(texts))
            vectors = np.asarray(raw, dtype="float32")
            if vectors.ndim != 2 or vectors.shape[0] != len(texts):
                raise ValueError("invalid vector batch")
            expected = 768 if self._gemma else self.dim
            if expected is not None and vectors.shape[1] != expected:
                raise ValueError("invalid vector dimension")
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.isfinite(vectors).all() or not np.isfinite(norms).all() or (norms <= 0).any():
                raise ValueError("nonfinite or zero embedding")
            self._error = None
            return vectors / norms
        except Exception as error:
            self._failure(f"{self.model_name}: {type(error).__name__} during encoding")
            return None

    def embed_query(self, text: str):
        vectors = self._encode([QUERY_PREFIX + text if self._gemma else text])
        return vectors[0] if vectors is not None else None

    def embed_document(self, text: str, title: str | None = None):
        vectors = self.embed_documents([text], titles=[title])
        return vectors[0] if vectors is not None else None

    def embed_documents(self, texts: list[str], *, titles: list[str | None] | None = None):
        if not texts:
            return []
        titles = titles if titles is not None else [None] * len(texts)
        if len(titles) != len(texts):
            raise ValueError("one title per document is required")
        inputs = [f"title: {title or 'none'} | text: {text}" if self._gemma else
                  (f"{title}\n{text}" if title else text) for text, title in zip(texts, titles)]
        return self._encode(inputs)

    def embed(self, text: str):
        """Compatibility API: un-titled document, never a retrieval query."""
        return self.embed_document(text)


@lru_cache(maxsize=4)
def shared_embedder(model_name: str = DEFAULT_MODEL, *, revision: str | None = None,
                    cache_dir: str | None = None) -> Embedder:
    """Share lazy CPU model weights between sessions; histories/indexes stay separate."""
    return Embedder(model_name, revision=revision, cache_dir=cache_dir)


class Reranker:
    """Cross-encoder reranker: re-scores (query, document) pairs for precision. Used to
    re-order the top hybrid candidates before returning them. Graceful: returns None
    when unavailable, and callers keep the pre-rerank order."""

    def __init__(self, model_name: str = "Xenova/ms-marco-MiniLM-L-6-v2"):
        self.model_name = model_name
        self._model = None
        self._failed = False

    def _ensure(self) -> None:
        if self._model is not None or self._failed:
            return
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._model = TextCrossEncoder(model_name=self.model_name)
        except Exception:
            self._failed = True
            self._model = None

    def available(self) -> bool:
        self._ensure()
        return self._model is not None

    def rerank(self, query: str, documents: list[str]) -> list[float] | None:
        """Return a relevance score per document (aligned), or None if unavailable."""
        self._ensure()
        if self._model is None or not documents:
            return None
        try:
            return list(self._model.rerank(query, documents))
        except Exception:
            return None
