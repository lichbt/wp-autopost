"""
BytePlus Ark chat-completions client — drop-in alternative writer for quality checks.

Mirrors claude_cli.claude_complete(prompt, system, model) so it can be
monkeypatched into content_generator for an apples-to-apples comparison:
same persona, template, site-context and truncation logic — only the model changes.

Creds are read from the process env, falling back to parsing ~/.zshrc
(BYTEPLUS_BASE_URL / BYTEPLUS_API_KEY / BYTEPLUS_MODEL).
"""
import os
import re
import requests
from pathlib import Path
from logger import logger


def _load_byteplus_env() -> dict:
    env = {}
    for k in ("BYTEPLUS_BASE_URL", "BYTEPLUS_API_KEY", "BYTEPLUS_MODEL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    zshrc = Path.home() / ".zshrc"
    if zshrc.exists():
        for line in zshrc.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r'\s*export\s+(BYTEPLUS_\w+)="?([^"\n]+)"?', line)
            if m:
                env.setdefault(m.group(1), m.group(2))
    return env


_ENV = _load_byteplus_env()
BYTEPLUS_BASE_URL = _ENV.get("BYTEPLUS_BASE_URL", "").rstrip("/")
BYTEPLUS_API_KEY = _ENV.get("BYTEPLUS_API_KEY", "")
# DeepSeek v4 Pro on BytePlus Ark (mirrors the flash date in ~/.zshrc).
DEFAULT_MODEL = os.environ.get("BYTEPLUS_TEXT_MODEL", "deepseek-v4-pro-260425")


class BytePlusError(RuntimeError):
    pass


def byteplus_complete(prompt: str, system: str = None, model: str = None,
                      timeout: int = 900, max_tokens: int = 8192,
                      temperature: float = 0.7) -> str:
    """Run one chat completion and return the assistant text (drop-in for claude_complete)."""
    if not BYTEPLUS_API_KEY or not BYTEPLUS_BASE_URL:
        raise BytePlusError("BYTEPLUS_API_KEY / BYTEPLUS_BASE_URL not set (checked env + ~/.zshrc)")
    mid = model or DEFAULT_MODEL
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    logger.info(f"[byteplus] chat completion model={mid}")
    resp = requests.post(
        f"{BYTEPLUS_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {BYTEPLUS_API_KEY}",
                 "Content-Type": "application/json"},
        json={"model": mid, "messages": messages,
              "max_tokens": max_tokens, "temperature": temperature},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise BytePlusError(f"BytePlus API {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    try:
        choice = data["choices"][0]
        content = (choice.get("message") or {}).get("content", "") or ""
    except (KeyError, IndexError) as e:
        raise BytePlusError(f"Unexpected BytePlus response shape: {e} :: {str(data)[:200]}")
    finish = data.get("choices", [{}])[0].get("finish_reason")
    usage = data.get("usage", {})
    logger.info(f"[byteplus] finish={finish} completion_tokens={usage.get('completion_tokens')}")
    if not content.strip():
        raise BytePlusError("BytePlus returned empty content")
    return content.strip()
