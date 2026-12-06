"""
agents.py
LangGraph Multi-Agent Workflow for Youtube-Channel-Inspection-Agent,
Black Friday Shopping Deal Extraction, and Local UI Error Checking:
- Router (gemma2): Classifies GENERAL_HELP vs INSPECT_UI vs EXTRACT_DEALS vs INSPECT_YOUTUBE
- Inspector (gemma4 + LocalBrowserAgent): Runs Playwright inspection, product search, or YouTube channel scan
- Rule Scanner (rule_scanner.py): Deterministic error/status rules, deal filters, or YouTube video filters
- Verifier (gemma4): Formats verified UI status, deal cards, or YouTube channel + video results
"""

import json
import logging
import re
from typing import Any, Dict, List, TypedDict

import ollama
from langgraph.graph import END, StateGraph

from browser_agent import LocalBrowserAgent
from database import ErrorCheckDatabase
from rule_scanner import (
    filter_and_rank_youtube_videos,
    filter_product_cards,
    format_rule_scan_summary,
    scan_page_rules,
)

logger = logging.getLogger("YoutubeChannelInspectionAgent")

AGENT_NAME = "Youtube-Channel-Inspection-Agent"
ROUTER_MODEL = "gemma2"
WORKER_MODEL = "gemma4"
DEFAULT_DEMO_URL = "http://localhost:5001/"
DEFAULT_ECOMMERCE_URL = "https://www.amazon.com"


def _clean_url(raw_url: str) -> str:
    return raw_url.strip().strip("`\"'.,);]>")


def _extract_youtube_url(text: str) -> str | None:
    """Extract a YouTube channel/video URL or convert a @handle mention into a channel URL."""
    url_match = re.search(
        r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s\"'`<>)\]]+",
        text,
        flags=re.IGNORECASE,
    )
    if url_match:
        return _clean_url(url_match.group(0))

    handle_match = re.search(r"@([A-Za-z0-9_.-]+)", text)
    if handle_match:
        return f"https://www.youtube.com/@{handle_match.group(1)}"

    return None


def _extract_search_query(user_query: str) -> str | None:
    """Extract explicit quoted search query or 'search for <term>' phrase."""
    quoted = re.findall(r'"([^"]+)"|\'([^\']+)\'', user_query)
    for q1, q2 in quoted:
        val = (q1 or q2).strip()
        if val and not val.lower().startswith("http"):
            return val

    m = re.search(
        r"(?:search\s+(?:for|amazon\s+for)|find|look\s+up)\s+([a-z0-9\s\-+]+?)(?:,|\.|with\b|that\b|more\s+than\b|at\s+least\b|$)",
        user_query,
        flags=re.IGNORECASE,
    )
    if m:
        candidate = m.group(1).strip()
        if candidate and "amazon.com" not in candidate.lower():
            return candidate
    return None


class ErrorCheckState(TypedDict):
    user_query: str
    route: str
    inspection_plan: Dict[str, Any]
    inspection_result: Dict[str, Any]
    rule_scan: Dict[str, Any]
    deal_filter_result: Dict[str, Any]
    youtube_filter_result: Dict[str, Any]
    verification_notes: str
    final_response: str


