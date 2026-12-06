"""
rule_scanner.py
Deterministic rule-based keyword, HTTP status, requested-phrase,
product/deal filtering, and YouTube video filtering/ranking.
"""

import re
from typing import Any, Dict, List, Optional

DEFAULT_ERROR_PATTERNS: List[str] = [
    "out of memory",
    "oom",
    "internal server error",
    "unhandled exception",
    "runtimeerror",
    "traceback",
    "connection refused",
    "validation error",
    "invalid number",
    "out of range",
    "404",
    "500",
    "502",
    "503",
    "fatal error",
    "critical error",
]

NEGATED_ERROR_PHRASES: List[str] = [
    "zero errors detected",
    "zero error detected",
    "no error detected",
    "no errors detected",
    "no error found",
    "no errors found",
    "no error",
    "no errors",
    "0 errors",
    "0 error",
]


def extract_requested_phrases(user_query: str) -> List[str]:
    """Pull quoted phrases or common error terms mentioned in the user prompt."""
    quoted = re.findall(r'"([^"]+)"|\'([^\']+)\'', user_query)
    phrases: List[str] = []
    for q1, q2 in quoted:
        val = (q1 or q2).strip()
        if val and val.lower() not in {p.lower() for p in phrases}:
            phrases.append(val)

    if "out of memory" in user_query.lower() and not any(
        p.lower() == "out of memory" for p in phrases
    ):
        phrases.append("Out of memory")

    return phrases


