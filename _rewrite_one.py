#!/usr/bin/env python3
"""
Regenerate a topic's content and UPDATE its existing live WP post in place
(same post ID / URL / slug — preserves authority; WP keeps a revision to roll back).

Usage: python3 _rewrite_one.py <topic_id>

Requires the topic to already have wp_post_id set. Keeps the current slug.
Unlike _write_one.py (which creates a new draft), this POSTs to /posts/{id}.
"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

with open(".env") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

if len(sys.argv) < 2:
    print("Usage: python3 _rewrite_one.py <topic_id>")
    sys.exit(1)

topic_id = int(sys.argv[1])

from database import get_topic, get_site, get_plan, update_topic_status, log_action
from template_assembler import assemble_final_html
from wp_publisher import publish_post
import seo_validator

topic = get_topic(topic_id)
if not topic:
    print(f"Topic {topic_id} not found"); sys.exit(1)
if not topic.get("wp_post_id"):
    print(f"Topic {topic_id} has no wp_post_id — use _write_one.py for new posts"); sys.exit(1)

site = get_site(topic["site_id"])
title = topic["title"]
wp_post_id = topic["wp_post_id"]
keep_slug = topic.get("slug")  # preserve existing URL
print(f"[{topic_id}] REWRITE → wp#{wp_post_id}  (slug: {keep_slug})")
print(f"{title}\nSite: #{site['id']} {site['name']}")

plan_context = {}
plan = get_plan(topic.get("plan_id"))
if plan and plan.get("extracted_json"):
    try:
        plan_context = json.loads(plan["extracted_json"]).get("global", {})
    except Exception:
        pass

for attempt in range(1, 4):
    print(f"\nAttempt {attempt}/3 — generating content...")
    try:
        content, seo_val = seo_validator.generate_and_validate(topic, site, plan_context)
        break
    except Exception as e:
        print(f"  Error: {e}")
        if attempt == 3:
            print("Failed after 3 attempts."); sys.exit(1)

publish_body = assemble_final_html(
    site=site, title=title,
    tldr=content.get("tldr", ""), content=content.get("content", ""),
    faq=content.get("faq", ""), meta_description=content.get("meta_description", ""),
    meta_title=content.get("meta_title") or title,
)

score = seo_val.get("score", 0)
print(f"\nSEO score: {score}/100  passed={seo_val.get('passed', False)}")

_PILLAR_SCHEMA = {
    "how_to": "HowTo", "how-to": "HowTo", "setup_tutorial": "HowTo",
    "definition": "Article", "definitions": "Article",
    "vs_comparison": "Article", "best_of": "Article", "buyer_guide": "Article",
    "feature_explainer": "TechArticle", "cost_roi": "Article", "use_case": "Article",
}
schema_type = _PILLAR_SCHEMA.get(topic.get("pillar", ""), "Article")

print(f"\nUpdating live WP post #{wp_post_id} in place...")
wp_id = publish_post(
    site=site, title=title, content_html=publish_body, status="publish",
    category=site.get("default_category"),
    slug=keep_slug,  # keep the existing URL
    meta_description=content.get("meta_description"),
    focus_keyword=content.get("focus_keyword") or topic.get("generated_focus_keyword", ""),
    seo_title=content.get("meta_title") or title,
    schema_type=schema_type, faq_html=content.get("faq", ""),
    update_post_id=wp_post_id,
)

if wp_id:
    update_topic_status(topic_id, "published", wp_post_id=wp_id,
                        generated_body=content.get("content", ""), final_html=publish_body)
    log_action(topic_id, "rewrite", f"Rewrote live post #{wp_id} (head-to-head), SEO {score}/100")
    print(f"\n✓ topic#{topic_id} → rewrote wp#{wp_id}  SEO {score}/100")
    print(f"  Live: {site['wp_url']}/{keep_slug}/")
else:
    print("✗ WP update failed"); sys.exit(1)