class LocalErrorCheckMultiAgent:
    def __init__(self, db: ErrorCheckDatabase, headless: bool | None = None) -> None:
        self.db = db
        self.browser = LocalBrowserAgent(headless=headless)
        self.graph = self._build_graph()

    def _chat(self, model: str, system_prompt: str, user_prompt: str) -> str:
        res = ollama.chat(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            options={"temperature": 0.1},
        )
        return res["message"]["content"].strip()

    def _build_graph(self) -> Any:
        workflow = StateGraph(ErrorCheckState)

        workflow.add_node("router", self.node_router)
        workflow.add_node("inspector", self.node_inspector)
        workflow.add_node("rule_scanner", self.node_rule_scanner)
        workflow.add_node("verifier", self.node_verifier)

        workflow.set_entry_point("router")
        workflow.add_conditional_edges(
            "router",
            lambda s: s["route"],
            {
                "INSPECT_UI": "inspector",
                "EXTRACT_DEALS": "inspector",
                "INSPECT_YOUTUBE": "inspector",
                "GENERAL_HELP": "verifier",
            },
        )
        workflow.add_edge("inspector", "rule_scanner")
        workflow.add_edge("rule_scanner", "verifier")
        workflow.add_edge("verifier", END)

        return workflow.compile()

    def node_router(self, state: ErrorCheckState) -> Dict[str, Any]:
        q = state["user_query"]
        q_lower = q.lower()

        youtube_signals = [
            "youtube.com",
            "youtu.be",
            "youtube channel",
            "channel details",
            "published in the last",
            "most popular",
            "thumbnail",
        ]
        if any(sig in q_lower for sig in youtube_signals) or re.search(r"@[A-Za-z0-9_.-]+", q):
            route = "INSPECT_YOUTUBE"
            logger.info(f"[ROUTER - {ROUTER_MODEL}] -> {route}")
            return {"route": route}

        deal_signals = [
            "black friday",
            "% off",
            "discount",
            "deal",
            "hard drive",
            "tb",
            "price",
            "amazon.com",
            "product",
            "scrollable",
        ]
        error_signals = [
            "error",
            "500",
            "404",
            "oom",
            "out of memory",
            "health",
            "status",
            "validation",
            "localhost:5001",
        ]

        if any(sig in q_lower for sig in deal_signals) and not any(
            err in q_lower for err in error_signals
        ):
            route = "EXTRACT_DEALS"
            logger.info(f"[ROUTER - {ROUTER_MODEL}] -> {route}")
            return {"route": route}

        prompt = (
            "Classify the request into EXACTLY ONE label:\n"
            "- INSPECT_YOUTUBE: Inspecting a YouTube channel, its creation date, total videos, or videos list.\n"
            "- EXTRACT_DEALS: Searching or filtering products, prices, discounts, or deals on a shopping site.\n"
            "- INSPECT_UI: Checking a webpage, URL, localhost app, form, or screen for errors or health status.\n"
            "- GENERAL_HELP: General question not requiring opening a browser.\n"
            "Return ONLY the label."
        )
        raw = self._chat(ROUTER_MODEL, prompt, q).upper()

        if "GENERAL_HELP" in raw and "http" not in q_lower and "localhost" not in q_lower:
            route = "GENERAL_HELP"
        elif "INSPECT_YOUTUBE" in raw:
            route = "INSPECT_YOUTUBE"
        elif "EXTRACT_DEALS" in raw:
            route = "EXTRACT_DEALS"
        else:
            route = "INSPECT_UI"

        logger.info(f"[ROUTER - {ROUTER_MODEL}] -> {route}")
        return {"route": route}

    def node_inspector(self, state: ErrorCheckState) -> Dict[str, Any]:
        route = state["route"]
        is_deal_mode = route == "EXTRACT_DEALS"
        is_yt_mode = route == "INSPECT_YOUTUBE"
        logger.info(f"[INSPECTOR - {WORKER_MODEL}] Running mode={route}...")

        cleaned_query = state["user_query"].strip()
        if (
            len(cleaned_query) >= 2
            and cleaned_query[0] == cleaned_query[-1]
            and cleaned_query[0] in ('"', "'", "`")
        ):
            cleaned_query = cleaned_query[1:-1].strip()

        if is_yt_mode:
            yt_url = _extract_youtube_url(cleaned_query) or "https://www.youtube.com"
            plan: Dict[str, Any] = {
                "url": yt_url,
                "search_query": None,
                "field_actions": [],
                "submit_selector": None,
            }
            logger.info(f"[INSPECTOR] Plan: {json.dumps(plan)}")
            result = self.browser.inspect_page(
                url=plan["url"],
                extract_youtube_channel=True,
            )
            return {"inspection_plan": plan, "inspection_result": result}

        default_url = DEFAULT_ECOMMERCE_URL if is_deal_mode else DEFAULT_DEMO_URL
        plan = {
            "url": default_url,
            "search_query": _extract_search_query(cleaned_query) if is_deal_mode else None,
            "field_actions": [],
            "submit_selector": None,
        }

        if not is_deal_mode:
            plan_prompt = (
                "Convert the user request into a JSON inspection plan:\n"
                '{"url": "http://localhost:5001/", '
                '"field_actions": [{"selector": "#id", "value": "val"}] or [], '
                '"submit_selector": null or "#btn_id"}\n'
                "Rules:\n"
                "- Use the exact URL mentioned by the user (without backticks or quotes), or default to http://localhost:5001/.\n"
                "- Only include field_actions and submit_selector if the prompt asks to fill or submit a form.\n"
                "Return ONLY valid JSON."
            )
            raw_plan = self._chat(WORKER_MODEL, plan_prompt, cleaned_query)
            match = re.search(r"\{.*\}", raw_plan, re.DOTALL)
            if match:
                try:
                    parsed = json.loads(match.group(0))
                    if isinstance(parsed, dict):
                        if isinstance(parsed.get("url"), str) and parsed["url"].strip():
                            cleaned_parsed_url = _clean_url(parsed["url"])
                            if cleaned_parsed_url:
                                plan["url"] = cleaned_parsed_url
                        if isinstance(parsed.get("field_actions"), list):
                            plan["field_actions"] = [
                                {
                                    "selector": str(item.get("selector", "")).strip(),
                                    "value": ""
                                    if item.get("value") is None
                                    else str(item.get("value")),
                                }
                                for item in parsed["field_actions"]
                                if isinstance(item, dict)
                                and str(item.get("selector", "")).strip()
                            ]
                        if (
                            isinstance(parsed.get("submit_selector"), str)
                            and parsed["submit_selector"].strip()
                        ):
                            plan["submit_selector"] = parsed["submit_selector"].strip()
                except json.JSONDecodeError as exc:
                    logger.warning(f"[INSPECTOR] JSON parse warning: {exc} | raw={raw_plan!r}")

        url_match = re.search(r"https?://[^\s\"'`]+", cleaned_query)
        if url_match:
            cleaned_explicit_url = _clean_url(url_match.group(0))
            if cleaned_explicit_url:
                plan["url"] = cleaned_explicit_url

        logger.info(f"[INSPECTOR] Plan: {json.dumps(plan)}")
        result = self.browser.inspect_page(
            url=plan["url"],
            field_actions=plan["field_actions"],
            submit_selector=plan["submit_selector"],
            search_query=plan["search_query"],
            extract_products=is_deal_mode,
        )
        return {"inspection_plan": plan, "inspection_result": result}

    def node_rule_scanner(self, state: ErrorCheckState) -> Dict[str, Any]:
        res = state.get("inspection_result") or {}
        if state["route"] == "INSPECT_YOUTUBE":
            logger.info("[RULE SCANNER] Filtering & ranking extracted YouTube videos...")
            yt_res = filter_and_rank_youtube_videos(res.get("videos") or [], state["user_query"])
            logger.info(
                f"[RULE SCANNER] Scanned {yt_res['total_scanned']} videos -> "
                f"{yt_res['total_matched']} matched -> "
                f"{len(yt_res['selected_videos'])} selected."
            )
            return {"youtube_filter_result": yt_res, "rule_scan": {}, "deal_filter_result": {}}

        if state["route"] == "EXTRACT_DEALS":
            logger.info("[RULE SCANNER] Filtering extracted product cards...")
            deal_res = filter_product_cards(res.get("products") or [], state["user_query"])
            logger.info(
                f"[RULE SCANNER] Scanned {deal_res['total_scanned']} cards -> "
                f"{deal_res['total_matched']} matched."
            )
            return {"deal_filter_result": deal_res, "rule_scan": {}, "youtube_filter_result": {}}

        logger.info("[RULE SCANNER] Running deterministic substring & HTTP status checks...")
        scan = scan_page_rules(
            extracted_text=res.get("extracted_text", ""),
            http_status=res.get("http_status"),
            user_query=state["user_query"],
        )
        logger.info(f"[RULE SCANNER] {format_rule_scan_summary(scan)}")
        return {"rule_scan": scan, "deal_filter_result": {}, "youtube_filter_result": {}}

    def _format_deals_response(
        self,
        res: Dict[str, Any],
        deal_res: Dict[str, Any],
        llm_notes: str,
    ) -> str:
        """Render clean Markdown product cards with inline full-color product images."""
        criteria = deal_res.get("criteria") or {}
        total_scanned = deal_res.get("total_scanned", 0)
        total_matched = deal_res.get("total_matched", 0)
        matches: List[Dict[str, Any]] = deal_res.get("matches") or []

        filter_bits = []
        if criteria.get("deal_badge"):
            filter_bits.append(f"Deal: **{criteria['deal_badge']}**")
        if criteria.get("min_capacity_tb") is not None:
            filter_bits.append(f"Capacity: **>= {criteria['min_capacity_tb']}TB**")
        if criteria.get("min_discount_pct") is not None:
            filter_bits.append(f"Discount: **>= {criteria['min_discount_pct']}% off**")
        filter_summary = " | ".join(filter_bits) if filter_bits else "All extracted items"

        lines: List[str] = [
            f"### {AGENT_NAME}",
            f"**Scanned:** {total_scanned} items | **Matched:** {total_matched} items | **Filters:** {filter_summary}",
            f"**Source:** {res.get('final_url') or res.get('url') or 'N/A'}",
        ]
        if llm_notes:
            lines.append(f"\n> {llm_notes.strip()}")

        if not matches:
            lines.append("\nNo products matched all requested filters on the loaded page.")
            return "\n".join(lines)

        for idx, item in enumerate(matches, start=1):
            title = (item.get("title") or "Untitled Product").strip()
            price_val = item.get("price")
            list_val = item.get("list_price")
            disc_val = item.get("discount_percent")
            badge = item.get("deal_badge") or "N/A"
            cap_val = item.get("capacity_tb")
            img_url = (item.get("image_url") or "").strip()
            prod_url = (item.get("product_url") or "").strip()

            price_str = f"${price_val:,.2f}" if isinstance(price_val, (int, float)) else "N/A"
            list_str = f"${list_val:,.2f}" if isinstance(list_val, (int, float)) else "N/A"
            disc_str = f"{disc_val}%" if isinstance(disc_val, (int, float)) else "N/A"
            cap_str = f"{cap_val}TB" if isinstance(cap_val, (int, float)) else "N/A"

            title_md = f"[{title}]({prod_url})" if prod_url else f"**{title}**"
            lines.append(f"\n---\n**{idx}. {title_md}**")
            lines.append(
                f"- **Price:** {price_str} | **List Price:** {list_str} | **Discount:** {disc_str}"
            )
            lines.append(f"- **Deal Badge:** {badge} | **Capacity:** {cap_str}")
            if img_url:
                lines.append(f"\n![{title}]({img_url})")

        return "\n".join(lines)

    def _format_youtube_response(
        self,
        res: Dict[str, Any],
        yt_res: Dict[str, Any],
        llm_notes: str,
    ) -> str:
        """Format YouTube channel metadata and selected videos with title links & thumbnails."""
        info = res.get("channel_info") or {}
        criteria = yt_res.get("criteria") or {}
        selected: List[Dict[str, Any]] = yt_res.get("selected_videos") or []

        channel_name = info.get("channel_name") or res.get("title") or "Unknown Channel"
        handle = info.get("handle") or "N/A"
        joined = info.get("joined_date") or "N/A"
        total_videos = info.get("total_videos") or "N/A"
        subscribers = info.get("subscribers") or "N/A"
        total_views = info.get("total_views") or "N/A"
        description = info.get("description") or ""

        lines: List[str] = [
            f"### {AGENT_NAME} — {channel_name}",
            f"- **Handle:** {handle}",
            f"- **Created / Joined:** {joined}",
            f"- **Total Videos:** {total_videos}",
            f"- **Subscribers:** {subscribers} | **Channel Views:** {total_views}",
            f"- **Channel URL:** {res.get('final_url') or res.get('url') or 'N/A'}",
        ]
        if description:
            lines.append(f"- **Description:** {description}")

        filter_bits = []
        if criteria.get("recency_label"):
            filter_bits.append(f"Recency: **{criteria['recency_label']}**")
        if criteria.get("topic_keyword"):
            filter_bits.append(f"Topic: **{criteria['topic_keyword']}**")
        filter_bits.append(f"Top: **{criteria.get('top_n', 3)}**")
        lines.append(
            f"- **Scanned Videos:** {yt_res.get('total_scanned', 0)} | "
            f"**Matched:** {yt_res.get('total_matched', 0)} | "
            f"**Criteria:** {' | '.join(filter_bits)}"
        )

        if llm_notes:
            lines.append(f"\n> {llm_notes.strip()}")

        if not selected:
            lines.append("\nno videos")
            return "\n".join(lines)

        for idx, vid in enumerate(selected, start=1):
            title = (vid.get("title") or "Untitled Video").strip()
            watch_url = (vid.get("url") or "").strip()
            thumb_url = (vid.get("thumbnail_url") or "").strip()
            pub_txt = vid.get("published_text") or "N/A"
            views_txt = vid.get("views_text") or "N/A"

            title_link = f"[{title}]({watch_url})" if watch_url else f"**{title}**"
            lines.append(f"\n---\n**{idx}. {title_link}**")
            lines.append(f"- **Published:** {pub_txt} | **Views:** {views_txt}")
            if thumb_url:
                lines.append(f"\n![{title}]({thumb_url})")

        return "\n".join(lines)

    def node_verifier(self, state: ErrorCheckState) -> Dict[str, Any]:
        logger.info(f"[VERIFIER - {WORKER_MODEL}] Finalizing response & saving to SQLite...")
        res = state.get("inspection_result") or {}
        scan = state.get("rule_scan") or {}
        deal_res = state.get("deal_filter_result") or {}
        yt_res = state.get("youtube_filter_result") or {}
        extracted = res.get("extracted_text", "")
        http_status = res.get("http_status")
        browser_err = res.get("error")
        bot_challenge = res.get("bot_challenge")

        if state["route"] == "INSPECT_YOUTUBE":
            if bot_challenge:
                answer = (
                    f"### {AGENT_NAME}\n"
                    f"**Verification Notice:** {bot_challenge}\n\n"
                    f"no videos"
                )
            elif browser_err:
                answer = f"### {AGENT_NAME}\n**Browser Error:** {browser_err}\n\nno videos"
            else:
                selected = yt_res.get("selected_videos") or []
                compact_vids = [
                    {
                        "title": v.get("title"),
                        "published_text": v.get("published_text"),
                        "views_text": v.get("views_text"),
                    }
                    for v in selected
                ]
                notes_prompt = (
                    "Write a concise 1-2 sentence summary strictly grounded in the JSON data below. "
                    "Do NOT invent titles, dates, counts, or URLs. If no videos are listed, state that no matching videos were found."
                )
                llm_notes = self._chat(
                    WORKER_MODEL,
                    notes_prompt,
                    f"User Query: {state['user_query']}\nChannel Info: {json.dumps(res.get('channel_info') or {})}\nSelected Videos: {json.dumps(compact_vids)}",
                )
                answer = self._format_youtube_response(res, yt_res, llm_notes)

            notes = (
                f"Route={state['route']} | HTTP={http_status} | "
                f"VideosScanned={yt_res.get('total_scanned', 0)} | "
                f"Selected={len(yt_res.get('selected_videos') or [])} | Err={browser_err or bot_challenge or 'None'}"
            )
            self.db.save_run(
                query=state["user_query"],
                target_url=res.get("final_url") or res.get("url") or "",
                page_title=res.get("title") or "",
                http_status=http_status,
                extracted_text=json.dumps(yt_res.get("selected_videos") or [])[:2000],
                verification_notes=notes,
                status="FAILED" if (browser_err or bot_challenge) else "COMPLETED",
            )
            return {"verification_notes": notes, "final_response": answer}

        if state["route"] == "EXTRACT_DEALS":
            if bot_challenge:
                answer = (
                    f"### {AGENT_NAME}\n"
                    f"**Verification Notice:** {bot_challenge} "
                    f"Please complete the browser check in Chromium if needed and retry."
                )
            elif browser_err:
                answer = f"### {AGENT_NAME}\n**Browser Error:** {browser_err}"
            else:
                matches = deal_res.get("matches") or []
                compact_matches = [
                    {
                        "title": m.get("title"),
                        "price": m.get("price"),
                        "list_price": m.get("list_price"),
                        "discount_percent": m.get("discount_percent"),
                        "deal_badge": m.get("deal_badge"),
                        "capacity_tb": m.get("capacity_tb"),
                    }
                    for m in matches[:15]
                ]
                notes_prompt = (
                    "Write a concise 1-2 sentence summary strictly grounded in the JSON data below. "
                    "Do NOT invent products, prices, or percentages."
                )
                llm_notes = self._chat(
                    WORKER_MODEL,
                    notes_prompt,
                    f"User Query: {state['user_query']}\nMatched Items JSON: {json.dumps(compact_matches)}",
                )
                answer = self._format_deals_response(res, deal_res, llm_notes)

            notes = (
                f"Route={state['route']} | HTTP={http_status} | "
                f"Scanned={deal_res.get('total_scanned', 0)} | "
                f"Matched={deal_res.get('total_matched', 0)} | Err={browser_err or bot_challenge or 'None'}"
            )
            self.db.save_run(
                query=state["user_query"],
                target_url=res.get("final_url") or res.get("url") or "",
                page_title=res.get("title") or "",
                http_status=http_status,
                extracted_text=json.dumps(deal_res.get("matches") or [])[:2000],
                verification_notes=notes,
                status="FAILED" if (browser_err or bot_challenge) else "COMPLETED",
            )
            return {"verification_notes": notes, "final_response": answer}

        rule_summary = format_rule_scan_summary(scan) if scan else "N/A"
        system_prompt = (
            "You are a UI error verification agent. Combine the deterministic rule scan "
            "with the visible page text and HTTP status. Treat phrases like 'Zero errors detected' "
            "or 'no errors' as healthy status—not as errors—unless an actual error message or "
            "HTTP >= 400 is present. Clearly state:\n"
            "1. Whether errors are present on screen (and quote any actual error messages found, or state 'No error').\n"
            "2. Exact status of any requested phrases (such as 'Out of memory').\n"
            "3. Whether the page is healthy or errored."
        )
        user_payload = (
            f"User Request: {state['user_query']}\n"
            f"Deterministic Rule Scan: {rule_summary}\n"
            f"Target URL: {res.get('final_url') or res.get('url') or 'N/A'}\n"
            f"Page Title: {res.get('title') or 'N/A'}\n"
            f"HTTP Status: {http_status if http_status is not None else 'N/A'}\n"
            f"Browser Error: {browser_err or 'None'}\n"
            f"Visible Screen Text:\n{extracted[:3500] if extracted else 'No text extracted.'}"
        )

        answer = self._chat(WORKER_MODEL, system_prompt, user_payload)
        matched_str = ",".join(scan.get("matched_rules") or []) or "none"
        notes = (
            f"Route={state['route']} | HTTP={http_status} | "
            f"Rules=[{matched_str}] | Err={browser_err or 'None'}"
        )

        if state["route"] == "INSPECT_UI":
            self.db.save_run(
                query=state["user_query"],
                target_url=res.get("final_url") or res.get("url") or "",
                page_title=res.get("title") or "",
                http_status=http_status,
                extracted_text=extracted[:2000],
                verification_notes=notes,
                status="FAILED" if browser_err else "COMPLETED",
            )

        return {"verification_notes": notes, "final_response": answer}

    def run(self, user_query: str) -> str:
        initial: ErrorCheckState = {
            "user_query": user_query,
            "route": "",
            "inspection_plan": {},
            "inspection_result": {},
            "rule_scan": {},
            "deal_filter_result": {},
            "youtube_filter_result": {},
            "verification_notes": "",
            "final_response": "",
        }
        out = self.graph.invoke(initial)
        return out["final_response"]