def _strip_negated_phrases(text: str) -> str:
    """Remove negated error statements (like 'Zero errors detected') before generic checks."""
    cleaned = text
    for neg in NEGATED_ERROR_PHRASES:
        cleaned = re.sub(rf"\b{re.escape(neg)}\b", " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def scan_page_rules(
    extracted_text: str,
    http_status: Optional[int],
    user_query: str,
    custom_patterns: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run deterministic substring and status rules against rendered page text."""
    text = extracted_text or ""
    lower_text = text.lower()
    non_negated_text = _strip_negated_phrases(text)
    lower_non_negated = non_negated_text.lower()

    patterns = custom_patterns if custom_patterns is not None else DEFAULT_ERROR_PATTERNS
    has_negated_phrase = any(neg in lower_text for neg in NEGATED_ERROR_PHRASES)

    matched_rules: List[str] = []
    for pat in patterns:
        p_clean = pat.strip()
        if not p_clean:
            continue
        if p_clean.isdigit():
            if re.search(rf"\b{re.escape(p_clean)}\b", non_negated_text):
                matched_rules.append(p_clean)
        else:
            if p_clean.lower() in lower_non_negated:
                matched_rules.append(p_clean)

    requested_phrases = extract_requested_phrases(user_query)
    phrase_matches: Dict[str, bool] = {
        phrase: (phrase.lower() in lower_text) for phrase in requested_phrases
    }

    http_error = http_status is not None and http_status >= 400
    has_error = bool(matched_rules) or http_error

    if requested_phrases:
        regression_passed = all(phrase_matches.values())
    else:
        regression_passed = not has_error

    return {
        "has_error": has_error,
        "http_error": http_error,
        "http_status": http_status,
        "matched_rules": matched_rules,
        "requested_phrases": phrase_matches,
        "has_negated_phrase": has_negated_phrase,
        "regression_passed": regression_passed,
    }


def format_rule_scan_summary(scan: Dict[str, Any]) -> str:
    """Format scan results into a concise string for prompts and logs."""
    rules = ", ".join(scan.get("matched_rules") or []) or "None"
    phrases = scan.get("requested_phrases") or {}
    phrase_str = (
        ", ".join(f'"{k}" -> {"FOUND" if v else "NOT FOUND"}' for k, v in phrases.items())
        if phrases
        else "None specified"
    )
    negated = "Yes" if scan.get("has_negated_phrase") else "No"
    return (
        f"HTTP Status: {scan.get('http_status') if scan.get('http_status') is not None else 'N/A'} | "
        f"Any Error Detected: {scan.get('has_error')} | "
        f"Matched Error Rules: {rules} | "
        f"Negated Error Phrase Present: {negated} | "
        f"Requested Phrases: {phrase_str} | "
        f"Rule Check Passed: {scan.get('regression_passed')}"
    )


def extract_capacity_tb(text: str) -> Optional[float]:
    """Extract storage capacity normalized to TB (e.g., '20TB' -> 20.0, '512GB' -> 0.5)."""
    if not text:
        return None
    tb_match = re.search(r"(\d+(?:\.\d+)?)\s*TB\b", text, flags=re.IGNORECASE)
    if tb_match:
        return float(tb_match.group(1))
    gb_match = re.search(r"(\d+(?:\.\d+)?)\s*GB\b", text, flags=re.IGNORECASE)
    if gb_match:
        return round(float(gb_match.group(1)) / 1000.0, 3)
    return None


def parse_deal_criteria(user_query: str) -> Dict[str, Any]:
    """Parse capacity, discount percentage, and deal badge criteria from user prompt."""
    q = user_query or ""
    q_lower = q.lower()

    min_capacity_tb: Optional[float] = None
    cap_match = re.search(
        r"(?:at least|more than|over|>=|>|\b)(\d+(?:\.\d+)?)\s*TB(?:\s*(?:or more|\+|and above))?",
        q,
        flags=re.IGNORECASE,
    )
    if cap_match and ("tb" in q_lower):
        min_capacity_tb = float(cap_match.group(1))

    min_discount_pct: Optional[float] = None
    disc_match = re.search(
        r"(?:more than|over|above|at least|>=|>)?\s*(\d{1,2}(?:\.\d+)?)\s*%\s*off",
        q,
        flags=re.IGNORECASE,
    )
    if disc_match:
        min_discount_pct = float(disc_match.group(1))

    deal_badge_filter: Optional[str] = None
    if "black friday" in q_lower:
        deal_badge_filter = "Black Friday Deal"
    elif "limited time deal" in q_lower:
        deal_badge_filter = "Limited time deal"
    elif "lightning deal" in q_lower:
        deal_badge_filter = "Lightning deal"

    return {
        "min_capacity_tb": min_capacity_tb,
        "min_discount_pct": min_discount_pct,
        "deal_badge": deal_badge_filter,
    }


def filter_product_cards(
    products: List[Dict[str, Any]],
    user_query: str,
) -> Dict[str, Any]:
    """Deterministically filter extracted product cards against parsed deal criteria."""
    criteria = parse_deal_criteria(user_query)
    min_cap = criteria["min_capacity_tb"]
    min_disc = criteria["min_discount_pct"]
    required_badge = criteria["deal_badge"]

    matches: List[Dict[str, Any]] = []
    for item in products:
        title = item.get("title") or ""
        snippet = item.get("snippet") or ""
        badge = item.get("deal_badge") or ""
        discount = item.get("discount_percent")

        capacity_tb = extract_capacity_tb(title)
        if capacity_tb is None:
            capacity_tb = extract_capacity_tb(snippet)

        if min_cap is not None:
            if capacity_tb is None or capacity_tb < min_cap:
                continue

        if required_badge:
            badge_present = (
                required_badge.lower() in badge.lower()
                or required_badge.lower() in snippet.lower()
            )
            if not badge_present:
                continue

        if min_disc is not None:
            if discount is None or discount < min_disc:
                continue

        enriched = dict(item)
        enriched["capacity_tb"] = capacity_tb
        matches.append(enriched)

    return {
        "criteria": criteria,
        "total_scanned": len(products),
        "total_matched": len(matches),
        "matches": matches,
    }


def _parse_relative_days(published_text: str) -> Optional[float]:
    """Convert 'X days/weeks/months/years ago' or compact '14h ago' / '2d ago' into approximate days."""
    if not published_text:
        return None
    m = re.search(
        r"(\d+)\s*(secs?|sec|seconds?|mins?|min|minutes?|hrs?|hr|hours?|days?|d|weeks?|w|months?|mo|years?|y)\s+ago",
        published_text,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("sec", "secs", "second", "seconds"):
        return val / 86400.0
    if unit in ("min", "mins", "minute", "minutes"):
        return val / 1440.0
    if unit in ("hr", "hrs", "h", "hour", "hours"):
        return val / 24.0
    if unit in ("d", "day", "days"):
        return val
    if unit in ("w", "week", "weeks"):
        return val * 7.0
    if unit in ("mo", "month", "months"):
        return val * 30.4375
    if unit in ("y", "year", "years"):
        return val * 365.25
    return val


def _parse_views_count(views_text: str) -> int:
    """Parse view count strings like '12.4K views' or '1.2M views' into an integer."""
    if not views_text:
        return 0
    m = re.search(r"([\d,]+(?:\.\d+)?)\s*([KMB])?", views_text, flags=re.IGNORECASE)
    if not m:
        return 0
    num = float(m.group(1).replace(",", ""))
    suffix = (m.group(2) or "").upper()
    scale = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return int(num * scale.get(suffix, 1))


def parse_youtube_criteria(user_query: str) -> Dict[str, Any]:
    """Parse recency window (in days), topic keyword, and top-N limit from user prompt."""
    q = user_query or ""
    q_lower = q.lower()

    max_age_days: Optional[float] = None
    recency_label: Optional[str] = None
    rel_match = re.search(
        r"(?:published\s+in\s+(?:the\s+)?last|within\s+(?:the\s+)?last|last|past)\s+(\d+)\s+(day|week|month|year)s?\b",
        q,
        flags=re.IGNORECASE,
    )
    if rel_match:
        count = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        unit_days = {"day": 1.0, "week": 7.0, "month": 30.4375, "year": 365.25}
        max_age_days = count * unit_days.get(unit, 30.4375)
        recency_label = f"last {count} {unit}{'s' if count != 1 else ''}"
    elif "last year" in q_lower or "past year" in q_lower:
        max_age_days = 365.25
        recency_label = "last year"

    topic_keyword: Optional[str] = None
    related_match = re.search(
        r"(?:related\s+to|about|matching|topic\s*[:=]?)\s*[\"']?([a-z0-9\s\-+#]+?)[\"']?(?:,|\.|with\b|published\b|in\s+the\b|$)",
        q,
        flags=re.IGNORECASE,
    )
    if related_match:
        cand = related_match.group(1).strip()
        if cand and cand.lower() not in {"youtube", "channel", "videos", "the channel"}:
            topic_keyword = cand
    elif re.search(r"\bai\b", q_lower):
        topic_keyword = "AI"

    top_n: int = 3
    top_match = re.search(
        r"(?:top|most\s+popular|popular|first)\s+(\d+)\s+videos?",
        q,
        flags=re.IGNORECASE,
    )
    if top_match:
        top_n = max(1, int(top_match.group(1)))

    return {
        "max_age_days": max_age_days,
        "recency_label": recency_label,
        "topic_keyword": topic_keyword,
        "top_n": top_n,
    }


def filter_and_rank_youtube_videos(
    videos: List[Dict[str, Any]],
    user_query: str,
) -> Dict[str, Any]:
    """Filter YouTube videos by recency and topic, then rank by popularity and take top N."""
    criteria = parse_youtube_criteria(user_query)
    max_age_days = criteria["max_age_days"]
    topic_kw = criteria["topic_keyword"]
    top_n = criteria["top_n"]

    filtered: List[Dict[str, Any]] = []
    for vid in videos:
        title = vid.get("title") or ""
        pub_text = vid.get("published_text") or ""
        views_text = vid.get("views_text") or ""

        age_days = _parse_relative_days(pub_text)
        if max_age_days is not None and age_days is not None and age_days > max_age_days:
            continue

        if topic_kw:
            kw_clean = topic_kw.strip().lower()
            if kw_clean == "ai":
                if not re.search(
                    r"\bai\b|artificial\s+intelligence|agent|llm|generative",
                    title,
                    flags=re.IGNORECASE,
                ):
                    continue
            else:
                if kw_clean not in title.lower():
                    continue

        enriched = dict(vid)
        enriched["views_numeric"] = _parse_views_count(views_text)
        enriched["age_days"] = age_days
        filtered.append(enriched)

    ranked = sorted(filtered, key=lambda x: x.get("views_numeric", 0), reverse=True)
    selected = ranked[:top_n]

    return {
        "criteria": criteria,
        "total_scanned": len(videos),
        "total_matched": len(filtered),
        "selected_videos": selected,
    }
