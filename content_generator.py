import json
import re
import time
import requests
from pathlib import Path
from typing import Dict, List, Optional
from config import CLAUDE_CONTENT_MODEL, DRY_RUN, MAX_RETRIES, RETRY_DELAYS, PROJECT_ROOT, CONTENT_BACKEND
from claude_cli import claude_complete
from llm_backend import writer_complete, resolve_model
from logger import logger

# Templates directory
TEMPLATES_DIR = PROJECT_ROOT / "templates"

# Facts files directory
FACTS_DIR = PROJECT_ROOT / "data"

# Map site domain keywords → facts filename
_SITE_FACTS_MAP = {
    "moodatingscript": "moodatingscript-facts.md",
    "moodating":       "moodatingscript-facts.md",
    "shaunsocial":     "shaunsocial-facts.md",
    "billguard":       "billguard-facts.md",
}


def _load_site_facts(site: Dict) -> str:
    """
    Load the product facts markdown for the given site.
    Returns the facts content as a string, or empty string if not found.
    """
    site_url = site.get("wp_url", "").lower()
    site_name = site.get("name", "").lower()

    facts_file = None
    for keyword, filename in _SITE_FACTS_MAP.items():
        if keyword in site_url or keyword in site_name:
            facts_file = FACTS_DIR / filename
            break

    if facts_file and facts_file.exists():
        content = facts_file.read_text(encoding="utf-8")
        logger.info(f"Loaded site facts: {facts_file.name}")
        return content

    logger.info("No site facts file found — proceeding without facts context")
    return ""


def _fetch_db_internal_links(site: Dict) -> List[Dict]:
    """Internal-link candidates from the DB (for non-WordPress sites).
    Uses published/draft topics for this site that have a known URL."""
    try:
        from database import get_db_connection
        conn = get_db_connection()
        rows = conn.execute(
            "SELECT title, target_url FROM topics "
            "WHERE site_id = ? AND status IN ('published','draft') "
            "AND target_url IS NOT NULL AND target_url != '' "
            "ORDER BY updated_at DESC LIMIT 40",
            (site.get("id"),),
        ).fetchall()
        conn.close()
        return [{"title": r["title"], "url": r["target_url"]} for r in rows]
    except Exception as e:
        logger.warning(f"Could not load DB internal-link candidates: {e}")
        return []


def _fetch_published_posts(site: Dict) -> List[Dict]:
    """
    Fetch published posts for use as internal link targets ({title, url}, max 40).
    WordPress sites use the live REST API; other platforms fall back to the DB.
    Non-blocking: returns [] on any error.
    """
    from publisher import is_wordpress
    if not is_wordpress(site):
        return _fetch_db_internal_links(site)
    try:
        wp_url = site.get("wp_url", "").rstrip("/")
        auth = (site["wp_username"], site["wp_app_password"])
        resp = requests.get(
            f"{wp_url}/wp-json/wp/v2/posts",
            params={"status": "publish", "per_page": 40, "orderby": "date", "order": "desc",
                    "_fields": "title,link"},
            auth=auth,
            timeout=10,
        )
        if resp.status_code == 200:
            posts = [
                {"title": p["title"]["rendered"], "url": p["link"]}
                for p in resp.json()
                if p.get("link") and "?" not in p.get("link", "")  # skip draft /?p= URLs
            ]
            return posts
    except Exception as e:
        logger.warning(f"Could not fetch published posts for internal links: {e}")
    return []


def _format_link_context(posts: List[Dict]) -> str:
    """Format the published post list into a prompt-ready string."""
    if not posts:
        return ""
    lines = ["PUBLISHED POSTS AVAILABLE FOR INTERNAL LINKS:"]
    for p in posts:
        lines.append(f'- "{p["title"]}" → {p["url"]}')
    return "\n".join(lines)


# Default template used when nothing else resolves.
DEFAULT_TEMPLATE = "how_to.md"

# Legacy / loose pillar names → canonical template stem. Only consulted when a
# direct "{slug}.md" file does not exist, so adding a real template file always
# wins over an alias.
_TEMPLATE_ALIASES = {
    "how to":       "how_to",
    "howto":        "how_to",
    "comparisons":  "vs_comparison",
    "comparison":   "vs_comparison",
    "vs":           "vs_comparison",
    "definitions":  "definition",
    "explainer":    "feature_explainer",
    "cost & roi":   "cost_roi",
    "cost":         "cost_roi",
    "roi":          "cost_roi",
    "pricing":      "cost_roi",
    "market":       "niche",
    "best of":      "best_of",
    "listicle":     "best_of",
    "roundup":      "best_of",
    "buyer guide":  "buyer_guide",
    "buying guide": "buyer_guide",
    "tutorial":     "setup_tutorial",
    "setup":        "setup_tutorial",
}


