"""One-off: generate + draft a single topic by ID (mirrors scheduler.run_automation_cycle)."""
import json, sys
from database import get_site, get_topic, get_plan, update_topic_status, log_action
from content_generator import generate_post_content
from template_assembler import assemble_final_html
from publisher import publish_for_site, is_wordpress

TOPIC_ID = int(sys.argv[1])

topic = get_topic(TOPIC_ID)
assert topic, f"topic {TOPIC_ID} not found"
site = get_site(topic["site_id"])
title = topic["title"]
print(f"→ Generating: {title}  (site {site['name']}, topic #{TOPIC_ID})", flush=True)

plan_context = {}
plan = get_plan(topic.get("plan_id"))
if plan and plan.get("extracted_json"):
    plan_context = json.loads(plan["extracted_json"]).get("global", {})

import seo_validator
content, seo_val = seo_validator.generate_and_validate(topic, site, plan_context)
print(f"✓ Content generated (persona: {content.get('writing_persona','?')}) | "
      f"SEO {seo_val['score']}/100 {'PASS' if seo_val['passed'] else 'FAIL'}"
      f"{' (revised)' if seo_val.get('revised') else ''}", flush=True)

# WordPress sites get the assembled HTML page; markdown_export sites pass the raw
# content body (converted to Markdown at output time).
if is_wordpress(site):
    publish_body = assemble_final_html(
        site=site, title=title,
        tldr=content.get("tldr", ""), content=content.get("content", ""),
        faq=content.get("faq", ""), meta_description=content.get("meta_description", ""),
        meta_title=content.get("meta_title") or title,
    )
else:
    publish_body = content.get("content", "")

update_topic_status(TOPIC_ID, "content_generated",
    generated_tldr=content.get("tldr",""), generated_body=content.get("content",""),
    generated_faq=content.get("faq",""), generated_meta_description=content.get("meta_description",""),
    generated_meta_title=content.get("meta_title",""), generated_slug=content.get("slug",""),
    writing_persona=content.get("writing_persona",""),
    final_html=publish_body if is_wordpress(site) else "")

if not seo_val.get("passed"):
    issues = "; ".join(f["detail"] for f in seo_val["findings"][:6])
    msg = f"SEO gate: {seo_val['score']}/100 — held for review. {issues}"
    update_topic_status(TOPIC_ID, "content_generated", last_error=msg)
    log_action(TOPIC_ID, "seo_hold", msg)
    print(f"⚠ HELD FOR REVIEW (SEO {seo_val['score']}/100): {issues}", flush=True)
    raise SystemExit(0)

_SCHEMA = {"how_to":"HowTo","setup_tutorial":"HowTo","vs_comparison":"Article",
           "best_of":"Article","buyer_guide":"Article","feature_explainer":"TechArticle",
           "cost_roi":"Article","use_case":"Article","definition":"Article"}
schema_type = _SCHEMA.get(topic.get("pillar",""), "Article")

print(f"→ Output ({site.get('platform') or 'wordpress'}) ...", flush=True)
res = publish_for_site(
    site=site, title=title, content_html=publish_body, status="draft",
    category=site.get("default_category"), slug=topic.get("slug") or content.get("slug"),
    meta_description=content.get("meta_description"),
    focus_keyword=content.get("focus_keyword") or topic.get("generated_focus_keyword",""),
    seo_title=content.get("meta_title") or title, schema_type=schema_type,
    faq_html=content.get("faq",""))
assert res, "publish/output returned no result"

if res["kind"] == "wp":
    update_topic_status(TOPIC_ID, "draft", wp_post_id=res["id"])
    log_action(TOPIC_ID, "published", f"Draft created. WP Post ID: {res['id']}")
    print(f"✓ DONE — WP draft #{res['id']}: {site['wp_url'].rstrip('/')}/?p={res['id']}&preview=true", flush=True)
else:
    update_topic_status(TOPIC_ID, "draft", target_url=res["url"], generated_slug=res.get("slug"))
    log_action(TOPIC_ID, "published", f"Wrote markdown: {res['path']}")
    print(f"✓ DONE — markdown: {res['path']}  (url: {res['url']})", flush=True)

print(f"  words(approx): {len(publish_body.split())}", flush=True)
