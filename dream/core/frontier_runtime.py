"""Cloud generation policy, separate from bounded connection/auth/tool work."""
from __future__ import annotations

import json

import anyio
import httpx

from ..environment import NumericEnvironmentError, read_numeric

ERROR_BODY_TIMEOUT_S = 15.0


def generation_timeout() -> httpx.Timeout:
    """No implicit generation cutoff; retain an explicit operator read limit.

    Read the central setting when constructing a client, so a prior local model's
    profile or a module-import snapshot cannot become a cloud generation limit.
    Authentication, discovery and tools use their own bounded clients.
    """
    read = read_numeric("DREAM_LLM_READ_TIMEOUT_S")
    if read is not None and read <= 0:
        raise NumericEnvironmentError("DREAM_LLM_READ_TIMEOUT_S")
    return httpx.Timeout(None, read=read, connect=15.0, pool=15.0)


async def read_error_body(response: httpx.Response) -> bytes:
    """A rejected request's body is diagnostics, not an unlimited generation."""
    try:
        with anyio.fail_after(ERROR_BODY_TIMEOUT_S):
            return await response.aread()
    except TimeoutError:
        return json.dumps({"error": {"code": "idle_timeout", "message":
            f"Provider answered HTTP {response.status_code} but its error body stalled."}}).encode()