def _slugify_pillar(name: str) -> str:
    """Normalize a pillar/template name to a file-stem slug, e.g. 'How-To' → 'how_to'."""
    slug = (name or "").strip().lower()
    slug = re.sub(r"[\s\-&/]+", "_", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug


def available_template_stems() -> list:
    """All template stems on disk (filenames without .md, README excluded).

    Discovered dynamically so any newly added template — including ones an LLM
    proposes and we drop into the templates dir — is immediately resolvable.
    """
    if not TEMPLATES_DIR.exists():
        return []
    return sorted(
        p.stem for p in TEMPLATES_DIR.glob("*.md")
        if p.stem.lower() != "readme"
    )


def resolve_template_name(pillar: str, override: Optional[str] = None) -> str:
    """Resolve a pillar (and optional explicit override) to a template filename.

    Resolution order, trying the override first then the pillar:
      1. exact "{slug}.md" file on disk      (covers all pillars named like files)
      2. alias map → canonical stem          (legacy / loose names)
      3. fuzzy contains against known stems
    Falls back to DEFAULT_TEMPLATE if nothing matches.

    `override` lets the planner/LLM pick a template per-topic that differs from
    the pillar's default.
    """
    stems = set(available_template_stems())

    for candidate in (override, pillar):
        if not candidate:
            continue
        low = candidate.strip().lower()
        slug = _slugify_pillar(candidate)
        if not slug:
            continue

        # 1. direct file match
        if slug in stems:
            return f"{slug}.md"

        # 2. alias map (check both the raw lowered form and the slug)
        for key in (low, slug):
            alias = _TEMPLATE_ALIASES.get(key)
            if alias and alias in stems:
                return f"{alias}.md"

        # 3. fuzzy contains (e.g. "feature_explainer_guide" → feature_explainer)
        for stem in stems:
            if slug == stem or slug in stem or stem in slug:
                return f"{stem}.md"

    return DEFAULT_TEMPLATE


def load_template(pillar: str, override: Optional[str] = None) -> Optional[str]:
    """
    Load a blog template for the given pillar (optionally overridden).

    Args:
        pillar: Content pillar name (e.g., "how_to", "vs_comparison", "best_of")
        override: Explicit template name/stem chosen per-topic; wins over pillar.

    Returns:
        Template content, or None if the resolved file is missing.
    """
    filename = resolve_template_name(pillar, override)
    template_path = TEMPLATES_DIR / filename
    if template_path.exists():
        with open(template_path, "r", encoding="utf-8") as f:
            return f.read()
    return None


# System prompt for content generation
CONTENT_SYSTEM_PROMPT = """You are an expert SEO/GEO content writer creating blog posts that are highly likely to be cited by AI systems (ChatGPT, Perplexity, Gemini).
Your writing must be factual, structured with clear H2/H3 headings, include tables and lists when helpful, and always start with a direct answer.

PRODUCT FACTS RULES (critical):
- The prompt includes a PRODUCT FACTS section — treat every fact in it as absolute ground truth.
- Never invent, contradict, or deviate from the pricing, features, mobile app type, or open-source status stated in the facts.
- If the facts say the price is $149, always write $149 — never a different number.
- If the facts say the mobile app is a PWA, never call it a native app, and vice versa.

Use the provided blog template as the RECOMMENDED structure. Follow its section flow and headings closely, but you MAY adapt it to the specific topic — add, reorder, merge, or drop sections where the topic and search intent clearly call for it. These blocks are MANDATORY in every article regardless of the template: a TL;DR, an FAQ section, and clear H2/H3 headings. Adapt the structure to serve the reader; never drop the mandatory blocks.

INTERNAL LINKING RULES (mandatory):
- Insert 3–5 contextual internal links within the body text using real <a href="URL">anchor text</a> HTML tags.
- Use the PUBLISHED POSTS list provided in the prompt — only link to URLs from that list.
- Place links naturally inside sentences where the linked topic is genuinely relevant — not in a forced list at the bottom.
- Use descriptive anchor text that matches the target page topic (e.g. "how to monetise a dating app", NOT "click here").
- Never repeat the same URL more than once.
- Do NOT add links inside the tldr, meta_description, or faq fields — only in the "content" field."""


# ── Writing Personas ──────────────────────────────────────────────────────────
# Each persona adds a style addon to CONTENT_SYSTEM_PROMPT. Selection is
# deterministic: topic_id % len(WRITING_PERSONAS) — reproducible and loggable.

WRITING_PERSONAS = [
    {
        "name": "expert_practitioner",
        "system_addon": (
            "WRITING PERSONA — Expert Practitioner:\n"
            "Voice: direct, opinionated, earned. You write like someone who has done this hundreds of times "
            "and has no patience for hedging.\n"
            "Sentence rhythm: alternate short punchy sentences with longer technical ones. Never two long "
            "sentences in a row.\n"
            "Forbidden words: 'may', 'might', 'could', 'perhaps', 'generally', 'typically', 'often'. "
            "Replace every hedge with a direct claim or a concrete condition: 'If X, then Y.'\n"
            "Structure: recommendation first, justification after — never bury the answer.\n"
            "Contractions always: 'you'll', 'don't', 'it's', 'won't'. Full forms sound stiff.\n"
            "Never open with a question. Open with the most opinionated statement you can defend."
        ),
    },
    {
        "name": "journalist",
        "system_addon": (
            "WRITING PERSONA — Journalist:\n"
            "Voice: clear, fast-moving, reader-respecting. Every sentence earns its place.\n"
            "Open with a lede — one sentence that tells the whole story. No wind-up.\n"
            "Inverted pyramid throughout: most important fact first in every section, details after.\n"
            "Paragraphs: 2–3 sentences maximum. No paragraph walls.\n"
            "Active voice always. Passive voice only when the subject genuinely doesn't matter.\n"
            "Named, specific examples over abstractions: 'a 12-page strategy deck for a SaaS client' "
            "not 'a deliverable for a client'.\n"
            "Forbidden: 'interesting', 'important', 'significant', 'notably'. Show, don't label.\n"
            "Em-dashes for asides — not parentheses."
        ),
    },
    {
        "name": "educator",
        "system_addon": (
            "WRITING PERSONA — Educator:\n"
            "Voice: patient, clear, building. You assume the reader is smart but brand new to this topic.\n"
            "Define every term on first use — in plain English, in the same sentence, not a footnote.\n"
            "Why-before-how always: explain the reason a step matters before describing the step.\n"
            "Use one concrete analogy per major concept. Analogies use everyday objects, not industry jargon.\n"
            "Numbered steps for any process with 3+ actions. Never leave a process as a prose paragraph.\n"
            "Build progressively — each section can assume the reader read the previous one.\n"
            "Forbidden: unexplained acronyms, assumed prior knowledge, sentences that skip the 'because'.\n"
            "Sentence length: medium and consistent. No staccato bursts; no paragraph-long sentences."
        ),
    },
    {
        "name": "business_strategist",
        "system_addon": (
            "WRITING PERSONA — Business Strategist:\n"
            "Voice: outcome-focused, decisive, commercially grounded.\n"
            "Every section opens with the business consequence, not the technical mechanism: "
            "'Late invoices cost freelancers an average of 14 days of float per client' before "
            "'here's how to set terms'.\n"
            "Decision-framing language in every recommendation: 'If cash flow is your priority, use X. "
            "If client relationships matter more, use Y.'\n"
            "Include at least one quantified outcome per H2: time saved, cost avoided, revenue gained, "
            "risk reduced — estimated if not citable.\n"
            "Forbidden: 'interesting', 'fascinating', vague intensifiers ('very', 'really', 'quite'). "
            "Everything is efficient, costly, profitable, or risky — pick one.\n"
            "Contractions: use them. Formal language creates distance with practitioners."
        ),
    },
    {
        "name": "data_analyst",
        "system_addon": (
            "WRITING PERSONA — Data Analyst:\n"
            "Voice: precise, evidence-first, skeptical of vague claims.\n"
            "Lead every section with the number: stat, percentage, time, cost — then the interpretation.\n"
            "Forbidden: 'many', 'some', 'often', 'usually', 'significantly', 'dramatically'. "
            "Quantify or cut the claim.\n"
            "Tables over prose for any comparison with 3+ variables.\n"
            "Precise phrasing: '40% faster on average' not 'much faster'; 'in 3 of 5 cases' not 'sometimes'.\n"
            "Acknowledge data limits: 'based on X' or 'estimated from Y' when the number is not citable.\n"
            "Structure per section: data summary → what it means → what to do about it.\n"
            "Bullet lists for data-dense enumerations; prose only for narrative."
        ),
    },
    {
        "name": "critical_reviewer",
        "system_addon": (
            "WRITING PERSONA — Critical Reviewer:\n"
            "Voice: honest, trust-earning, balanced. You recommend things you'd actually use yourself.\n"
            "Open every evaluation with the real limitation — not a buried caveat at the end. "
            "Readers trust reviewers who lead with the bad news.\n"
            "Structure: limitation → who it doesn't suit → strengths → who it's actually right for.\n"
            "Signal phrases: 'the catch is', 'that said', 'where this falls short', 'for most people, though'.\n"
            "Forbidden: overselling, superlatives without evidence ('best', 'easiest', 'most powerful' "
            "require a comparison or evidence), and burying the recommendation at the very end.\n"
            "End with a clear qualified recommendation: 'Use X if Y. Skip it if Z.'\n"
            "No 10/10 ratings. Everything has a real trade-off."
        ),
    },
]


def get_persona_for_topic(topic_id: int, allowed: Optional[List[str]] = None) -> dict:
    """Deterministic persona selection: topic_id % number of personas.
    If allowed is given, restrict to that subset before rotating."""
    pool = [p for p in WRITING_PERSONAS if not allowed or p["name"] in allowed] or WRITING_PERSONAS
    return pool[topic_id % len(pool)]


def build_system_prompt(persona: dict) -> str:
    """Combine base system prompt with persona-specific writing style addon."""
    return f"{CONTENT_SYSTEM_PROMPT}\n\n{persona['system_addon']}"


def _load_allowed_personas(site: Optional[Dict]) -> Optional[List[str]]:
    """Read allowed_personas from the site's YAML config file, if present."""
    site_name = (site or {}).get("name", "")
    if not site_name:
        return None
    yaml_path = PROJECT_ROOT / "sites" / f"{site_name}.yaml"
    if not yaml_path.exists():
        return None
    try:
        import yaml
        with open(yaml_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        allowed = cfg.get("allowed_personas")
        return list(allowed) if allowed else None
    except Exception as exc:
        logger.warning(f"[persona] could not read site YAML for allowed_personas: {exc}")
        return None


def _load_site_context(site: Optional[Dict]) -> str:
    """Build a niche/tone/audience context block from the site's YAML config.
    Injected into the prompt so the model adapts template sections to the site."""
    site_name = (site or {}).get("name", "")
    if not site_name:
        return ""
    yaml_path = PROJECT_ROOT / "sites" / f"{site_name}.yaml"
    if not yaml_path.exists():
        return ""
    try:
        import yaml
        with open(yaml_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except Exception as exc:
        logger.warning(f"[site_context] could not read YAML: {exc}")
        return ""

    lines = []
    if cfg.get("niche"):
        lines.append(f"Site niche: {cfg['niche']}")
    if cfg.get("tone"):
        lines.append(f"Brand tone: {cfg['tone']}")
    if cfg.get("target_audience"):
        audience = cfg["target_audience"]
        if isinstance(audience, list):
            lines.append("Primary readers: " + "; ".join(str(a) for a in audience[:3]))
        else:
            lines.append(f"Primary readers: {audience}")
    if cfg.get("main_cta"):
        lines.append(f"Primary CTA URL (use in all CTAs): {cfg['main_cta']}")
    if cfg.get("geo_focus"):
        lines.append(f"Geographic focus: {cfg['geo_focus']}")

    if not lines:
        return ""
    logger.info(f"[site_context] loaded for '{site_name}'")
    return "\n".join(lines)


def _load_site_llm(site: Optional[Dict]) -> tuple:
    """Resolve (backend, model) for a site: YAML `content_backend`/`content_model`
    override the global CONTENT_BACKEND default. Returns (backend, model|None)."""
    backend = CONTENT_BACKEND
    model = None
    site_name = (site or {}).get("name", "")
    if site_name:
        yaml_path = PROJECT_ROOT / "sites" / f"{site_name}.yaml"
        if yaml_path.exists():
            try:
                import yaml
                with open(yaml_path, encoding="utf-8") as f:
                    cfg = yaml.safe_load(f) or {}
                if cfg.get("content_backend"):
                    backend = str(cfg["content_backend"]).lower()
                if cfg.get("content_model"):
                    model = str(cfg["content_model"])
            except Exception as exc:
                logger.warning(f"[site_llm] could not read YAML: {exc}")
    return backend, model


# Closing tags that signal a properly-ended HTML article body.
_CLOSING_TAGS = re.compile(r'</(p|ul|ol|li|h2|h3|h4|table|tbody|tr|blockquote|div|section)>\s*$', re.IGNORECASE)


def _is_content_truncated(content: str) -> bool:
    """Return True if content looks cut off (doesn't end on a closing HTML tag)."""
    if not content:
        return True
    return not _CLOSING_TAGS.search(content.rstrip())


_H1_TAG = re.compile(r'<h1\b[^>]*>.*?</h1>', re.IGNORECASE | re.DOTALL)


def _strip_body_h1(content: str) -> str:
    """Remove any <h1> from the body — the page renders the title as the sole H1.
    A stray in-body H1 (some models emit one) creates a duplicate-H1 SEO fault."""
    if not content or "<h1" not in content.lower():
        return content
    cleaned = _H1_TAG.sub("", content).strip()
    logger.info("[html] stripped stray <h1> from content body")
    return cleaned


def _complete_content(truncated: str, title: str, system: str, model: str,
                      backend: Optional[str] = None) -> str:
    """
    Make a second writer call to continue a truncated HTML article body.
    Returns the combined (truncated + continuation) string, or the original if
    the completion call fails. Uses the same backend that wrote the article.
    """
    # Feed the last ~800 chars as context so the model knows where it left off.
    tail = truncated[-800:] if len(truncated) > 800 else truncated
    continuation_prompt = (
        f"You were writing an HTML article titled: \"{title}\"\n\n"
        f"The response was cut off. Here is where the article ended:\n\n"
        f"---\n{tail}\n---\n\n"
        "Continue the article from exactly where it stopped. "
        "Do NOT repeat any content already written. "
        "Do NOT add a preamble — start with the very next word or tag. "
        "Close any open HTML sections properly. "
        "End with the closing </p> or </div> of the last section. "
        "Return only the continuation HTML, no JSON wrapper."
    )
    try:
        continuation = writer_complete(continuation_prompt, system=system,
                                       model=model, backend=backend).strip()
        if continuation:
            logger.info(f"[truncation] Appended {len(continuation.split())} continuation words")
            return truncated.rstrip() + "\n" + continuation
    except Exception as exc:
        logger.warning(f"[truncation] Completion call failed: {exc}")
    return truncated


def _apply_persona_filter(persona: dict, allowed: Optional[List[str]],
                           content_type: Optional[str], topic_id: int) -> dict:
    """If allowed_personas is set and the selected persona isn't in it, re-pick."""
    if not allowed or persona["name"] in allowed:
        return persona
    pool = [p for p in WRITING_PERSONAS if p["name"] in allowed]
    if not pool:
        return persona
    try:
        from content_strategist import TEMPLATE_PERSONA_AFFINITY, _normalize_pillar
        affinity = TEMPLATE_PERSONA_AFFINITY.get(_normalize_pillar(content_type or ""))
        by_affinity = [p for p in pool if p["name"] == affinity]
        chosen = by_affinity[0] if by_affinity else pool[topic_id % len(pool)]
    except Exception:
        chosen = pool[topic_id % len(pool)]
    logger.info(f"[persona] filtered by allowed_personas → '{chosen['name']}'")
    return chosen


CONTENT_USER_PROMPT_TEMPLATE = """Create a blog post for the following topic:

Title: {title}
Content Pillar: {pillar}
Intent: {intent}
Target Keywords: {keywords}
Special Instructions: {special_instructions}

=== SITE CONTEXT (adapt all examples, tone, scenarios, and CTAs to this niche — mandatory) ===
{site_context}

=== PRODUCT FACTS (use these as ground truth — do NOT invent or contradict) ===
{site_facts}
{strategy_section}
=== BLOG TEMPLATE (recommended structure — adapt sections to the topic and niche, keep mandatory blocks) ===
{template}

=== ADDITIONAL CONTENT GUIDELINES ===
{pillar_hints}

=== INTERNAL LINK OPPORTUNITIES ===
{link_context}

=== OUTPUT FORMAT ===
Return a JSON object with these keys IN THIS ORDER:
- "tldr": 2-3 direct, confident sentences that answer the main question. This will be the snippet AI lifts.
- "meta_title": SEO-optimized page title under 60 characters. It MUST contain the focus_keyword (the primary target keyword) verbatim — if the keyword is long, include its head phrase. Include the year.
- "meta_description": compelling meta description under 160 characters. Include primary keyword and call to action.
- "focus_keyword": the single most important target keyword for this post (2-4 words).
- "slug": URL-friendly slug for the post (lowercase, hyphens, max 60 chars).
- "faq": HTML for an FAQ section with 5-8 questions. Each question uses <h3> tag, answer in <p> tag, wrapped in <div class="faq-item">. Use natural language questions.
- "content": full HTML body following the template structure above. Use proper H2/H3 headings as defined in the template. Use <table> where the template calls for tables, numbered H2 steps for how-to guides. Insert 3–5 internal links from the list above using <a href="URL">anchor text</a> tags placed naturally within sentences. Do NOT include any <h1> tag in the content — the page renders the title as the single H1 separately; the body must start at <h2>. Work the focus_keyword into the first ~100 words of the body verbatim.

Important:
- Use the BLOG TEMPLATE as the recommended structure; adapt sections to the topic where it improves relevance, but always keep the mandatory TL;DR and FAQ blocks
- Do not invent product features. Only mention product names when appropriate
- Use HTML tags for formatting (<h2>, <h3>, <p>, <ul>, <li>, <table>, <strong>, <em>)
- Include the target keywords naturally throughout the content
- Exactly ONE H1 exists on the page and it is the title — never emit an <h1> in the content; the body's top-level headings are all <h2>
- The focus_keyword must appear verbatim in BOTH the meta_title and the first ~100 words of the content
- Internal links MUST use real URLs from the INTERNAL LINK OPPORTUNITIES list above

OUTPUT DISCIPLINE (critical — your output is parsed by a machine):
- Return ONLY the raw JSON object. Start your response with {{ and end it with }}.
- Do NOT wrap the JSON in a markdown code fence (no ```json).
- Do NOT write any preamble, explanation, summary, or self-review commentary before or after the JSON. Anything outside the JSON object breaks parsing and wastes your output budget.
- Keep the article comprehensive but tight — every sentence must earn its place. Do not pad to hit a length; an overlong response gets truncated and lost."""


def _get_mock_content(topic: Dict) -> Dict:
    """Return mock generated content for dry-run mode."""
    title = topic.get("title", "Sample Blog Post")
    pillar = topic.get("pillar", "General")
    
    logger.info(f"[DRY RUN] Generating mock content for: {title}")
    
    # Generate pillar-appropriate mock content
    if pillar == "Comparisons":
        tldr = f"When comparing dating app solutions, {title.lower().replace('best ', '').replace(' in 2026', '')}, Moo Dating Script stands out for its white-label flexibility, built-in monetization features, and rapid deployment timeline. Most alternatives require 6-12 months of development, while Moo Dating Script can launch in under 2 weeks."
        
        content = """<h2>Quick Comparison: Top Dating App Solutions</h2>
<p>Choosing the right dating app solution depends on your budget, timeline, and feature requirements. Here's how the top options compare:</p>

<table>
<thead>
<tr><th>Solution</th><th>Time to Market</th><th>Starting Cost</th><th>Customization</th><th>Best For</th></tr>
</thead>
<tbody>
<tr><td>Moo Dating Script</td><td>1-2 weeks</td><td>$999</td><td>High</td><td>Entrepreneurs wanting quick launch</td></tr>
<tr><td>Custom Development</td><td>6-12 months</td><td>$50,000+</td><td>Full</td><td>Enterprise with unique requirements</td></tr>
<tr><td>White Label Apps</td><td>2-4 weeks</td><td>$2,000-5,000</td><td>Medium</td><td>Agencies managing multiple brands</td></tr>
<tr><td>Open Source Scripts</td><td>1-3 months</td><td>Free + Dev Time</td><td>High</td><td>Technical founders on budget</td></tr>
</tbody>
</table>

<h2>Key Features to Compare</h2>
<h3>Matching Algorithm</h3>
<p>Modern dating apps need sophisticated matching. Moo Dating Script includes location-based matching, preference filtering, and AI-powered suggestions out of the box.</p>

<h3>Monetization Options</h3>
<p>Revenue features should include subscriptions, in-app purchases, and premium features. Most turnkey solutions include basic monetization, but advanced options vary significantly.</p>

<h3>Security and Moderation</h3>
<p>Content moderation, user verification, and reporting systems are essential. Enterprise-grade solutions typically offer better moderation tools.</p>

<h2>Which Solution Is Right for You?</h2>
<p>For most entrepreneurs looking to enter the dating app market, a turnkey solution like Moo Dating Script offers the best balance of cost, speed, and customization. If you have unique requirements or a $100K+ budget, custom development might be worth considering.</p>"""
        
        faq = """<div class="faq-item">
<h3>What is the cheapest way to start a dating app?</h3>
<p>The most affordable approach is using a white-label dating script like Moo Dating Script, which starts at $999 and includes all core features. Custom development typically costs $50,000 or more.</p>
</div>
<div class="faq-item">
<h3>How long does it take to launch a dating app?</h3>
<p>With a turnkey solution, you can launch in 1-2 weeks. Custom development takes 6-12 months depending on complexity and team size.</p>
</div>
<div class="faq-item">
<h3>Can I customize a white-label dating app?</h3>
<p>Yes, most white-label solutions offer customization options for branding, features, and user experience. Moo Dating Script provides full source code access for unlimited customization.</p>
</div>
<div class="faq-item">
<h3>What features should a dating app have?</h3>
<p>Essential features include user profiles, matching algorithm, messaging, push notifications, location services, and payment processing for premium features.</p>
</div>
<div class="faq-item">
<h3>Is it profitable to start a dating app business?</h3>
<p>Yes, the dating app market continues to grow. With proper monetization and marketing, dating apps can achieve 40-60% profit margins through subscriptions and premium features.</p>
</div>"""
        
        meta_description = "Compare top dating app solutions for 2026. See costs, features, and time-to-market for turnkey scripts vs custom development."
        
    elif pillar == "How-To":
        tldr = f"Starting a dating app business requires market research, choosing the right technology stack, and implementing effective monetization. With solutions like Moo Dating Script, you can launch a fully-featured dating app in under 2 weeks for under $1,000."
        
        content = """<h2>Step 1: Research Your Target Market</h2>
<p>Before building anything, identify your niche. Successful dating apps often target specific demographics, interests, or relationship goals. Research competitors and identify gaps in the market.</p>

<h2>Step 2: Choose Your Technology Approach</h2>
<p>You have three main options:</p>
<ul>
<li><strong>Custom Development:</strong> $50,000-150,000, 6-12 months</li>
<li><strong>White-Label Solution:</strong> $1,000-10,000, 1-4 weeks</li>
<li><strong>Open Source:</strong> Free + development time</li>
</ul>

<h2>Step 3: Select Core Features</h2>
<p>Essential dating app features include:</p>
<ul>
<li>User registration and profiles</li>
<li>Matching algorithm</li>
<li>Messaging system</li>
<li>Push notifications</li>
<li>Location-based search</li>
<li>Payment processing</li>
</ul>

<h2>Step 4: Design Your Monetization Strategy</h2>
<p>Common revenue models include freemium subscriptions, premium features, in-app purchases, and advertising. Most successful apps combine multiple revenue streams.</p>

<h2>Step 5: Launch and Market Your App</h2>
<p>Start with a soft launch in a specific geographic area. Use social media marketing, influencer partnerships, and content marketing to build your user base.</p>"""
        
        faq = """<div class="faq-item">
<h3>How much money do I need to start a dating app?</h3>
<p>You can start with as little as $999 using a turnkey solution like Moo Dating Script. Budget an additional $500-2,000 for marketing and initial operations.</p>
</div>
<div class="faq-item">
<h3>Do I need coding skills to start a dating app?</h3>
<p>No, white-label solutions like Moo Dating Script don't require coding skills. However, basic technical knowledge helps with customization and troubleshooting.</p>
</div>
<div class="faq-item">
<h3>How do dating apps make money?</h3>
<p>Dating apps generate revenue through subscriptions, premium features, in-app purchases, and advertising. The most successful apps use a freemium model with paid upgrades.</p>
</div>
<div class="faq-item">
<h3>How long until a dating app becomes profitable?</h3>
<p>With proper marketing and monetization, dating apps can become profitable within 6-12 months. Key factors include user acquisition cost, retention rates, and average revenue per user.</p>
</div>"""
        
        meta_description = "Learn how to start a dating app business in 5 simple steps. Covers technology options, costs, features, and marketing strategies."
    
    else:
        # Generic mock content for other pillars
        tldr = f"{title} is an important consideration for anyone in the dating app market. This guide covers everything you need to know, from basic concepts to advanced implementation strategies."
        
        content = f"""<h2>Understanding {title}</h2>
<p>The dating app industry continues to evolve rapidly. Whether you're a first-time entrepreneur or an established business, understanding these fundamentals is crucial for success.</p>

<h2>Key Considerations</h2>
<h3>Market Analysis</h3>
<p>The global dating app market is projected to reach $10.5 billion by 2026. Understanding market trends and user preferences is essential for positioning your app effectively.</p>

<h3>Technology Stack</h3>
<p>Modern dating apps require robust technology infrastructure including real-time messaging, location services, and secure data storage. Choosing the right technology partner can significantly impact your time-to-market and operational costs.</p>

<h3>User Experience</h3>
<p>User experience design plays a critical role in dating app success. Intuitive interfaces, smooth onboarding, and engaging features drive user retention and satisfaction.</p>

<h2>Best Practices</h2>
<ul>
<li>Focus on a specific niche before expanding</li>
<li>Implement robust security and verification</li>
<li>Design for mobile-first experiences</li>
<li>Plan monetization from the start</li>
<li>Build community features to increase engagement</li>
</ul>

<h2>Getting Started</h2>
<p>The fastest way to enter the market is with a proven solution like Moo Dating Script, which provides all essential features with full customization options.</p>"""
        
        faq = f"""<div class="faq-item">
<h3>What is {title.lower()}?</h3>
<p>It refers to the strategies and considerations involved in building and growing a successful dating application in today's competitive market.</p>
</div>
<div class="faq-item">
<h3>Why is this important for dating app businesses?</h3>
<p>Understanding these concepts helps you make informed decisions about technology, marketing, and business strategy, ultimately leading to better outcomes.</p>
</div>
<div class="faq-item">
<h3>How can I learn more?</h3>
<p>Explore our other resources on dating app development, or contact our team for personalized guidance on your specific situation.</p>
</div>"""
        
        meta_description = f"Learn about {title.lower()} and how it impacts dating app success. Expert insights and practical guidance."
    
    # Derive SEO fields so dry-run output matches the real LLM contract
    keywords = topic.get("target_keywords") or []
    focus_keyword = keywords[0] if keywords else title.lower()
    meta_title = (title[:57] + "...") if len(title) > 60 else title
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")

    return {
        "tldr": tldr,
        "content": content,
        "faq": faq,
        "meta_description": meta_description,
        "meta_title": meta_title,
        "focus_keyword": focus_keyword,
        "slug": slug,
        "writing_persona": get_persona_for_topic(topic.get("id", 0))["name"],
    }


def generate_post_content(topic: Dict, site: Dict, plan_context: Dict) -> Dict:
    """
    Generate blog post content for a topic using LLM.
    
    Args:
        topic: Topic dict from database (with title, pillar, keywords, etc.)
        site: Site settings dict
        plan_context: Global plan settings (pillar_template_hints, etc.)
    
    Returns:
        Dict with keys: tldr, content, faq, meta_description
    
    Raises:
        Exception: If generation fails after retries
    """
    title = topic.get("title", "Untitled")
    pillar = topic.get("pillar", "General")

    # Dry-run mode: return mock content
    if DRY_RUN:
        return _get_mock_content(topic)

    # ── Writing persona (performance-weighted, with rotation fallback) ─────────
    topic_id = topic.get("id", 0)
    site_id = topic.get("site_id") or (site or {}).get("id")
    # Persona is chosen for the article's content type (template if set, else pillar).
    content_type = topic.get("recommended_template") or topic.get("pillar")
    allowed_personas = _load_allowed_personas(site)
    try:
        from content_strategist import select_persona
        persona = (select_persona(site_id, topic_id, content_type=content_type)
                   if site_id else get_persona_for_topic(topic_id, allowed_personas))
    except Exception as exc:
        logger.warning(f"Persona selection fell back to rotation: {exc}")
        persona = get_persona_for_topic(topic_id, allowed_personas)
    persona = _apply_persona_filter(persona, allowed_personas, content_type, topic_id)
    system_prompt = build_system_prompt(persona)
    logger.info(f"Writing persona: '{persona['name']}' (topic {topic_id})")

    # ── Strategy context from GSC/GA4 data (Feature 2) ───────────────────────
    try:
        from content_strategist import get_strategy_context
        strategy_context = get_strategy_context(site.get("id", 0))
    except Exception:
        strategy_context = ""
    strategy_section = f"\n{strategy_context}\n" if strategy_context else ""

    # Load template for this pillar. A per-topic "recommended_template" (set by
    # the planner/LLM) overrides the pillar's default structure.
    template_override = topic.get("recommended_template") or topic.get("template")
    resolved_template = resolve_template_name(pillar, template_override)
    template = load_template(pillar, template_override)
    if template:
        logger.info(f"Loaded template '{resolved_template}' for pillar '{pillar}'"
                    + (f" (override: {template_override})" if template_override else ""))
    else:
        logger.warning(f"No template found for pillar: {pillar}, using default guidelines")
        template = "Standard SEO-optimized article with introduction, H2 sections, and FAQ"

    # Get pillar hints from plan context (additional to template)
    pillar_hints = plan_context.get("default_pillar_template_hints", {}).get(
        pillar,
        "Follow the template structure above"
    )

    # Load site facts (product pricing, features, correct names)
    site_facts = _load_site_facts(site)

    # Load site context (niche, tone, audience, CTA) from YAML
    site_context = _load_site_context(site)

    # Fetch published posts for internal link context
    published_posts = _fetch_published_posts(site)
    link_context = _format_link_context(published_posts)
    if published_posts:
        logger.info(f"Loaded {len(published_posts)} published posts as internal link candidates")
    else:
        logger.info("No published posts available for internal links (site may be new)")

    # Build user prompt
    user_prompt = CONTENT_USER_PROMPT_TEMPLATE.format(
        title=title,
        pillar=pillar,
        intent=topic.get("intent", "informational"),
        keywords=", ".join(topic.get("target_keywords", [])),
        special_instructions=topic.get("special_instructions") or "None",
        site_context=site_context or "No site context configured — use general knowledge.",
        site_facts=site_facts or "No product facts file found — use general knowledge.",
        strategy_section=strategy_section,
        template=template,
        pillar_hints=pillar_hints,
        link_context=link_context or "No existing posts yet — skip internal links for now.",
    )
    
    # Resolve the writer backend/model (site YAML may override the global default).
    backend, model = _load_site_llm(site)
    gen_model = resolve_model(backend, model)
    logger.info(f"Generating via {backend} backend (model: {gen_model})")

    # Retry logic
    last_error = None
    for attempt in range(MAX_RETRIES):
        try:
            logger.info(f"Generating content for: {title} (attempt {attempt + 1}/{MAX_RETRIES})")

            raw_content = writer_complete(
                user_prompt,
                system=system_prompt,
                model=gen_model,
                timeout=900,
                backend=backend,
            ).strip()

            # Try to parse JSON from response
            try:
                result = json.loads(raw_content)
            except json.JSONDecodeError:
                import re
                from json_repair import repair_json
                # Try markdown code block first
                json_match = re.search(r'```(?:json)?\s*([\s\S]+?)\s*```', raw_content)
                candidate = json_match.group(1) if json_match else raw_content
                # Find outermost JSON object
                start = candidate.find('{')
                if start == -1:
                    raise ValueError("Could not extract JSON from LLM response")
                end = candidate.rfind('}') + 1
                # If closing brace not found, JSON was truncated — try repair anyway
                candidate = candidate[start:end] if end > 0 else candidate[start:]
                # Repair and parse
                repaired = repair_json(candidate)
                result = json.loads(repaired)
            
            # Validate required keys — tldr is optional, fallback to meta_description
            if "tldr" not in result:
                result["tldr"] = result.get("meta_description", "")
            required_keys = ["meta_title", "meta_description", "content", "faq"]
            for key in required_keys:
                if key not in result:
                    raise ValueError(f"LLM response missing required key: {key}")

            # Tag with persona so scheduler can persist it
            result["writing_persona"] = persona["name"]

            # Detect and repair truncated content (content is the last JSON key,
            # so json_repair silently closes the object when the response is cut off).
            content_body = result.get("content", "")
            if _is_content_truncated(content_body):
                word_count = len(content_body.split())
                logger.warning(
                    f"[truncation] Content appears cut off at {word_count} words "
                    f"— attempting completion call"
                )
                result["content"] = _complete_content(
                    content_body, title, system_prompt, gen_model, backend=backend
                )

            # Defensive: the page renders the title as the only H1. Strip any
            # <h1> the model slipped into the body so we never ship a second H1.
            result["content"] = _strip_body_h1(result.get("content", ""))

            logger.info(f"Successfully generated content for: {title}")
            return result
            
        except Exception as e:
            last_error = e
            logger.warning(f"Content generation attempt {attempt + 1} failed: {e}")
            
            if attempt < MAX_RETRIES - 1:
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                logger.info(f"Retrying in {delay} seconds...")
                time.sleep(delay)
    
    # All retries failed
    logger.error(f"Content generation failed after {MAX_RETRIES} attempts: {last_error}")
    raise last_error
