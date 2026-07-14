"""
md_sync.py — Markdown content repo ↔ Database Sync
===================================================
The markdown_export analog of wp_sync.py. WordPress sites have a live REST API
that sync_wp_to_db() pulls from; markdown_export sites (e.g. Astro) don't — their
published articles are the `.md` files sitting in the site's `content_repo_path`.

This scans that folder, reads each file's YAML frontmatter (title/slug/date —
the same frontmatter markdown_publisher.export_markdown writes), and reconciles
the DB registry so that:

1. Content plan generation (site_analyst.py) sees every article already written
   and doesn't propose duplicates — the file-based equivalent of WP's live fetch.
2. The DB stays the single source of truth without a manual per-article update:
   for a markdown site, a file existing in the content repo IS "published", so
   the sync marks it published (new stub, or flips a matching draft).

Usage (CLI via main.py):
    python main.py --site 5 --sync-md

Usage (programmatic, e.g. before plan generation):
    from md_sync import get_md_post_list
    md_posts = get_md_post_list(site)   # [{title, slug}, ...]
"""

import os
import re
from collections import Counter
from typing import Dict, List, Optional

import yaml

from database import (
    get_site,
    get_topics_min,
    get_or_create_md_import_plan,
    import_md_post_stub,
    reconcile_md_topic,
    retire_missing_md_topics,
)
from logger import logger


# ── Frontmatter scan ────────────────────────────────────────────────────────────

