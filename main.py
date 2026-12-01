from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
REPORTS_DIR = BASE_DIR / "reports"
STATE_PATH = BASE_DIR / "state.json"

MAX_STATE_ITEMS = 200
RETRY_DELAYS = (5, 15, 30)
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; AIDigestBot/1.0; +https://github.com/Shaipalah/ai-digest)"
)
GEMINI_API_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
GITHUB_RELEASE_URL_TEMPLATE = "https://api.github.com/repos/{repo}/releases/latest"
REDDIT_TOP_URL_TEMPLATE = "https://www.reddit.com/r/{subreddit}/top.json"
REDDIT_COMMENTS_URL_TEMPLATE = (
    "https://www.reddit.com/r/{subreddit}/comments/{post_id}.json"
)
ARCTIC_SHIFT_POSTS_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
ARCTIC_SHIFT_COMMENTS_URL = "https://arctic-shift.photon-reddit.com/api/comments/search"
TIME_FILTER_SECONDS = {
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}
TELEGRAM_SEND_URL_TEMPLATE = "https://api.telegram.org/bot{token}/sendMessage"

REQUEST_TIMEOUT = (10, 30)
GEMINI_TIMEOUT = (15, 120)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("ai-digest")


def load_config(path: Path) -> dict[str, Any]:
    """Load JSON configuration from disk."""
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def truncate_text(text: str, limit: int) -> str:
    """Truncate text cleanly to at most `limit` characters."""
    cleaned = (text or "").strip()
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    return cleaned[: limit - 3].rstrip() + "..."


def strip_html(raw_html: str) -> str:
    """Strip HTML tags and normalize whitespace for RSS/Atom summaries."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    no_tags = re.sub(r"<[^>]+>", " ", unescaped)
    collapsed = re.sub(r"\s+", " ", no_tags).strip()
    return re.sub(r"\s+([,.;:!?])", r"\1", collapsed)


def request_with_retries(
    request_fn: Callable[[], requests.Response],
    label: str,
    retry_delays: tuple[int | float, ...] = RETRY_DELAYS,
    sleep_fn: Callable[[float], None] | None = None,
    before_attempt: Callable[[], None] | None = None,
    after_attempt: Callable[[], None] | None = None,
    retry_statuses: set[int] | None = None,
) -> requests.Response:
    """Execute an HTTP request with retries on timeouts, connection errors, and transient HTTP codes."""
    sleep = sleep_fn or time.sleep
    retriable_codes = TRANSIENT_STATUS_CODES if retry_statuses is None else retry_statuses
    max_retries = len(retry_delays)
    for attempt in range(max_retries + 1):
        if before_attempt is not None:
            before_attempt()
        try:
            response = request_fn()
        except (requests.Timeout, requests.ConnectionError) as exc:
            if after_attempt is not None:
                after_attempt()
            if attempt >= max_retries:
                raise
            delay = retry_delays[attempt]
            logger.warning(
                "Transient network error for %s (%s); retry %d/%d in %.1fs",
                label,
                exc,
                attempt + 1,
                max_retries,
                delay,
            )
            sleep(delay)
            continue

        if after_attempt is not None:
            after_attempt()

        if response.status_code in retriable_codes and attempt < max_retries:
            delay = retry_delays[attempt]
            logger.warning(
                "HTTP %d from %s; retry %d/%d in %.1fs",
                response.status_code,
                label,
                attempt + 1,
                max_retries,
                delay,
            )
            response.close()
            sleep(delay)
            continue

        return response

    raise RuntimeError(f"Exceeded retry attempts for {label}")


class RateLimitedSession:
    """HTTP session wrapper enforcing a minimum interval and retries between requests."""

    def __init__(
        self,
        headers: dict[str, str],
        min_delay: float = 0.0,
        retry_statuses: set[int] | None = None,
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update(headers)
        self.min_delay = max(0.0, float(min_delay))
        self.retry_statuses = retry_statuses
        self._last_request_ts: float | None = None

    def get_response(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: tuple[int, int] = REQUEST_TIMEOUT,
    ) -> requests.Response:
        """Perform a GET request with rate-limiting and transient error retries."""

        def _mark_ts() -> None:
            self._last_request_ts = time.monotonic()

        response = request_with_retries(
            request_fn=lambda: self.session.get(url, params=params, timeout=timeout),
            label=url,
            before_attempt=self._wait_if_needed,
            after_attempt=_mark_ts,
            retry_statuses=self.retry_statuses,
        )
        response.raise_for_status()
        return response

    def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: tuple[int, int] = REQUEST_TIMEOUT,
    ) -> Any:
        """Perform a GET request and decode JSON response."""
        return self.get_response(url, params=params, timeout=timeout).json()

    def get_bytes(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: tuple[int, int] = REQUEST_TIMEOUT,
    ) -> bytes:
        """Perform a GET request and return raw response bytes."""
        return self.get_response(url, params=params, timeout=timeout).content

    def _wait_if_needed(self) -> None:
        if self._last_request_ts is None or self.min_delay <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        remaining = self.min_delay - elapsed
        if remaining > 0:
            time.sleep(remaining)


def fetch_github_releases(
    repos: list[str],
    user_agent: str,
    max_body_chars: int,
) -> list[dict[str, Any]]:
    """Fetch latest GitHub release metadata for each configured repository."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": user_agent,
    }
    github_token = os.getenv("GITHUB_TOKEN", "").strip()
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    client = RateLimitedSession(headers=headers, min_delay=0.5)
    releases: list[dict[str, Any]] = []

    for repo in repos:
        url = GITHUB_RELEASE_URL_TEMPLATE.format(repo=repo)
        logger.info("Fetching GitHub latest release for %s", repo)
        try:
            data = client.get_json(url)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            logger.warning("GitHub API error for %s (HTTP %s)", repo, status)
            continue
        except requests.RequestException as exc:
            logger.warning("GitHub request failed for %s: %s", repo, exc)
            continue

        releases.append(
            {
                "repo": repo,
                "release_id": str(data.get("id") or ""),
                "tag_name": data.get("tag_name") or "",
                "name": data.get("name") or data.get("tag_name") or "",
                "published_at": data.get("published_at") or "",
                "prerelease": bool(data.get("prerelease", False)),
                "url": data.get("html_url") or f"https://github.com/{repo}/releases",
                "body": truncate_text(data.get("body") or "", max_body_chars),
            }
        )

    return releases


