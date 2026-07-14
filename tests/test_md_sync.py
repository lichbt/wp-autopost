"""Tests for md_sync — reconcile a markdown_export site's content repo into the DB
registry so plan dedup sees every .md article already written."""
import pytest

import md_sync
import wp_sync
from database import get_db_connection, add_plan, add_topics_bulk, encrypt_password


# ── fixtures ────────────────────────────────────────────────────────────────────

@pytest.fixture
def md_site(db_conn, tmp_path):
    """A markdown_export site whose content_repo_path is an empty temp dir."""
    repo = tmp_path / "articles"
    repo.mkdir()
    cur = db_conn.cursor()
    cur.execute("""
        INSERT INTO sites (name, wp_url, wp_username, wp_app_password, blog_template,
                          platform, content_repo_path, posts_per_day)
        VALUES (?, ?, 'admin', ?, 'x', 'markdown_export', ?, ?)
    """, ("MD Site", "https://md.example.com", encrypt_password("pw"), str(repo), 2))
    site_id = cur.lastrowid
    db_conn.commit()
    return {"id": site_id, "repo": repo}


def _write_md(repo, filename, *, title=None, slug=None, extra=""):
    fm = ["---"]
    if title is not None:
        fm.append(f'title: "{title}"')
    if slug is not None:
        fm.append(f'slug: "{slug}"')
    fm.append("date: 2026-07-01")
    fm.append("---")
    body = "\n".join(fm) + f"\n\n{extra or 'Body text.'}\n"
    (repo / filename).write_text(body, encoding="utf-8")


# ── scanning ────────────────────────────────────────────────────────────────────

def test_scan_reads_frontmatter(md_site):
    _write_md(md_site["repo"], "free-invoice-template.md",
              title="Free Invoice Template", slug="free-invoice-template")
    found = md_sync.scan_md_files(str(md_site["repo"]))
    assert len(found) == 1
    assert found[0]["title"] == "Free Invoice Template"
    assert found[0]["slug"] == "free-invoice-template"


def test_scan_slug_falls_back_to_filename(md_site):
    # No slug in frontmatter → derived from the filename stem.
    _write_md(md_site["repo"], "how-to-write-an-invoice.md", title="How to Write an Invoice")
    found = md_sync.scan_md_files(str(md_site["repo"]))
    assert found[0]["slug"] == "how-to-write-an-invoice"


def test_scan_tolerates_malformed_and_non_md(md_site):
    _write_md(md_site["repo"], "good.md", title="Good", slug="good")
    (md_site["repo"] / "broken.md").write_text("---\n: : bad yaml :\n---\nbody\n", encoding="utf-8")
    (md_site["repo"] / "notes.txt").write_text("not markdown", encoding="utf-8")
    found = md_sync.scan_md_files(str(md_site["repo"]))
    slugs = {f["slug"] for f in found}
    assert "good" in slugs          # good file parsed
    assert "notes" not in slugs     # .txt ignored
    # broken.md still yields a row (slug from filename), never raises
    assert "broken" in slugs


def test_scan_missing_dir_returns_empty():
    assert md_sync.scan_md_files("/no/such/path") == []


def test_scan_handles_crlf_frontmatter(md_site):
    # Windows CRLF line endings must parse the same as LF.
    (md_site["repo"] / "crlf.md").write_bytes(
        b'---\r\ntitle: "CRLF Article"\r\nslug: "crlf-article"\r\ndate: 2026-07-01\r\n---\r\n\r\nBody.\r\n'
    )
    found = md_sync.scan_md_files(str(md_site["repo"]))
    assert found and found[0]["title"] == "CRLF Article"
    assert found[0]["slug"] == "crlf-article"


# ── sync → DB ───────────────────────────────────────────────────────────────────

def test_sync_creates_published_stubs(md_site):
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a")
    _write_md(md_site["repo"], "b.md", title="Article B", slug="b")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats == {"total_md": 2, "created": 2, "updated": 0, "already_synced": 0,
                     "retired": 0, "errors": 0}

    rows = get_db_connection().execute(
        "SELECT slug, status, pillar, content_md FROM topics WHERE site_id = ? ORDER BY slug",
        (md_site["id"],),
    ).fetchall()
    assert [r["slug"] for r in rows] == ["a", "b"]
    assert all(r["status"] == "published" for r in rows)
    assert all(r["pillar"] == "imported" for r in rows)
    # raw .md mirror stored so the DB can rebuild the file
    assert all(r["content_md"] and "---" in r["content_md"] for r in rows)


