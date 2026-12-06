"""
browser_agent.py
Local Playwright browser inspection, product deal extraction, and
YouTube channel multi-view extraction agent.
"""

import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from playwright.sync_api import sync_playwright

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CAPTCHA_MARKERS = [
    "enter the characters you see below",
    "sorry, we just need to make sure you're not a bot",
    "verify it's you",
    "automated access",
    "captcha",
]


class LocalBrowserAgent:
    def __init__(
        self,
        screenshots_dir: str = "data/screenshots",
        headless: Optional[bool] = None,
    ) -> None:
        self.screenshots_dir = Path(screenshots_dir)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        if headless is not None:
            self.headless = headless
        else:
            env_val = os.getenv("BROWSER_HEADLESS", os.getenv("HEADLESS", "false")).strip().lower()
            self.headless = env_val in ("1", "true", "yes")

    def _human_pause(self, min_sec: float = 0.25, max_sec: float = 0.6) -> None:
        time.sleep(random.uniform(min_sec, max_sec))

    def _fill_field(self, page: Any, selector: str, value: str) -> None:
        locator = page.locator(selector).first
        locator.wait_for(state="visible", timeout=6000)
        locator.click()
        self._human_pause(0.1, 0.3)
        locator.fill("")
        if value:
            locator.type(str(value), delay=random.randint(25, 60))

    def _detect_bot_challenge(self, page_title: str, body_text: str) -> Optional[str]:
        combined = f"{page_title}\n{body_text}".lower()
        for marker in CAPTCHA_MARKERS:
            if marker in combined:
                return f"Anti-bot / CAPTCHA challenge detected on page ('{marker}')."
        return None

    def _scroll_page_for_lazy_content(
        self, page: Any, steps: int = 6, pause_sec: float = 0.7
    ) -> None:
        """Scroll incrementally down and back up so lazy-loaded images and cards render."""
        for _ in range(steps):
            page.evaluate(
                """() => {
                    const step = Math.max(400, Math.floor(window.innerHeight * 0.85));
                    window.scrollBy(0, step);
                }"""
            )
            time.sleep(pause_sec + random.uniform(0.1, 0.25))
        self._human_pause(0.3, 0.6)
        page.evaluate("window.scrollTo(0, 0)")
        self._human_pause(0.2, 0.4)

    def _perform_search_if_needed(self, page: Any, search_query: Optional[str]) -> List[str]:
        """If a search_query is supplied and a search box exists, type and submit it."""
        actions: List[str] = []
        if not search_query:
            return actions

        search_selectors = [
            "#twotabsearchtextbox",
            "input[name='field-keywords']",
            "input[type='search']",
            "input[placeholder*='Search' i]",
            "input[aria-label*='Search' i]",
        ]
        for sel in search_selectors:
            loc = page.locator(sel).first
            if loc.count() > 0:
                try:
                    loc.wait_for(state="visible", timeout=3500)
                    loc.click()
                    self._human_pause(0.15, 0.3)
                    loc.fill("")
                    loc.type(search_query, delay=random.randint(30, 65))
                    loc.press("Enter")
                    actions.append(f"searched:{search_query}")
                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                    self._human_pause(0.8, 1.4)
                    return actions
                except Exception:
                    continue

        if "amazon." in page.url.lower():
            base = page.url.split("/s?")[0].split("/ref=")[0].rstrip("/")
            if not base.startswith("http"):
                base = "https://www.amazon.com"
            search_url = f"{base}/s?k={quote_plus(search_query)}"
            page.goto(search_url, wait_until="domcontentloaded")
            actions.append(f"search_url:{search_url}")
            self._human_pause(0.8, 1.3)

        return actions

    def _dismiss_youtube_popups(self, page: Any) -> None:
        """Dismiss common YouTube consent/dialog overlays if present."""
        consent_texts = [
            "Accept all",
            "Reject all",
            "I agree",
            "No thanks",
        ]
        for label in consent_texts:
            try:
                btn = page.get_by_role("button", name=re.compile(rf"^{re.escape(label)}$", re.I)).first
                if btn.count() > 0 and btn.is_visible(timeout=800):
                    btn.click()
                    self._human_pause(0.2, 0.4)
                    return
            except Exception:
                continue

    def _normalize_channel_videos_url(self, url: str) -> str:
        """Convert a YouTube channel URL into its Videos tab URL."""
        cleaned = url.strip().rstrip("/")
        if "/watch" in cleaned or "youtube.com/results" in cleaned:
            return cleaned
        for suffix in (
            "/about",
            "/featured",
            "/shorts",
            "/streams",
            "/community",
            "/playlists",
            "/posts",
        ):
            if cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)]
        if not cleaned.endswith("/videos"):
            cleaned = f"{cleaned}/videos"
        return cleaned

    def _extract_yt_initial_data_dict(self, page: Any) -> Dict[str, Any]:
        """Retrieve parsed window.ytInitialData object from page or script tags."""
        raw_json: Optional[str] = page.evaluate(
            """() => {
                if (window.ytInitialData) {
                    try { return JSON.stringify(window.ytInitialData); } catch (e) {}
                }
                const scripts = Array.from(document.querySelectorAll('script'));
                for (const s of scripts) {
                    const txt = s.textContent || '';
                    const idx = txt.indexOf('var ytInitialData =');
                    if (idx !== -1) {
                        const start = txt.indexOf('{', idx);
                        const end = txt.lastIndexOf('};');
                        if (start !== -1 && end !== -1 && end > start) {
                            return txt.slice(start, end + 1);
                        }
                    }
                }
                return null;
            }"""
        )
        if not raw_json:
            return {}
        try:
            parsed = json.loads(raw_json)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _collect_yt_initial_video_meta(self, yt_data: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
        """Walk ytInitialData for video objects and map videoId -> {views_text, published_text, title}."""
        video_map: Dict[str, Dict[str, str]] = {}

        def _text_from_obj(obj: Any) -> str:
            if isinstance(obj, str):
                return obj.strip()
            if not isinstance(obj, dict):
                return ""
            if isinstance(obj.get("content"), str):
                return obj["content"].strip()
            if isinstance(obj.get("simpleText"), str):
                return obj["simpleText"].strip()
            runs = obj.get("runs")
            if isinstance(runs, list):
                return "".join(
                    r.get("text", "") for r in runs if isinstance(r, dict)
                ).strip()
            return ""

        def _record(vid: str, views: str = "", pub: str = "", title: str = "") -> None:
            if not vid:
                return
            entry = video_map.setdefault(vid, {"views_text": "", "published_text": "", "title": ""})
            if views and not entry["views_text"]:
                entry["views_text"] = views
            if pub and not entry["published_text"]:
                entry["published_text"] = pub
            if title and not entry["title"]:
                entry["title"] = title

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                vr = node.get("videoRenderer")
                if isinstance(vr, dict) and isinstance(vr.get("videoId"), str):
                    vid = vr["videoId"].strip()
                    views = (
                        _text_from_obj(vr.get("shortViewCountText"))
                        or _text_from_obj(vr.get("viewCountText"))
                    )
                    pub = _text_from_obj(vr.get("publishedTimeText"))
                    title = _text_from_obj(vr.get("title"))
                    _record(vid, views=views, pub=pub, title=title)

                content_id = node.get("contentId")
                if isinstance(content_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,15}", content_id.strip()):
                    vid = content_id.strip()
                    blob_txt = json.dumps(node)
                    vm = re.search(
                        r"([\d.,]+\s*[KMB]?\s*views?|No views)",
                        blob_txt,
                        flags=re.IGNORECASE,
                    )
                    pm = re.search(
                        r"((?:Streamed\s+|Premiered\s+)?\d+\s+(?:second|minute|hour|day|week|month|year)s?\s+ago)",
                        blob_txt,
                        flags=re.IGNORECASE,
                    )
                    _record(
                        vid,
                        views=vm.group(1).strip() if vm else "",
                        pub=pm.group(1).strip() if pm else "",
                    )

                for val in node.values():
                    _walk(val)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(yt_data)
        return video_map

    def _extract_youtube_videos(
        self, page: Any, base_url: str, max_videos: int = 40
    ) -> List[Dict[str, Any]]:
        """Extract video cards from a YouTube channel Videos tab (modern & legacy DOM + ytInitialData)."""
        raw_videos: List[Dict[str, Any]] = page.evaluate(
            """({ maxVideos }) => {
                const collectDeepTextAndAria = (rootEl) => {
                    const texts = [];
                    const arias = [];
                    const visit = (node) => {
                        if (!node) return;
                        if (node.nodeType === Node.TEXT_NODE) {
                            const t = (node.nodeValue || '').trim();
                            if (t && t !== '•' && t.length <= 100) texts.push(t);
                            return;
                        }
                        if (node.nodeType === Node.ELEMENT_NODE) {
                            const al = (node.getAttribute('aria-label') || '').trim();
                            if (al) arias.push(al);
                            for (const ch of Array.from(node.childNodes || [])) {
                                visit(ch);
                            }
                            if (node.shadowRoot) {
                                for (const sh of Array.from(node.shadowRoot.childNodes || [])) {
                                    visit(sh);
                                }
                            }
                        }
                    };
                    visit(rootEl);
                    return { texts, arias };
                };

                const cards = Array.from(
                    document.querySelectorAll(
                        'ytd-rich-item-renderer, ytd-grid-video-renderer, ytd-video-renderer'
                    )
                );
                const items = [];
                const seenUrls = new Set();

                const viewsPattern = /(?:[\\d.,]+\\s*(?:[KMB]|thousand|million|billion)?\\s*views?|No views)/i;
                const compactViewsPattern = /^\\d+(?:[.,]\\d+)?\\s*[KMB]$/i;
                const pubPattern = /(?:(?:Streamed|Premiered)\\s+)?\\d+\\s*(?:secs?|sec|seconds?|mins?|min|minutes?|hrs?|hr|hours?|days?|d|weeks?|w|months?|mo|years?|y)\\s+ago/i;

                for (const card of cards) {
                    if (items.length >= maxVideos) break;

                    const titleLink =
                        card.querySelector('a#video-title-link') ||
                        card.querySelector('a#video-title') ||
                        card.querySelector('a.yt-lockup-metadata-view-model__title') ||
                        card.querySelector('h3 a[href*="/watch"]') ||
                        card.querySelector('a[href*="/watch"]');

                    if (!titleLink) continue;
                    const href = (titleLink.getAttribute('href') || '').trim();
                    if (!href || !href.includes('/watch')) continue;

                    const primaryAria = (titleLink.getAttribute('aria-label') || '').trim();
                    let title = (
                        titleLink.getAttribute('title') ||
                        titleLink.innerText ||
                        titleLink.textContent ||
                        ''
                    ).trim();

                    if (!title && primaryAria) {
                        title = primaryAria.split(' by ')[0].trim();
                    }
                    if (!title) continue;

                    const imgEl =
                        card.querySelector('ytd-thumbnail img') ||
                        card.querySelector('yt-thumbnail-view-model img') ||
                        card.querySelector('img[src*="ytimg.com"]') ||
                        card.querySelector('img');

                    let thumbUrl = '';
                    if (imgEl) {
                        const candidates = [
                            imgEl.getAttribute('src') || '',
                            imgEl.getAttribute('data-src') || '',
                            imgEl.currentSrc || '',
                        ];
                        for (const c of candidates) {
                            const t = c.trim();
                            if (t && t.startsWith('http') && !t.includes('pixel')) {
                                thumbUrl = t;
                                break;
                            }
                        }
                    }

                    const { texts, arias } = collectDeepTextAndAria(card);

                    const metaEls = Array.from(
                        card.querySelectorAll(
                            '.yt-content-metadata-view-model__metadata-text, [class*="ContentMetadataViewModel"] span, #metadata-line span, ytd-video-meta-block span'
                        )
                    );
                    const metaEntries = metaEls
                        .map((el) => ({
                            text: (el.textContent || '').trim(),
                            aria: (el.getAttribute('aria-label') || '').trim(),
                        }))
                        .filter((x) => x.text || x.aria);

                    let viewsText = '';
                    let publishedText = '';

                    for (const entry of metaEntries) {
                        const t = entry.text;
                        const a = entry.aria;
                        if (!viewsText) {
                            const tm = t.match(viewsPattern);
                            const am = a.match(viewsPattern);
                            if (tm) {
                                viewsText = tm[0].trim();
                            } else if (compactViewsPattern.test(t)) {
                                viewsText = `${t} views`;
                            } else if (am) {
                                viewsText = am[0].trim();
                            }
                        }
                        if (!publishedText) {
                            const tpm = t.match(pubPattern);
                            const apm = a.match(pubPattern);
                            if (tpm) {
                                publishedText = tpm[0].trim();
                            } else if (apm) {
                                publishedText = apm[0].trim();
                            }
                        }
                    }

                    const innerLines = String(card.innerText || '')
                        .split('\\n')
                        .map((l) => l.trim())
                        .filter(Boolean);

                    for (const ln of innerLines) {
                        if (!viewsText) {
                            const lvm = ln.match(viewsPattern);
                            if (lvm) {
                                viewsText = lvm[0].trim();
                            } else if (compactViewsPattern.test(ln)) {
                                viewsText = `${ln} views`;
                            }
                        }
                        if (!publishedText) {
                            const lpm = ln.match(pubPattern);
                            if (lpm) {
                                publishedText = lpm[0].trim();
                            }
                        }
                    }

                    const blob = [primaryAria, ...arias, ...texts].join(' | ');
                    if (!viewsText) {
                        const bvm = blob.match(viewsPattern);
                        if (bvm) viewsText = bvm[0].trim();
                    }
                    if (!publishedText) {
                        const bpm = blob.match(pubPattern);
                        if (bpm) publishedText = bpm[0].trim();
                    }

                    const dedupKey = `${href}::${title.toLowerCase()}`;
                    if (seenUrls.has(dedupKey)) continue;
                    seenUrls.add(dedupKey);

                    items.push({
                        title,
                        raw_href: href,
                        thumbnail_url: thumbUrl,
                        views_text: viewsText,
                        published_text: publishedText,
                    });
                }
                return items;
            }""",
            {"maxVideos": max_videos},
        )

        yt_data = self._extract_yt_initial_data_dict(page)
        initial_video_meta = self._collect_yt_initial_video_meta(yt_data)

        normalized: List[Dict[str, Any]] = []
        for v in raw_videos:
            watch_url = urljoin(base_url, v.get("raw_href") or "")
            parsed_q = parse_qs(urlparse(watch_url).query)
            vid_id = (parsed_q.get("v") or [""])[0]

            views_txt = (v.get("views_text") or "").strip()
            pub_txt = (v.get("published_text") or "").strip()

            if vid_id and vid_id in initial_video_meta:
                fallback = initial_video_meta[vid_id]
                if not views_txt and fallback.get("views_text"):
                    views_txt = fallback["views_text"]
                if not pub_txt and fallback.get("published_text"):
                    pub_txt = fallback["published_text"]

            thumb = (v.get("thumbnail_url") or "").strip()
            if not thumb.startswith("https://") and vid_id:
                thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
            elif not thumb.startswith("https://"):
                thumb = ""

            normalized.append(
                {
                    "title": (v.get("title") or "").strip(),
                    "url": watch_url,
                    "thumbnail_url": thumb,
                    "views_text": views_txt,
                    "published_text": pub_txt,
                }
            )
        return normalized

    def _extract_yt_initial_data_meta(self, yt_data: Dict[str, Any]) -> Dict[str, str]:
        """Recursively extract channel metadata from ytInitialData (modern & legacy schemas)."""
        extracted: Dict[str, str] = {}
        if not yt_data:
            return extracted

        def _extract_str(val: Any) -> str:
            if isinstance(val, str):
                return val.strip()
            if not isinstance(val, dict):
                return ""
            if isinstance(val.get("content"), str):
                return val["content"].strip()
            if isinstance(val.get("simpleText"), str):
                return val["simpleText"].strip()
            runs = val.get("runs")
            if isinstance(runs, list):
                return "".join(
                    r.get("text", "") for r in runs if isinstance(r, dict)
                ).strip()
            return ""

        def _walk(node: Any) -> None:
            if isinstance(node, dict):
                about_vm = node.get("aboutChannelViewModel")
                if isinstance(about_vm, dict):
                    if not extracted.get("joined_date"):
                        jd = _extract_str(about_vm.get("joinedDateText"))
                        if jd:
                            extracted["joined_date"] = jd
                    if not extracted.get("subscribers"):
                        sub = _extract_str(about_vm.get("subscriberCountText"))
                        if sub:
                            extracted["subscribers"] = sub
                    if not extracted.get("total_videos"):
                        vc = _extract_str(about_vm.get("videoCountText"))
                        if vc:
                            extracted["total_videos"] = vc
                    if not extracted.get("total_views"):
                        vw = _extract_str(about_vm.get("viewCountText"))
                        if vw:
                            extracted["total_views"] = vw
                    if not extracted.get("description"):
                        desc = _extract_str(about_vm.get("description"))
                        if desc:
                            extracted["description"] = desc[:280]
                    if not extracted.get("handle"):
                        canon = _extract_str(about_vm.get("canonicalChannelUrl"))
                        if "/@" in canon:
                            extracted["handle"] = "@" + canon.split("/@")[-1].split("/")[0]

                meta_vm = node.get("contentMetadataViewModel")
                if isinstance(meta_vm, dict):
                    for row in meta_vm.get("metadataRows") or []:
                        if not isinstance(row, dict):
                            continue
                        for part in row.get("metadataParts") or []:
                            txt = _extract_str(part.get("text")) if isinstance(part, dict) else ""
                            low = txt.lower()
                            if txt.startswith("@") and not extracted.get("handle"):
                                extracted["handle"] = txt
                            elif "subscriber" in low and not extracted.get("subscribers"):
                                extracted["subscribers"] = txt
                            elif "video" in low and not extracted.get("total_videos"):
                                extracted["total_videos"] = txt

                if not extracted.get("joined_date") and "joinedDateText" in node:
                    jd = _extract_str(node["joinedDateText"])
                    if jd:
                        extracted["joined_date"] = jd
                if not extracted.get("subscribers") and "subscriberCountText" in node:
                    sub = _extract_str(node["subscriberCountText"])
                    if sub:
                        extracted["subscribers"] = sub
                if not extracted.get("total_videos") and "videoCountText" in node:
                    vc = _extract_str(node["videoCountText"])
                    if vc:
                        extracted["total_videos"] = vc
                if not extracted.get("total_views") and "viewCountText" in node:
                    vw = _extract_str(node["viewCountText"])
                    if vw:
                        extracted["total_views"] = vw
                if not extracted.get("handle") and "channelHandleText" in node:
                    h = _extract_str(node["channelHandleText"])
                    if h:
                        extracted["handle"] = h

                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(yt_data)
        return extracted

    def _extract_youtube_channel_about(self, page: Any, videos_url: str) -> Dict[str, Any]:
        """Open YouTube channel About details/modal and parse creation date, video count & stats."""
        about_info: Dict[str, Any] = {
            "channel_name": "",
            "handle": "",
            "joined_date": "",
            "total_videos": "",
            "subscribers": "",
            "total_views": "",
            "description": "",
            "about_raw_text": "",
        }

        header_data: Dict[str, Any] = page.evaluate(
            """() => {
                const nameEl =
                    document.querySelector('yt-page-header-view-model h1 span') ||
                    document.querySelector('ytd-channel-name #text') ||
                    document.querySelector('h1');
                const metaRowTexts = Array.from(
                    document.querySelectorAll(
                        'yt-page-header-view-model .yt-content-metadata-view-model__metadata-text, yt-content-metadata-view-model span, #channel-header span'
                    )
                )
                    .map((el) => (el.textContent || '').trim())
                    .filter(Boolean);

                return {
                    channel_name: nameEl ? (nameEl.textContent || '').trim() : '',
                    meta_row_texts: metaRowTexts,
                };
            }"""
        )

        raw_title = (page.title() or "").replace(" - YouTube", "").strip()
        about_info["channel_name"] = header_data.get("channel_name") or raw_title or "Unknown Channel"

        handle_from_url = re.search(r"youtube\.com/(@[A-Za-z0-9_.-]+)", videos_url)
        if handle_from_url:
            about_info["handle"] = handle_from_url.group(1)

        for txt in header_data.get("meta_row_texts") or []:
            low = txt.lower()
            if not about_info["handle"] and txt.startswith("@"):
                about_info["handle"] = txt
            elif not about_info["subscribers"] and "subscriber" in low:
                about_info["subscribers"] = txt
            elif not about_info["total_videos"] and "video" in low:
                about_info["total_videos"] = txt

        about_triggers = [
            "yt-description-preview-view-model button",
            "yt-page-header-view-model button:has-text('more')",
            "ytd-channel-tagline-renderer button",
            "button[aria-label*='more' i]",
            "button:has-text('…more')",
            "tp-yt-paper-tab:has-text('About')",
        ]
        for sel in about_triggers:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=1200):
                    loc.click()
                    self._human_pause(0.8, 1.3)
                    break
            except Exception:
                continue

        about_text = ""
        for container_sel in [
            "ytd-about-channel-renderer",
            "ytd-engagement-panel-section-list-renderer[visibility='ENGAGEMENT_PANEL_VISIBILITY_EXPANDED']",
            "ytd-engagement-panel-section-list-renderer",
            "tp-yt-paper-dialog",
            "[role='dialog']",
        ]:
            try:
                panel = page.locator(container_sel).first
                if panel.count() > 0 and panel.is_visible(timeout=1200):
                    txt = (panel.inner_text() or "").strip()
                    if len(txt) > 20 and "our mission is to give everyone a voice" not in txt.lower():
                        about_text = txt
                        break
            except Exception:
                continue

        about_info["about_raw_text"] = about_text[:3000]

        joined_match = re.search(
            r"(Joined\s+[A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
            about_text,
        )
        if joined_match:
            about_info["joined_date"] = joined_match.group(1).strip()

        videos_match = re.search(
            r"([\d,]+(?:\.\d+)?\s*[KMB]?)\s+videos?\b",
            about_text,
            flags=re.IGNORECASE,
        )
        if videos_match and not about_info["total_videos"]:
            about_info["total_videos"] = videos_match.group(0).strip()

        subs_match = re.search(
            r"([\d,]+(?:\.\d+)?\s*[KMB]?)\s+subscribers?\b",
            about_text,
            flags=re.IGNORECASE,
        )
        if subs_match and not about_info["subscribers"]:
            about_info["subscribers"] = subs_match.group(0).strip()

        views_match = re.search(
            r"([\d,]+(?:\.\d+)?\s*[KMB]?)\s+views?\b",
            about_text,
            flags=re.IGNORECASE,
        )
        if views_match:
            about_info["total_views"] = views_match.group(0).strip()

        lines = [ln.strip() for ln in about_text.splitlines() if ln.strip()]
        for ln in lines:
            low = ln.lower()
            if (
                len(ln) >= 25
                and "our mission is to give everyone a voice" not in low
                and not re.search(
                    r"(\bjoined\b|\bsubscribers\b|\bvideos\b|\bviews\b|youtube\.com|sign in|channel details)",
                    ln,
                    flags=re.IGNORECASE,
                )
            ):
                about_info["description"] = ln[:260]
                break

        yt_data = self._extract_yt_initial_data_dict(page)
        yt_meta = self._extract_yt_initial_data_meta(yt_data)
        for k, v in yt_meta.items():
            if v and not about_info.get(k):
                about_info[k] = v

        return about_info

    def _extract_product_cards(
        self, page: Any, base_url: str, max_cards: int = 40
    ) -> List[Dict[str, Any]]:
        """Extract structured product cards from search results DOM."""
        raw_cards: List[Dict[str, Any]] = page.evaluate(
            """({ maxCards }) => {
                const selectors = [
                    '[data-component-type="s-search-result"]',
                    '.s-result-item[data-asin]',
                    '.s-result-item'
                ];
                let nodes = [];
                for (const sel of selectors) {
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > 0) {
                        nodes = found;
                        break;
                    }
                }

                const cleanPrice = (txt) => {
                    if (!txt) return null;
                    const m = txt.replace(/,/g, '').match(/\\$?\\s*(\\d+(?:\\.\\d{1,2})?)/);
                    return m ? parseFloat(m[1]) : null;
                };

                const cards = [];
                for (const card of nodes) {
                    if (cards.length >= maxCards) break;
                    const asin = card.getAttribute('data-asin') || '';
                    if (card.hasAttribute('data-asin') && !asin.trim()) continue;

                    const fullText = (card.innerText || '').trim();
                    if (!fullText || fullText.length < 15) continue;

                    const titleEl =
                        card.querySelector('h2 a span') ||
                        card.querySelector('h2 span') ||
                        card.querySelector('[data-cy="title-recipe"] span') ||
                        card.querySelector('h2');
                    const title = titleEl ? (titleEl.innerText || titleEl.textContent || '').trim() : '';
                    if (!title) continue;

                    const linkEl =
                        card.querySelector('h2 a[href]') ||
                        card.querySelector('a.a-link-normal[href*="/dp/"]') ||
                        card.querySelector('a[href]');
                    const href = linkEl ? (linkEl.getAttribute('href') || '').trim() : '';

                    const imgEl =
                        card.querySelector('img.s-image') ||
                        card.querySelector('img[src*="m.media-amazon.com"]') ||
                        card.querySelector('img[data-src]') ||
                        card.querySelector('img');
                    let imgSrc = '';
                    if (imgEl) {
                        const cand = [
                            imgEl.getAttribute('src') || '',
                            imgEl.getAttribute('data-src') || '',
                            imgEl.currentSrc || '',
                        ];
                        for (const c of cand) {
                            if (c && c.startsWith('http') && !c.includes('pixel')) {
                                imgSrc = c;
                                break;
                            }
                        }
                    }

                    const offscreenPrices = Array.from(card.querySelectorAll('.a-price .a-offscreen'))
                        .map(el => (el.textContent || '').trim())
                        .filter(Boolean);

                    let currentPrice = null;
                    let listPrice = null;
                    if (offscreenPrices.length >= 1) {
                        currentPrice = cleanPrice(offscreenPrices[0]);
                    }
                    const strikeEl =
                        card.querySelector('.a-price.a-text-price .a-offscreen') ||
                        card.querySelector('.a-text-strike');
                    if (strikeEl) {
                        listPrice = cleanPrice(strikeEl.textContent || '');
                    } else if (offscreenPrices.length >= 2) {
                        listPrice = cleanPrice(offscreenPrices[1]);
                    }

                    let badgePct = null;
                    const pctMatch = fullText.match(/(\\d{1,2})\\s*%\\s*off/i);
                    if (pctMatch) {
                        badgePct = parseFloat(pctMatch[1]);
                    }

                    let dealBadge = null;
                    const dealMatch = fullText.match(/(Black Friday Deal|Limited time deal|Lightning deal|Deal of the Day)/i);
                    if (dealMatch) {
                        dealBadge = dealMatch[1];
                    } else if (card.querySelector('[id*="dealBadge"], .a-badge-text')) {
                        const badgeEl = card.querySelector('[id*="dealBadge"], .a-badge-text');
                        const bTxt = (badgeEl.textContent || '').trim();
                        if (bTxt) dealBadge = bTxt;
                    }

                    cards.push({
                        asin,
                        title,
                        price: currentPrice,
                        list_price: listPrice,
                        discount_badge_percent: badgePct,
                        deal_badge: dealBadge,
                        image_url: imgSrc,
                        raw_href: href,
                        snippet: fullText.slice(0, 600),
                    });
                }
                return cards;
            }""",
            {"maxCards": max_cards},
        )

        normalized: List[Dict[str, Any]] = []
        for c in raw_cards:
            price = c.get("price")
            list_price = c.get("list_price")
            badge_pct = c.get("discount_badge_percent")

            calc_pct: Optional[float] = None
            if (
                isinstance(price, (int, float))
                and isinstance(list_price, (int, float))
                and list_price > 0
                and price < list_price
            ):
                calc_pct = round(((list_price - price) / list_price) * 100.0, 1)

            effective_discount = calc_pct if calc_pct is not None else badge_pct

            raw_href = c.get("raw_href") or ""
            product_url = urljoin(base_url, raw_href) if raw_href else ""

            img_url = c.get("image_url") or ""
            if not img_url.startswith("https://"):
                img_url = ""

            normalized.append(
                {
                    "asin": c.get("asin") or "",
                    "title": c.get("title") or "",
                    "price": price,
                    "list_price": list_price,
                    "discount_percent": effective_discount,
                    "deal_badge": c.get("deal_badge"),
                    "image_url": img_url,
                    "product_url": product_url,
                    "snippet": c.get("snippet") or "",
                }
            )

        return normalized

    def inspect_page(
        self,
        url: str,
        field_actions: Optional[List[Dict[str, str]]] = None,
        submit_selector: Optional[str] = None,
        search_query: Optional[str] = None,
        extract_products: bool = False,
        extract_youtube_channel: bool = False,
    ) -> Dict[str, Any]:
        field_actions = field_actions or []
        timestamp = int(time.time())
        before_screenshot = str(self.screenshots_dir / f"before_{timestamp}.png")
        after_screenshot = str(self.screenshots_dir / f"after_{timestamp}.png")

        result: Dict[str, Any] = {
            "url": url,
            "final_url": url,
            "title": "",
            "http_status": None,
            "extracted_text": "",
            "products": [],
            "channel_info": {},
            "videos": [],
            "bot_challenge": None,
            "before_screenshot": before_screenshot,
            "after_screenshot": after_screenshot,
            "actions_taken": [],
            "success": False,
            "error": None,
        }

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=self.headless,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                )
                context = browser.new_context(
                    viewport={"width": 1366, "height": 860},
                    user_agent=DEFAULT_USER_AGENT,
                    locale="en-US",
                    extra_http_headers={
                        "Accept-Language": "en-US,en;q=0.9",
                        "Upgrade-Insecure-Requests": "1",
                    },
                )
                page = context.new_page()
                page.set_default_timeout(12000)

                target_url = (
                    self._normalize_channel_videos_url(url)
                    if extract_youtube_channel
                    else url
                )

                response = page.goto(target_url, wait_until="domcontentloaded")
                if response is not None:
                    result["http_status"] = response.status

                self._human_pause(0.4, 0.8)
                if extract_youtube_channel:
                    self._dismiss_youtube_popups(page)

                page.screenshot(path=before_screenshot, full_page=False)
                result["actions_taken"].append(f"opened:{target_url}")

                if search_query and not extract_youtube_channel:
                    search_actions = self._perform_search_if_needed(page, search_query)
                    result["actions_taken"].extend(search_actions)

                for item in field_actions:
                    if not isinstance(item, dict):
                        continue
                    selector = str(item.get("selector", "")).strip()
                    value = "" if item.get("value") is None else str(item.get("value"))
                    if selector:
                        self._fill_field(page, selector, value)
                        result["actions_taken"].append(f"filled:{selector}={value}")

                if submit_selector:
                    btn = page.locator(submit_selector).first
                    if btn.count() > 0:
                        btn.wait_for(state="visible", timeout=5000)
                        self._human_pause(0.15, 0.35)
                        try:
                            with page.expect_response(lambda r: True, timeout=3000):
                                btn.click()
                        except Exception:
                            btn.click()
                        result["actions_taken"].append(f"clicked:{submit_selector}")
                        page.wait_for_timeout(450)

                scroll_steps = 8 if (extract_products or extract_youtube_channel) else 3
                scroll_pause = 0.75 if (extract_products or extract_youtube_channel) else 0.25
                self._scroll_page_for_lazy_content(page, steps=scroll_steps, pause_sec=scroll_pause)

                result["final_url"] = page.url
                result["title"] = page.title()

                if extract_youtube_channel:
                    result["videos"] = self._extract_youtube_videos(page, result["final_url"])
                    result["actions_taken"].append(f"extracted_videos:{len(result['videos'])}")
                    result["channel_info"] = self._extract_youtube_channel_about(
                        page, result["final_url"]
                    )
                    result["actions_taken"].append("extracted_channel_about")

                page.screenshot(
                    path=after_screenshot,
                    full_page=not (extract_products or extract_youtube_channel),
                )

                body_text = page.locator("body").inner_text().strip()
                result["extracted_text"] = body_text[:6000]
                result["bot_challenge"] = self._detect_bot_challenge(result["title"], body_text)

                if extract_products and not result["bot_challenge"]:
                    result["products"] = self._extract_product_cards(page, result["final_url"])

                result["success"] = True

                context.close()
                browser.close()

        except Exception as exc:
            result["error"] = str(exc)
            result["actions_taken"].append(f"error:{exc}")

        return result