_FRONTMATTER_RE = re.compile(r"^\s*---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_frontmatter(text: str) -> Dict:
    """Return the YAML frontmatter of a markdown document as a dict, or {} if the
    file has none / it doesn't parse. Tolerant by design — a malformed file must
    not abort a whole-repo scan. Line endings are normalized first so CRLF (Windows)
    files parse the same as LF."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning(f"[md_sync] frontmatter parse failed: {exc}")
        return {}


def _norm_title(title: str) -> str:
    """Normalize a title for exact-match comparison: lowercase, punctuation → single
    spaces, trimmed. Used to link a file to a DB row when slugs don't line up (the
    pipeline often left generated draft rows with an empty slug)."""
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _slug_from(front: Dict, path: str) -> str:
    """Prefer the frontmatter slug; fall back to the filename stem (export_markdown
    names files `<slug>.md`, so the stem is a reliable fallback)."""
    slug = str(front.get("slug") or "").strip().strip("/").lower()
    if slug:
        return slug
    return os.path.splitext(os.path.basename(path))[0].strip().lower()


def scan_md_files(content_repo_path: str) -> List[Dict]:
    """
    Scan a content repo for `*.md` files and return one dict per article:
    {"title": str, "slug": str, "date": str|None, "path": str}.

    Non-blocking: a missing directory or unreadable file is skipped, not raised —
    returns whatever was collected (may be []).
    """
    out: List[Dict] = []
    if not content_repo_path or not os.path.isdir(content_repo_path):
        logger.warning(f"[md_sync] content repo not found: {content_repo_path!r}")
        return out

    for name in sorted(os.listdir(content_repo_path)):
        if not name.endswith(".md"):
            continue
        path = os.path.join(content_repo_path, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as exc:
            logger.warning(f"[md_sync] could not read {name}: {exc}")
            continue
        front = _parse_frontmatter(text)
        slug = _slug_from(front, path)
        title = str(front.get("title") or "").strip() or slug.replace("-", " ")
        if not slug:
            continue
        out.append({"title": title, "slug": slug,
                    "date": front.get("date"), "path": path, "raw": text})
    return out


def get_md_post_list(site: Dict) -> List[Dict]:
    """
    Return [{title, slug}, ...] for every markdown article in the site's content
    repo — the markdown analog of wp_sync.get_wp_post_list, used to feed the plan
    generator / de-duplicator the list of articles already written.
    """
    return [{"title": p["title"], "slug": p["slug"]}
            for p in scan_md_files(site.get("content_repo_path", ""))]


# ── Repo → DB reconcile ─────────────────────────────────────────────────────────

def sync_md_to_db(site_id: int) -> Dict[str, int]:
    """
    Reconcile a markdown site's content repo into the topics DB.

    Matching strategy (per file):
      1. match an existing DB row by slug, else by normalized title (the pipeline
         often left generated draft rows with an EMPTY slug, so slug alone misses
         them and would create duplicates);
      2. matched → backfill the slug if empty + mark published + store the raw .md
         mirror (idempotent — unchanged file is a no-op);
      3. no match → new stub created (status='published') with the .md mirror.
    Files that vanished from the repo retire their DB row (content-mirrored rows
    only), so the registry stays a two-way source of truth.

    Returns stats dict:
      {"total_md": N, "created": N, "updated": N, "already_synced": N,
       "retired": N, "errors": N}
    """
    stats = {"total_md": 0, "created": 0, "updated": 0, "already_synced": 0,
             "retired": 0, "errors": 0}

    site = get_site(site_id)
    if not site:
        logger.error(f"[md_sync] Site {site_id} not found")
        stats["errors"] = 1
        return stats

    files = scan_md_files(site.get("content_repo_path", ""))
    stats["total_md"] = len(files)
    if not files:
        logger.warning(
            f"[md_sync] No markdown files found for site {site_id} "
            f"(content_repo_path={site.get('content_repo_path')!r})"
        )
        return stats

    # Load existing rows once and index by slug + normalized title. The title index
    # only keeps titles that are UNIQUE across the site's rows — an ambiguous title
    # (two rows normalize the same) must fall through to a fresh stub rather than
    # risk linking a file to the wrong row.
    rows = get_topics_min(site_id)
    by_slug = {(r["slug"] or "").strip().lower(): r["id"] for r in rows if (r["slug"] or "").strip()}
    title_counts = Counter(_norm_title(r["title"]) for r in rows)
    by_title = {_norm_title(r["title"]): r["id"]
                for r in rows if title_counts[_norm_title(r["title"])] == 1}
    matched_ids = set()

    plan_id = get_or_create_md_import_plan(site_id)

    for f in files:
        slug, title, raw = f["slug"], f["title"], f.get("raw")
        try:
            topic_id = by_slug.get(slug) or by_title.get(_norm_title(title))
            if topic_id and topic_id not in matched_ids:
                matched_ids.add(topic_id)
                if reconcile_md_topic(topic_id, slug, content_md=raw):
                    stats["updated"] += 1
                    logger.info(f"[md_sync] Linked & published: '{title}' (slug={slug})")
                else:
                    stats["already_synced"] += 1
            else:
                # No match, OR the matched row was already claimed by an earlier file
                # this run (two files → one row is a collision) → this is a distinct
                # article; register it as its own row rather than silently dropping it.
                new_id = import_md_post_stub(site_id, plan_id, title, slug, content_md=raw)
                if new_id:
                    by_slug[slug] = new_id
                    matched_ids.add(new_id)
                    stats["created"] += 1
                    logger.info(f"[md_sync] Imported stub: '{title}' (slug={slug})")
                else:
                    stats["already_synced"] += 1
        except Exception as exc:
            logger.warning(f"[md_sync] Error processing '{slug}': {exc}")
            stats["errors"] += 1

    # Two-way reconcile: retire content-mirrored rows whose .md file is now gone.
    try:
        stats["retired"] = retire_missing_md_topics(site_id, matched_ids)
        if stats["retired"]:
            logger.info(f"[md_sync] Retired {stats['retired']} row(s) whose .md file was removed")
    except Exception as exc:
        logger.warning(f"[md_sync] Retire pass skipped: {exc}")

    logger.info(
        f"[md_sync] site {site_id} done — "
        f"total={stats['total_md']} created={stats['created']} "
        f"updated={stats['updated']} already_synced={stats['already_synced']} "
        f"errors={stats['errors']}"
    )
    return stats