def test_sync_is_idempotent(md_site):
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a")
    md_sync.sync_md_to_db(md_site["id"])
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["created"] == 0
    assert stats["already_synced"] == 1
    # still exactly one row
    n = get_db_connection().execute(
        "SELECT COUNT(*) c FROM topics WHERE site_id = ?", (md_site["id"],)
    ).fetchone()["c"]
    assert n == 1


def test_sync_marks_existing_draft_published(md_site):
    # Pipeline generated this topic as a draft; the .md now exists on disk.
    plan_id = add_plan(md_site["id"], "raw", None)
    add_topics_bulk(md_site["id"], plan_id, [
        {"title": "Consulting Invoice Template", "slug": "consulting-invoice-template"},
    ])
    get_db_connection().execute(
        "UPDATE topics SET status='draft' WHERE site_id=? AND slug=?",
        (md_site["id"], "consulting-invoice-template"),
    )
    get_db_connection().commit()

    _write_md(md_site["repo"], "consulting-invoice-template.md",
              title="Consulting Invoice Template", slug="consulting-invoice-template")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["updated"] == 1 and stats["created"] == 0

    status = get_db_connection().execute(
        "SELECT status FROM topics WHERE site_id=? AND slug=?",
        (md_site["id"], "consulting-invoice-template"),
    ).fetchone()["status"]
    assert status == "published"


def test_sync_links_slugless_draft_by_title(md_site):
    # Real-world case: the pipeline generated this as a draft but never wrote a
    # slug; the .md exists on disk. Match must fall back to title and backfill slug.
    plan_id = add_plan(md_site["id"], "raw", None)
    add_topics_bulk(md_site["id"], plan_id, [
        {"title": "Net 30 Payment Terms Explained: What It Means", "slug": ""},
    ])
    get_db_connection().execute(
        "UPDATE topics SET status='draft', slug='' WHERE site_id=? AND title LIKE 'Net 30%'",
        (md_site["id"],),
    )
    get_db_connection().commit()

    _write_md(md_site["repo"], "net-30-payment-terms.md",
              title="Net 30 Payment Terms Explained: What It Means", slug="net-30-payment-terms")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["updated"] == 1 and stats["created"] == 0   # linked, not duplicated

    row = get_db_connection().execute(
        "SELECT status, slug FROM topics WHERE site_id=? AND title LIKE 'Net 30%'",
        (md_site["id"],),
    ).fetchone()
    assert row["status"] == "published"
    assert row["slug"] == "net-30-payment-terms"             # slug backfilled from the file

    # No duplicate row was created.
    n = get_db_connection().execute(
        "SELECT COUNT(*) c FROM topics WHERE site_id=? AND title LIKE 'Net 30%'", (md_site["id"],)
    ).fetchone()["c"]
    assert n == 1


def test_sync_stores_and_refreshes_content_md(md_site):
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a", extra="First body.")
    md_sync.sync_md_to_db(md_site["id"])
    row = get_db_connection().execute(
        "SELECT content_md FROM topics WHERE site_id=? AND slug='a'", (md_site["id"],)
    ).fetchone()
    assert "First body." in row["content_md"]

    # Re-sync unchanged → no-op (idempotent).
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["updated"] == 0 and stats["already_synced"] == 1

    # Edit the file → content mirror refreshes and it's reported as updated.
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a", extra="Edited body.")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["updated"] == 1
    row = get_db_connection().execute(
        "SELECT content_md FROM topics WHERE site_id=? AND slug='a'", (md_site["id"],)
    ).fetchone()
    assert "Edited body." in row["content_md"]


def test_sync_retires_deleted_file(md_site):
    _write_md(md_site["repo"], "hourly.md", title="How to Invoice for Hourly Work", slug="hourly")
    _write_md(md_site["repo"], "net30.md", title="Net 30 Payment Terms Explained", slug="net30")
    md_sync.sync_md_to_db(md_site["id"])

    # Delete one file, re-sync → its row is retired (not deleted).
    (md_site["repo"] / "net30.md").unlink()
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["retired"] == 1 and stats["total_md"] == 1

    row = get_db_connection().execute(
        "SELECT status, retired_at FROM topics WHERE site_id=? AND slug='net30'", (md_site["id"],)
    ).fetchone()
    assert row["retired_at"] is not None    # tombstoned, row still present

    # A retired article must NOT block re-proposing it in a new plan.
    res = wp_sync.find_plan_duplicates(
        md_site["id"], [{"title": "Net 30 Payment Terms Explained", "slug": "net30b"}],
        include_live=False)
    assert len(res["duplicates"]) == 0


