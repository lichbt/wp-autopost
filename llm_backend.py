"""
Writer-backend dispatcher.

`writer_complete()` is the single entry point content generation uses to produce
text. It routes to either the local `claude` CLI (default) or DeepSeek v4 Pro on
BytePlus Ark, chosen per-call via `backend` (falling back to the CONTENT_BACKEND
config). This keeps content_generator backend-agnostic — the persona, template,
site-context, and truncation logic are identical regardless of which model writes.
"""
from typing import Optional

from config import CONTENT_BACKEND, CLAUDE_CONTENT_MODEL, BYTEPLUS_TEXT_MODEL
from claude_cli import claude_complete
from logger import logger


def resolve_model(backend: str, model: Optional[str] = None) -> str:
    """Pick the concrete model id for a backend, honouring an explicit override."""
    if model:
        return model
    return BYTEPLUS_TEXT_MODEL if backend == "byteplus" else CLAUDE_CONTENT_MODEL


def writer_complete(prompt: str, system: Optional[str] = None,
                    model: Optional[str] = None, timeout: int = 900,
                    backend: Optional[str] = None) -> str:
    """Generate a completion via the selected backend. Returns the assistant text."""
    backend = (backend or CONTENT_BACKEND or "claude").lower()
    mid = resolve_model(backend, model)

    if backend == "byteplus":
        from byteplus_client import byteplus_complete
        logger.info(f"[writer] backend=byteplus model={mid}")
        return byteplus_complete(prompt, system=system, model=mid, timeout=timeout)

    # Default: local claude CLI (logged-in session).
    logger.info(f"[writer] backend=claude model={mid}")
    return claude_complete(prompt, system=system, model=mid, timeout=timeout)