def _filter_reddit_comments(
    raw_comments: list[dict[str, Any]],
    limit: int,
    max_comment_chars: int,
    parent_fullname: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize, filter, and truncate top-level Reddit comments."""
    comments: list[dict[str, Any]] = []
    for cdata in raw_comments:
        if parent_fullname and cdata.get("parent_id") != parent_fullname:
            continue
        author = cdata.get("author") or ""
        body = (cdata.get("body") or "").strip()
        if (
            cdata.get("stickied")
            or author in ("[deleted]", "AutoModerator")
            or body in ("", "[deleted]", "[removed]")
        ):
            continue
        comments.append(
            {
                "author": author,
                "score": int(cdata.get("score") or 0),
                "body": truncate_text(body, max_comment_chars),
            }
        )
        if len(comments) >= limit:
            break
    return comments


def fetch_top_comments(
    client: RateLimitedSession,
    subreddit: str,
    post_id: str,
    limit: int,
    max_comment_chars: int,
    provider: str = "arctic_shift",
) -> list[dict[str, Any]]:
    """Fetch up to `limit` top-level Reddit comments for a post."""
    if provider == "arctic_shift":
        try:
            payload = client.get_json(
                ARCTIC_SHIFT_COMMENTS_URL,
                params={"link_id": post_id, "limit": 30, "sort": "desc"},
            )
        except requests.RequestException as exc:
            logger.warning(
                "Failed to fetch Arctic Shift comments for r/%s post %s: %s",
                subreddit,
                post_id,
                exc,
            )
            return []
        raw_comments = payload.get("data") or []
        if not isinstance(raw_comments, list):
            return []
        raw_comments.sort(key=lambda c: int(c.get("score") or 0), reverse=True)
        return _filter_reddit_comments(
            raw_comments,
            limit=limit,
            max_comment_chars=max_comment_chars,
            parent_fullname=f"t3_{post_id}",
        )

    url = REDDIT_COMMENTS_URL_TEMPLATE.format(subreddit=subreddit, post_id=post_id)
    params = {"sort": "top", "depth": 1, "limit": max(limit * 3, 10), "raw_json": 1}
    try:
        payload = client.get_json(url, params=params)
    except requests.RequestException as exc:
        logger.warning(
            "Failed to fetch comments for r/%s post %s: %s", subreddit, post_id, exc
        )
        return []

    if not isinstance(payload, list) or len(payload) < 2:
        return []

    children = payload[1].get("data", {}).get("children", [])
    raw_comments = [
        item.get("data", {}) for item in children if item.get("kind") == "t1"
    ]
    return _filter_reddit_comments(
        raw_comments,
        limit=limit,
        max_comment_chars=max_comment_chars,
    )


def should_fetch_comments(
    post_data: dict[str, Any],
    min_comments_to_fetch: int,
    top_comments_limit: int,
) -> bool:
    """Decide whether a Reddit post warrants fetching top-level comments."""
    if top_comments_limit <= 0:
        return False
    num_comments = int(post_data.get("num_comments") or 0)
    if num_comments <= 0:
        return False
    selftext = (post_data.get("selftext") or "").strip()
    return num_comments >= min_comments_to_fetch or len(selftext) < 300


def _fetch_arctic_shift_subreddit(
    client: RateLimitedSession,
    subreddit: str,
    limit: int,
    time_filter: str,
    max_pages: int = 3,
) -> list[dict[str, Any]]:
    """Fetch recent posts for a subreddit from Arctic Shift and return top `limit` by score."""
    window_sec = TIME_FILTER_SECONDS.get(time_filter, 7 * 86400)
    after_ts = int(time.time()) - window_sec
    before_ts: int | None = None
    seen_ids: set[str] = set()
    all_posts: list[dict[str, Any]] = []

    for page_idx in range(max_pages):
        params: dict[str, Any] = {
            "subreddit": subreddit,
            "after": after_ts,
            "limit": 100,
            "sort": "desc",
        }
        if before_ts is not None:
            params["before"] = before_ts

        try:
            response = client.get_response(ARCTIC_SHIFT_POSTS_URL, params=params)
        except requests.RequestException as exc:
            if page_idx > 0 and all_posts:
                logger.warning(
                    "Arctic Shift pagination stopped on page %d for r/%s (%s); keeping %d post(s)",
                    page_idx + 1,
                    subreddit,
                    exc,
                    len(all_posts),
                )
                break
            raise
        payload = response.json()
        batch = payload.get("data") or []
        if not isinstance(batch, list) or not batch:
            break

        min_ts: int | None = None
        for pdata in batch:
            pid = str(pdata.get("id") or "")
            created_utc = int(pdata.get("created_utc") or 0)
            if created_utc and (min_ts is None or created_utc < min_ts):
                min_ts = created_utc
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            if pdata.get("removed_by_category"):
                continue
            all_posts.append(pdata)

        if len(batch) < 100 or min_ts is None or min_ts <= after_ts:
            break
        next_before = min_ts - 1
        if before_ts is not None and next_before >= before_ts:
            break
        before_ts = next_before

    all_posts.sort(
        key=lambda p: (int(p.get("score") or 0), int(p.get("num_comments") or 0)),
        reverse=True,
    )
    selected = all_posts[:limit]
    logger.info(
        "Fetched %d post(s) from Arctic Shift for r/%s (HTTP 200, selected top %d)",
        len(all_posts),
        subreddit,
        len(selected),
    )
    return selected


def fetch_reddit_posts(
    reddit_cfg: dict[str, Any],
    seen_ids_by_sub: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch top weekly Reddit posts and relevant top-level comments."""
    subreddits = reddit_cfg.get("subreddits") or []
    if not subreddits:
        return []

    provider = (reddit_cfg.get("provider") or "arctic_shift").strip().lower()
    user_agent = reddit_cfg.get("user_agent") or DEFAULT_USER_AGENT
    delay = float(reddit_cfg.get("request_delay_seconds", 2.0))
    max_post_chars = int(reddit_cfg.get("max_post_chars", 1500))
    top_comments_limit = int(reddit_cfg.get("top_comments_limit", 3))
    max_comment_chars = int(reddit_cfg.get("max_comment_chars", 600))
    min_comments = int(reddit_cfg.get("min_comments_to_fetch", 2))

    retry_statuses = (
        TRANSIENT_STATUS_CODES | {422} if provider == "arctic_shift" else None
    )
    client = RateLimitedSession(
        headers={"User-Agent": user_agent},
        min_delay=delay,
        retry_statuses=retry_statuses,
    )
    collected: list[dict[str, Any]] = []

    for sub_cfg in subreddits:
        subreddit = sub_cfg["name"]
        limit = int(sub_cfg.get("limit", 10))
        time_filter = sub_cfg.get("time_filter", "week")
        seen_sub_ids = (seen_ids_by_sub or {}).get(subreddit, set())

        raw_posts: list[dict[str, Any]] = []
        if provider == "arctic_shift":
            logger.info(
                "Fetching top %d posts (t=%s) from r/%s via Arctic Shift",
                limit,
                time_filter,
                subreddit,
            )
            try:
                raw_posts = _fetch_arctic_shift_subreddit(
                    client=client,
                    subreddit=subreddit,
                    limit=limit,
                    time_filter=time_filter,
                )
            except requests.RequestException as exc:
                logger.warning("Failed to fetch r/%s via Arctic Shift: %s", subreddit, exc)
                continue
        else:
            url = REDDIT_TOP_URL_TEMPLATE.format(subreddit=subreddit)
            params = {"t": time_filter, "limit": limit, "raw_json": 1}
            logger.info(
                "Fetching top %d posts (t=%s) from r/%s", limit, time_filter, subreddit
            )
            try:
                listing = client.get_json(url, params=params)
            except requests.RequestException as exc:
                logger.warning("Failed to fetch r/%s: %s", subreddit, exc)
                continue
            children = listing.get("data", {}).get("children", [])
            raw_posts = [
                item.get("data", {}) for item in children if item.get("kind") == "t3"
            ]

        for pdata in raw_posts:
            post_id = str(pdata.get("id") or "")
            permalink = pdata.get("permalink") or ""
            thread_url = (
                f"https://www.reddit.com{permalink}"
                if permalink
                else (pdata.get("url") or "")
            )

            comments: list[dict[str, Any]] = []
            dedup_key = post_id or thread_url
            if (
                post_id
                and dedup_key not in seen_sub_ids
                and should_fetch_comments(pdata, min_comments, top_comments_limit)
            ):
                comments = fetch_top_comments(
                    client=client,
                    subreddit=subreddit,
                    post_id=post_id,
                    limit=top_comments_limit,
                    max_comment_chars=max_comment_chars,
                    provider=provider,
                )

            collected.append(
                {
                    "id": post_id,
                    "subreddit": f"r/{subreddit}",
                    "title": (pdata.get("title") or "").strip(),
                    "flair": (pdata.get("link_flair_text") or "").strip(),
                    "score": int(pdata.get("score") or 0),
                    "num_comments": int(pdata.get("num_comments") or 0),
                    "url": thread_url,
                    "external_url": (
                        pdata.get("url")
                        if not pdata.get("is_self") and pdata.get("url") != thread_url
                        else ""
                    ),
                    "selftext": truncate_text(
                        pdata.get("selftext") or "", max_post_chars
                    ),
                    "top_comments": comments,
                }
            )

    return collected


def _xml_local_name(tag: str) -> str:
    """Extract lowercase local tag name without XML namespace."""
    return tag.rsplit("}", 1)[-1].lower()


def _find_child_text(elem: ET.Element, *names: str) -> str:
    """Return stripped text of the first matching direct child by local tag name."""
    wanted = {n.lower() for n in names}
    for child in elem:
        if _xml_local_name(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _extract_atom_link(entry: ET.Element) -> str:
    """Extract preferred link href from an Atom entry element."""
    fallback = ""
    for child in entry:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if not href:
            href = (child.text or "").strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if rel == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def parse_feed_xml(
    xml_bytes: bytes,
    feed_name: str,
    feed_url: str,
    max_items: int = 10,
    max_summary_chars: int = 1500,
) -> list[dict[str, Any]]:
    """Parse RSS 2.0/1.0 or Atom XML bytes into normalized item dictionaries."""
    if max_items <= 0:
        return []

    root = ET.fromstring(xml_bytes)
    root_name = _xml_local_name(root.tag)
    items: list[dict[str, Any]] = []

    if root_name == "feed":
        # Atom feed
        for entry in root:
            if _xml_local_name(entry.tag) != "entry":
                continue
            title = strip_html(_find_child_text(entry, "title"))
            link = _extract_atom_link(entry)
            guid = _find_child_text(entry, "id") or link or title
            published = _find_child_text(entry, "published", "updated")
            summary = truncate_text(
                strip_html(_find_child_text(entry, "content", "summary")),
                max_summary_chars,
            )
            if not (title or link):
                continue
            items.append(
                {
                    "id": guid,
                    "feed": feed_name,
                    "feed_url": feed_url,
                    "title": title,
                    "url": link,
                    "published_at": published,
                    "summary": summary,
                }
            )
            if len(items) >= max_items:
                break
    else:
        # RSS 2.0 (<rss><channel><item>) or RSS 1.0/RDF (<rdf:RDF><item>)
        rss_nodes: list[ET.Element] = []
        channel = next(
            (child for child in root if _xml_local_name(child.tag) == "channel"),
            None,
        )
        if channel is not None:
            rss_nodes.extend(
                child for child in channel if _xml_local_name(child.tag) == "item"
            )
        if not rss_nodes:
            rss_nodes.extend(
                child for child in root if _xml_local_name(child.tag) == "item"
            )

        for entry in rss_nodes:
            title = strip_html(_find_child_text(entry, "title"))
            link = _find_child_text(entry, "link") or _extract_atom_link(entry)
            guid = _find_child_text(entry, "guid") or link or title
            published = _find_child_text(entry, "pubdate", "date", "published")
            summary = truncate_text(
                strip_html(_find_child_text(entry, "encoded", "description", "summary")),
                max_summary_chars,
            )
            if not (title or link):
                continue
            items.append(
                {
                    "id": guid,
                    "feed": feed_name,
                    "feed_url": feed_url,
                    "title": title,
                    "url": link,
                    "published_at": published,
                    "summary": summary,
                }
            )
            if len(items) >= max_items:
                break

    return items


def fetch_rss_feeds(
    rss_feeds: list[dict[str, Any]],
    user_agent: str,
    max_items: int = 10,
    max_summary_chars: int = 1500,
    request_delay: float = 2.0,
) -> list[dict[str, Any]]:
    """Fetch and parse configured RSS/Atom feeds."""
    if not rss_feeds or max_items <= 0:
        return []

    client = RateLimitedSession(
        headers={
            "User-Agent": user_agent,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
        min_delay=max(0.5, float(request_delay)),
    )
    collected: list[dict[str, Any]] = []

    for feed_cfg in rss_feeds:
        feed_url = (feed_cfg.get("url") or "").strip()
        feed_name = (feed_cfg.get("name") or feed_url).strip()
        if not feed_url:
            continue

        logger.info("Fetching RSS/Atom feed '%s' (%s)", feed_name, feed_url)
        try:
            response = client.get_response(feed_url)
            parsed = parse_feed_xml(
                xml_bytes=response.content,
                feed_name=feed_name,
                feed_url=feed_url,
                max_items=max_items,
                max_summary_chars=max_summary_chars,
            )
            logger.info(
                "Fetched RSS/Atom feed '%s' (HTTP %d, %d item(s))",
                feed_name,
                response.status_code,
                len(parsed),
            )
            collected.extend(parsed)
        except (requests.RequestException, ET.ParseError) as exc:
            logger.warning("Failed to fetch/parse RSS feed '%s': %s", feed_name, exc)
            continue

    return collected


def load_state(path: Path = STATE_PATH) -> dict[str, dict[str, list[str]]]:
    """Load deduplication state from JSON, normalizing structure and caps."""
    empty: dict[str, dict[str, list[str]]] = {"github": {}, "reddit": {}, "rss": {}}
    if not path.exists():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read %s (%s); starting with empty state", path, exc)
        return empty

    if not isinstance(raw, dict):
        return empty

    state: dict[str, dict[str, list[str]]] = {"github": {}, "reddit": {}, "rss": {}}
    for category in ("github", "reddit", "rss"):
        bucket = raw.get(category)
        if not isinstance(bucket, dict):
            continue
        for source, ids in bucket.items():
            if isinstance(source, str) and isinstance(ids, list):
                cleaned = [str(item) for item in ids if item]
                state[category][source] = cleaned[-MAX_STATE_ITEMS:]
    return state


def save_state(
    state: dict[str, dict[str, list[str]]],
    path: Path = STATE_PATH,
) -> None:
    """Persist deduplication state to disk."""
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    logger.info("Saved deduplication state to %s", path)


def get_release_id(release: dict[str, Any]) -> str:
    return str(
        release.get("tag_name")
        or release.get("release_id")
        or release.get("url")
        or ""
    )


def get_post_id(post: dict[str, Any]) -> str:
    return str(post.get("id") or post.get("url") or "")


def get_rss_id(item: dict[str, Any]) -> str:
    return str(item.get("id") or item.get("url") or item.get("title") or "")


def filter_new_items(
    releases: list[dict[str, Any]],
    posts: list[dict[str, Any]],
    rss_items: list[dict[str, Any]],
    state: dict[str, dict[str, list[str]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter out items whose IDs/tags/GUIDs already exist in state."""
    gh_state = state.get("github", {})
    rd_state = state.get("reddit", {})
    rss_state = state.get("rss", {})

    new_releases = [
        rel
        for rel in releases
        if not get_release_id(rel)
        or get_release_id(rel) not in set(gh_state.get(rel.get("repo", ""), []))
    ]
    new_posts = [
        post
        for post in posts
        if not get_post_id(post)
        or get_post_id(post)
        not in set(rd_state.get(str(post.get("subreddit", "")).removeprefix("r/"), []))
    ]
    new_rss = [
        item
        for item in rss_items
        if not get_rss_id(item)
        or get_rss_id(item)
        not in set(rss_state.get(str(item.get("feed_url") or item.get("feed") or ""), []))
    ]
    return new_releases, new_posts, new_rss


def _append_capped(
    bucket: dict[str, list[str]],
    source_key: str,
    item_id: str,
    max_items: int = MAX_STATE_ITEMS,
) -> None:
    if not source_key or not item_id:
        return
    history = bucket.setdefault(source_key, [])
    if item_id not in history:
        history.append(item_id)
        if len(history) > max_items:
            bucket[source_key] = history[-max_items:]


def update_state(
    state: dict[str, dict[str, list[str]]],
    releases: list[dict[str, Any]],
    posts: list[dict[str, Any]],
    rss_items: list[dict[str, Any]],
    max_items: int = MAX_STATE_ITEMS,
) -> dict[str, dict[str, list[str]]]:
    """Append newly processed item IDs to state, capped at max_items per source."""
    gh_bucket = state.setdefault("github", {})
    rd_bucket = state.setdefault("reddit", {})
    rss_bucket = state.setdefault("rss", {})

    for rel in releases:
        _append_capped(gh_bucket, str(rel.get("repo") or ""), get_release_id(rel), max_items)
    for post in posts:
        sub_key = str(post.get("subreddit") or "").removeprefix("r/")
        _append_capped(rd_bucket, sub_key, get_post_id(post), max_items)
    for item in rss_items:
        feed_key = str(item.get("feed_url") or item.get("feed") or "")
        _append_capped(rss_bucket, feed_key, get_rss_id(item), max_items)

    return state


def build_gemini_prompts(
    report_date: str,
    releases: list[dict[str, Any]],
    posts: list[dict[str, Any]],
    rss_items: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Build system and user prompts for Gemini digest generation."""
    system_prompt = (
        "Ты технический редактор еженедельного дайджеста по SillyTavern, локальной "
        "генерации изображений (Stability Matrix, WebUI reForge, Illustrious XL / LoRA) "
        "и локальным LLM.\n"
        "Пиши исключительно на русском языке, лаконично и по делу, без воды и "
        "канцелярита. Используй только факты и прямые ссылки из предоставленных данных; "
        "ничего не выдумывай.\n\n"
        "СТРОГИЙ ФИЛЬТР ШУМА (исключай без сожаления):\n"
        "- Мемы, шутки и оффтоп.\n"
        "- Вопросы новичков по установке, выбору базовой видеокарты или поиску ошибок без решения.\n"
        "- Жалобы и баг-репорты без рабочего фикса или обходного пути.\n"
        "- Посты с генерациями изображений, если в посте/комментариях нет описания настроек, параметров или воркфлоу.\n\n"
        "СТРУКТУРА ВЫПУСКА (Markdown):\n"
        f"Начни с заголовка `# AI Digest — {report_date}` и строго используй 3 рубрики:\n\n"
        "## 1. Критичные изменения (Breaking Changes)\n"
        "- ОТДЕЛЬНО И ВНИМАТЕЛЬНО проверь релиз SillyTavern (и сопутствующие треды) на любые изменения, "
        "затрагивающие встроенное расширение `stable-diffusion` (Image Generation), `QuickReplies` "
        "или синтаксис `STscript` (у пользователя стоят кастомные патчи на эти модули).\n"
        "- Также укажи любые другие ломающие совместимость правки в Stability Matrix, reForge или "
        "критичные регрессии/фиксы.\n"
        "- Если критичных изменений не обнаружено, явно напиши одной строкой, что критичных изменений "
        "для отслеживаемых модулей не найдено.\n\n"
        "## 2. Релизы софта\n"
        "- Краткая выжимка по свежим версиям SillyTavern, Stability Matrix, reForge и релизам из RSS-лент (тег/версия, "
        "дата релиза, ключевые улучшения/фиксы).\n"
        "- Записи из ленты `reForge Commits` объединяй в 1–2 пункта по сути только при наличии значимых изменений "
        "(новые фичи, исправления багов, обновление зависимостей), игнорируя мелкие технические коммиты.\n\n"
        "## 3. Находки из сообщества\n"
        "- Новые расширения и скрипты для SillyTavern, рабочие пресеты, приёмы под Illustrious XL / LoRA, "
        "статьи/заметки из RSS-лент, а также оптимизации и рабочие фиксы для локальных LLM (включая решения из топовых комментариев).\n\n"
        "ФОРМАТ КАЖДОГО ПУНКТА В РУБРИКАХ:\n"
        "- **Короткий заголовок**\n"
        "  2–3 предложения сути без воды. [Ссылка](URL)\n"
    )

    payload = {
        "report_date": report_date,
        "github_releases": releases,
        "reddit_posts": posts,
        "rss_items": rss_items or [],
    }
    user_prompt = (
        "Ниже собраны новые необработанные данные с GitHub Releases, Reddit и RSS/Atom-лент. "
        "Сформируй по ним итоговый дайджест согласно инструкции.\n\n"
        "```json\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n"
        "```"
    )
    return system_prompt, user_prompt


def generate_digest(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    """Call Google Gemini REST API directly via requests with transient retries."""
    url = GEMINI_API_URL_TEMPLATE.format(model=model)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }

    logger.info("Requesting digest summary from Gemini model '%s'", model)
    response = request_with_retries(
        request_fn=lambda: requests.post(
            url,
            headers=headers,
            json=body,
            timeout=GEMINI_TIMEOUT,
        ),
        label=f"Gemini ({model})",
    )
    if not response.ok:
        detail = truncate_text(response.text, 500)
        raise RuntimeError(
            f"Gemini API returned HTTP {response.status_code}: {detail}"
        )

    data = response.json()
    candidates = data.get("candidates") or []
    if not candidates:
        feedback = data.get("promptFeedback")
        raise RuntimeError(f"Gemini returned no candidates (promptFeedback={feedback})")

    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts).strip()
    if not text:
        finish_reason = candidates[0].get("finishReason")
        raise RuntimeError(
            f"Gemini returned empty text (finishReason={finish_reason})"
        )

    return text


def save_report(report_date: str, content: str) -> Path:
    """Save generated Markdown digest into reports/YYYY-MM-DD.md."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"{report_date}.md"
    report_path.write_text(content.rstrip() + "\n", encoding="utf-8")
    logger.info("Saved digest report to %s", report_path)
    return report_path


def _split_long_block(text: str, max_len: int) -> list[str]:
    """Split a single block exceeding max_len by lines, then words, then slices."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= max_len:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(line) <= max_len:
            current = line
            continue

        for word in line.split(" "):
            w_candidate = f"{current} {word}" if current else word
            if len(w_candidate) <= max_len:
                current = w_candidate
            else:
                if current:
                    chunks.append(current)
                if len(word) <= max_len:
                    current = word
                else:
                    for i in range(0, len(word), max_len):
                        chunks.append(word[i : i + max_len])
                    current = ""

    if current:
        chunks.append(current)
    return chunks


def markdown_paragraph_to_tg_html(paragraph: str) -> str:
    """Convert a Markdown paragraph to safe Telegram HTML."""
    tokens: dict[str, str] = {}

    def store(rendered: str) -> str:
        key = f"\x00T{len(tokens)}\x00"
        tokens[key] = rendered
        return key

    text = paragraph

    # Protect fenced code blocks first
    text = re.sub(
        r"```(?:[a-zA-Z0-9_+-]+)?\n(.*?)```",
        lambda m: store(f"<pre>{html.escape(m.group(1).strip(), quote=False)}</pre>"),
        text,
        flags=re.DOTALL,
    )

    # Protect inline code spans
    text = re.sub(
        r"`([^`\n]+)`",
        lambda m: store(f"<code>{html.escape(m.group(1), quote=False)}</code>"),
        text,
    )

    # Protect Markdown links with http/https URLs
    def _replace_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1), quote=False)
        url = match.group(2).strip()
        if url.startswith(("http://", "https://")):
            escaped_url = html.escape(url, quote=True)
            return store(f'<a href="{escaped_url}">{label}</a>')
        return html.escape(match.group(0), quote=False)

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _replace_link, text)

    # Escape all remaining raw text
    text = html.escape(text, quote=False)

    # Convert Markdown headings (strip inner bold markers to avoid nested <b>)
    def _replace_heading(match: re.Match[str]) -> str:
        inner = match.group(1).replace("**", "").strip()
        return f"<b>{inner}</b>"

    text = re.sub(r"^#{1,6}\s+(.+)$", _replace_heading, text, flags=re.MULTILINE)

    # Convert list bullets and bold emphasis
    text = re.sub(r"^(\s*)[-*]\s+", r"\1• ", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)

    for key, rendered in tokens.items():
        text = text.replace(key, rendered)

    return text


def build_telegram_chunks(
    markdown_text: str, max_len: int = 4096
) -> list[tuple[str, str]]:
    """
    Split Markdown by paragraphs into (html_chunk, plain_chunk) pairs
    respecting Telegram's 4096-char limit without breaking HTML tags.
    """
    safe_limit = min(max_len, 4096)
    raw_paragraphs = [
        p.strip() for p in re.split(r"\n{2,}", markdown_text.strip()) if p.strip()
    ]

    units: list[tuple[str, str]] = []
    for para in raw_paragraphs:
        html_para = markdown_paragraph_to_tg_html(para)
        if len(html_para) <= safe_limit and len(para) <= safe_limit:
            units.append((html_para, para))
        else:
            # Fallback: split oversized paragraph cleanly at plain level
            for sub in _split_long_block(para, safe_limit):
                sub_html = markdown_paragraph_to_tg_html(sub)
                if len(sub_html) <= safe_limit:
                    units.append((sub_html, sub))
                else:
                    # Escaping expanded length past limit; chunk plain text directly
                    escaped = html.escape(sub, quote=False)
                    for part in _split_long_block(escaped, safe_limit):
                        units.append((part, sub[:safe_limit]))

    chunks: list[tuple[str, str]] = []
    cur_html: list[str] = []
    cur_plain: list[str] = []
    cur_html_len = 0
    cur_plain_len = 0

    for u_html, u_plain in units:
        sep = 2 if cur_html else 0
        if (
            cur_html
            and (
                cur_html_len + sep + len(u_html) > safe_limit
                or cur_plain_len + sep + len(u_plain) > safe_limit
            )
        ):
            chunks.append(("\n\n".join(cur_html), "\n\n".join(cur_plain)))
            cur_html = [u_html]
            cur_plain = [u_plain]
            cur_html_len = len(u_html)
            cur_plain_len = len(u_plain)
        else:
            cur_html.append(u_html)
            cur_plain.append(u_plain)
            cur_html_len += sep + len(u_html)
            cur_plain_len += sep + len(u_plain)

    if cur_html:
        chunks.append(("\n\n".join(cur_html), "\n\n".join(cur_plain)))

    return chunks


def _post_telegram_message(
    url: str,
    chat_id: str,
    text: str,
    parse_mode: str | None,
) -> requests.Response:
    """Send a single Telegram sendMessage payload, retrying once on 429."""
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode

    response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    if response.status_code == 429:
        retry_after = 5.0
        try:
            retry_after = float(
                response.json().get("parameters", {}).get("retry_after", 5)
            )
        except ValueError:
            pass
        retry_after = min(max(retry_after, 1.0), 30.0)
        logger.warning("Telegram 429; sleeping %.1fs before retry", retry_after)
        time.sleep(retry_after)
        response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    return response


def send_telegram_digest(
    bot_token: str,
    chat_id: str,
    markdown_text: str,
    max_len: int = 4096,
) -> None:
    """Send digest to Telegram in paragraph-safe chunks with plain-text fallback."""
    url = TELEGRAM_SEND_URL_TEMPLATE.format(token=bot_token)
    chunks = build_telegram_chunks(markdown_text, max_len=max_len)
    logger.info("Sending digest to Telegram in %d message part(s)", len(chunks))

    for idx, (html_chunk, plain_chunk) in enumerate(chunks, start=1):
        resp = _post_telegram_message(url, chat_id, html_chunk, parse_mode="HTML")
        if resp.ok:
            continue

        # Fallback to plain text if Telegram rejects HTML entities/markup
        if resp.status_code == 400:
            logger.warning(
                "Telegram HTML parse failed on part %d/%d (HTTP 400); retrying as plain text",
                idx,
                len(chunks),
            )
            fallback_resp = _post_telegram_message(
                url, chat_id, plain_chunk, parse_mode=None
            )
            if fallback_resp.ok:
                continue
            raise RuntimeError(
                f"Telegram plain fallback failed on part {idx}/{len(chunks)} "
                f"(HTTP {fallback_resp.status_code}): {truncate_text(fallback_resp.text, 300)}"
            )

        raise RuntimeError(
            f"Telegram API error on part {idx}/{len(chunks)} "
            f"(HTTP {resp.status_code}): {truncate_text(resp.text, 300)}"
        )

    logger.info("Telegram delivery completed successfully")


def send_telegram_error_alert(
    bot_token: str,
    chat_id: str,
    reason: str,
) -> None:
    """Send a short plain-text service notification to Telegram when digest generation fails."""
    url = TELEGRAM_SEND_URL_TEMPLATE.format(token=bot_token)
    short_reason = truncate_text(reason, 800) or "Неизвестная ошибка"
    text = f"⚠️ AI Digest: сбой генерации дайджеста.\nПричина: {short_reason}"
    try:
        resp = _post_telegram_message(url, chat_id, text, parse_mode=None)
        if not resp.ok:
            logger.warning(
                "Failed to send Telegram error alert (HTTP %d): %s",
                resp.status_code,
                truncate_text(resp.text, 200),
            )
    except requests.RequestException as exc:
        logger.warning("Failed to send Telegram error alert: %s", exc)


def main() -> int:
    load_dotenv(BASE_DIR / ".env")

    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_api_key:
        logger.error("GEMINI_API_KEY is not set; aborting.")
        return 1

    gemini_model = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
    tg_bot_token = os.getenv("TG_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TG_CHAT_ID", "").strip()

    try:
        config = load_config(CONFIG_PATH)
        github_cfg = config.get("github", {})
        reddit_cfg = config.get("reddit", {})
        telegram_cfg = config.get("telegram", {})
        rss_feeds = config.get("rss_feeds") or []
        max_rss_items = int(config.get("max_rss_items", 10))
        max_rss_item_chars = int(config.get("max_rss_item_chars", 1500))

        state = load_state(STATE_PATH)
        seen_reddit = {
            sub: set(ids) for sub, ids in state.get("reddit", {}).items()
        }

        user_agent = (
            config.get("user_agent")
            or reddit_cfg.get("user_agent")
            or DEFAULT_USER_AGENT
        )
        releases = fetch_github_releases(
            repos=github_cfg.get("repos", []),
            user_agent=user_agent,
            max_body_chars=int(github_cfg.get("max_release_body_chars", 6000)),
        )
        posts = fetch_reddit_posts(reddit_cfg, seen_ids_by_sub=seen_reddit)
        rss_items = fetch_rss_feeds(
            rss_feeds=rss_feeds,
            user_agent=user_agent,
            max_items=max_rss_items,
            max_summary_chars=max_rss_item_chars,
            request_delay=float(reddit_cfg.get("request_delay_seconds", 2.0)),
        )

        new_releases, new_posts, new_rss = filter_new_items(
            releases, posts, rss_items, state
        )

        logger.info(
            "Collected %d GitHub / %d Reddit / %d RSS items; new after state filter: %d GitHub / %d Reddit / %d RSS",
            len(releases),
            len(posts),
            len(rss_items),
            len(new_releases),
            len(new_posts),
            len(new_rss),
        )

        if not new_releases and not new_posts and not new_rss:
            logger.info(
                "No new items found across GitHub, Reddit, or RSS; skipping Gemini API and Telegram."
            )
            return 0

        report_date = datetime.now().strftime("%Y-%m-%d")
        system_prompt, user_prompt = build_gemini_prompts(
            report_date, new_releases, new_posts, new_rss
        )
        digest_md = generate_digest(
            api_key=gemini_api_key,
            model=gemini_model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

        save_report(report_date, digest_md)

        if tg_bot_token and tg_chat_id:
            max_tg_len = int(telegram_cfg.get("max_message_length", 4096))
            send_telegram_digest(
                bot_token=tg_bot_token,
                chat_id=tg_chat_id,
                markdown_text=digest_md,
                max_len=max_tg_len,
            )
        else:
            logger.info("TG_BOT_TOKEN or TG_CHAT_ID is empty; skipping Telegram send.")

        update_state(state, new_releases, new_posts, new_rss)
        save_state(state, STATE_PATH)
    except Exception as exc:
        logger.error("Digest generation failed: %s", exc)
        if tg_bot_token and tg_chat_id:
            send_telegram_error_alert(tg_bot_token, tg_chat_id, str(exc))
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