def test_retired_row_revived_when_file_returns(md_site):
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a")
    md_sync.sync_md_to_db(md_site["id"])
    (md_site["repo"] / "a.md").unlink()
    md_sync.sync_md_to_db(md_site["id"])            # retires it

    # File comes back → row revived, no duplicate created.
    _write_md(md_site["repo"], "a.md", title="Article A", slug="a")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["retired"] == 0
    rows = get_db_connection().execute(
        "SELECT status, retired_at FROM topics WHERE site_id=? AND slug='a'", (md_site["id"],)
    ).fetchall()
    assert len(rows) == 1 and rows[0]["retired_at"] is None and rows[0]["status"] == "published"


def test_sync_never_retires_rows_without_content_md(md_site):
    # A pre-existing published row with no .md mirror (predates content_md tracking)
    # must never be retired, even though no file matches it.
    plan_id = add_plan(md_site["id"], "raw", None)
    add_topics_bulk(md_site["id"], plan_id, [{"title": "Legacy Post", "slug": "legacy-post"}])
    get_db_connection().execute(
        "UPDATE topics SET status='published' WHERE site_id=? AND slug='legacy-post'",
        (md_site["id"],),
    )
    get_db_connection().commit()

    _write_md(md_site["repo"], "a.md", title="Article A", slug="a")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["retired"] == 0
    legacy = get_db_connection().execute(
        "SELECT retired_at FROM topics WHERE site_id=? AND slug='legacy-post'", (md_site["id"],)
    ).fetchone()
    assert legacy["retired_at"] is None


def test_ambiguous_title_does_not_mislink(md_site):
    # Two slugless draft rows normalize to the SAME title. A file with that title
    # must NOT be linked to either (ambiguous) — it registers as its own row.
    plan_id = add_plan(md_site["id"], "raw", None)
    add_topics_bulk(md_site["id"], plan_id, [
        {"title": "Invoice Guide", "slug": ""},
        {"title": "Invoice Guide", "slug": ""},
    ])

    _write_md(md_site["repo"], "invoice-guide.md", title="Invoice Guide", slug="invoice-guide")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["created"] == 1 and stats["updated"] == 0   # new row, no mislink

    # The two ambiguous rows are untouched — neither had its slug backfilled (the
    # real "was it mislinked?" signal) — and the file registered as its own row.
    n_slugless = get_db_connection().execute(
        "SELECT COUNT(*) c FROM topics WHERE site_id=? AND COALESCE(slug,'')=''", (md_site["id"],)
    ).fetchone()["c"]
    assert n_slugless == 2
    assert get_db_connection().execute(
        "SELECT COUNT(*) c FROM topics WHERE site_id=? AND slug='invoice-guide'", (md_site["id"],)
    ).fetchone()["c"] == 1


def test_two_files_same_title_both_registered(md_site):
    # Two distinct files that normalize to the same title (different slugs) must both
    # register — the second must not be silently swallowed as already_synced.
    _write_md(md_site["repo"], "one.md", title="Same Title", slug="one")
    _write_md(md_site["repo"], "two.md", title="Same Title", slug="two")
    stats = md_sync.sync_md_to_db(md_site["id"])
    assert stats["created"] == 2
    slugs = {r["slug"] for r in get_db_connection().execute(
        "SELECT slug FROM topics WHERE site_id=?", (md_site["id"],)).fetchall()}
    assert {"one", "two"} <= slugs


def test_sync_missing_repo_is_tolerant(db_conn):
    cur = db_conn.cursor()
    cur.execute("""
        INSERT INTO sites (name, wp_url, wp_username, wp_app_password, blog_template,
                          platform, content_repo_path, posts_per_day)
        VALUES (?, 'https://x.example.com', 'admin', ?, 'x', 'markdown_export', ?, ?)
    """, ("No Repo", encrypt_password("pw"), "/no/such/path", 2))
    site_id = cur.lastrowid
    db_conn.commit()
    stats = md_sync.sync_md_to_db(site_id)
    assert stats["total_md"] == 0 and stats["errors"] == 0


# ── dedup wiring ────────────────────────────────────────────────────────────────

def test_dedup_sees_md_files(md_site):
    _write_md(md_site["repo"], "net-30-payment-terms-explained.md",
              title="Net 30 Payment Terms Explained", slug="net-30-payment-terms-explained")
    proposed = [
        {"title": "Net 30 Payment Terms Explained: The Complete Guide", "slug": "x1"},  # dup of the .md file
        {"title": "How to Price a Consulting Retainer", "slug": "x2"},                   # unique
    ]
    # include_live=False mirrors how site_analyst calls it for non-WP sites; the
    # markdown scan must still catch the duplicate.
    res = wp_sync.find_plan_duplicates(md_site["id"], proposed, include_live=False)
    dup_titles = {d["title"] for d in res["duplicates"]}
    assert "Net 30 Payment Terms Explained: The Complete Guide" in dup_titles
    assert res["duplicates"][0]["source"] == "file"
    assert len(res["unique"]) == 1
