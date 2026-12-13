"""X Likes GraphQL payload parser and data models."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from archiver.errors import LikesDataUnavailableError


@dataclass(frozen=True)
class Media:
    source_url: str
    kind: str
    extension: str


@dataclass(frozen=True)
class Tweet:
    post_id: str
    author_id: str
    author_handle: str
    text: str
    created_at: str
    post_url: str
    media: tuple[Media, ...]
    author_name: str = ""


@dataclass(frozen=True)
class DownloadReceipt:
    """Details recorded only after an atomic media download succeeds."""

    sha256: str
    byte_size: int
    content_type: str


@dataclass(frozen=True)
class ArchiveVerification:
    indexed: int
    verified: int
    missing: int
    mismatched: int
    failed: int


def sanitize_component(value: str, fallback: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(". ")
    return (value or fallback)[:100]


def readable_author_folder_name(author_name: str, author_handle: str) -> str:
    """Build a Windows-safe, human-readable publisher folder label."""
    handle = sanitize_component(author_handle, "unknown")
    display = sanitize_component(author_name, "")
    if display and display.casefold() != handle.casefold():
        return f"{display} (@{handle})"
    return f"@{handle}"


def original_image_url(url: str) -> str:
    """Ask pbs.twimg.com for an original image without changing its format."""
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["name"] = "orig"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))


def extension_from_url(url: str, default: str) -> str:
    path = urlsplit(url).path
    extension = Path(path).suffix.lower().lstrip(".")
    if extension in {"jpg", "jpeg", "png", "webp", "gif", "mp4", "mov"}:
        return "jpg" if extension == "jpeg" else extension
    query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    fmt = query.get("format", "").lower()
    return fmt if fmt in {"jpg", "png", "webp", "gif", "mp4"} else default


def unwrap_result(value: Any) -> Any:
    """Unwrap GraphQL visibility/tweet result containers until reaching a Tweet."""
    current = value
    while isinstance(current, dict) and current.get("__typename") in {
        "TweetWithVisibilityResults",
        "TweetTombstone",
    }:
        current = current.get("tweet") or current.get("tweet_results", {}).get("result")
    return current


def unwrap_user_result(value: Any) -> dict[str, Any]:
    """Unwrap the user-result envelopes X uses around an author profile."""
    current = value
    for _ in range(6):
        if not isinstance(current, dict):
            return {}
        nested = current.get("user")
        if not isinstance(nested, dict):
            nested = current.get("user_results", {}).get("result")
        if current.get("__typename") in {
            "UserWithVisibilityResults",
            "UserUnavailable",
            "UserResults",
        } and isinstance(nested, dict):
            current = nested
            continue
        return current
    return current if isinstance(current, dict) else {}


def author_profile_from_tweet_node(node: dict[str, Any], tweet_legacy: dict[str, Any]) -> tuple[str, str, str]:
    """Return immutable author ID, handle, and display name from one Tweet."""
    raw_user = (
        node.get("core", {})
        .get("user_results", {})
        .get("result", {})
    )
    user = unwrap_user_result(raw_user)
    user_legacy = user.get("legacy", {}) if isinstance(user.get("legacy"), dict) else {}
    user_core = user.get("core", {}) if isinstance(user.get("core"), dict) else {}

    def first_text(*values: Any) -> str:
        for value in values:
            text = str(value or "").strip()
            if text:
                return text
        return ""

    author_id = first_text(
        user.get("rest_id"),
        user_legacy.get("id_str"),
        user_core.get("id_str"),
        tweet_legacy.get("user_id_str"),
        "unknown",
    )
    author_handle = first_text(
        user_legacy.get("screen_name"),
        user_core.get("screen_name"),
        user.get("screen_name"),
        user_core.get("username"),
        user.get("username"),
        author_id,
    )
    author_name = first_text(
        user_legacy.get("name"),
        user_core.get("name"),
        user.get("name"),
        user_core.get("display_name"),
        user.get("display_name"),
    )
    return author_id, author_handle, author_name


def find_liked_tweet_nodes(value: Any) -> Iterable[dict[str, Any]]:
    """Yield only root timeline items from a Likes response, in display order."""
    seen_objects: set[int] = set()
    seen_posts: set[str] = set()

    def walk(node: Any) -> Iterable[dict[str, Any]]:
        if isinstance(node, dict):
            node_id = id(node)
            if node_id in seen_objects:
                return
            seen_objects.add(node_id)
            candidate = None
            for container_key in ("itemContent", "content"):
                container = node.get(container_key)
                if isinstance(container, dict):
                    tweet_results = container.get("tweet_results")
                    if isinstance(tweet_results, dict):
                        candidate = tweet_results.get("result")
                        break
            unwrapped = unwrap_result(candidate)
            if (
                isinstance(unwrapped, dict)
                and unwrapped.get("__typename") == "Tweet"
                and isinstance(unwrapped.get("legacy"), dict)
                and str(unwrapped.get("rest_id", ""))
            ):
                post_id = str(unwrapped["rest_id"])
                if post_id not in seen_posts:
                    seen_posts.add(post_id)
                    yield unwrapped
            for child in node.values():
                yield from walk(child)
        elif isinstance(node, list):
            for child in node:
                yield from walk(child)

    yield from walk(value)


def tweet_from_node(node: dict[str, Any]) -> Tweet | None:
    legacy = node.get("legacy")
    if not isinstance(legacy, dict):
        return None
    post_id = str(node.get("rest_id") or legacy.get("id_str") or "")
    if not post_id:
        return None

    author_id, author_handle, author_name = author_profile_from_tweet_node(node, legacy)

    note_text = (
        node.get("note_tweet", {})
        .get("note_tweet_results", {})
        .get("result", {})
        .get("text")
    )
    text = str(note_text or legacy.get("full_text") or "")
    media_container = legacy.get("extended_entities") or legacy.get("entities") or {}
    media_list = media_container.get("media", []) if isinstance(media_container, dict) else []
    media: list[Media] = []
    seen_urls: set[str] = set()

    for item in media_list:
        if not isinstance(item, dict):
            continue
        media_type = item.get("type")
        if media_type == "photo":
            source = item.get("media_url_https") or item.get("media_url")
            if source:
                source = original_image_url(str(source))
                if source not in seen_urls:
                    seen_urls.add(source)
                    media.append(Media(source, "image", extension_from_url(source, "jpg")))
        elif media_type in {"video", "animated_gif"}:
            variants = item.get("video_info", {}).get("variants", [])
            mp4_variants = [
                variant
                for variant in variants
                if isinstance(variant, dict)
                and variant.get("content_type") == "video/mp4"
                and variant.get("url")
            ]
            if mp4_variants:
                best = max(mp4_variants, key=lambda v: int(v.get("bitrate", 0) or 0))
                source = str(best["url"])
                if source not in seen_urls:
                    seen_urls.add(source)
                    media.append(Media(source, "video", "mp4"))

    return Tweet(
        post_id=post_id,
        author_id=author_id,
        author_handle=author_handle,
        text=text,
        created_at=str(legacy.get("created_at") or ""),
        post_url=f"https://x.com/{author_handle}/status/{post_id}",
        media=tuple(media),
        author_name=author_name,
    )


def parse_likes_response(payload: Any) -> list[Tweet]:
    posts: list[Tweet] = []
    seen: set[str] = set()
    for node in find_liked_tweet_nodes(payload):
        tweet = tweet_from_node(node)
        if tweet and tweet.post_id not in seen:
            seen.add(tweet.post_id)
            posts.append(tweet)
    return posts


def is_user_timeline_payload(payload: Any) -> bool:
    """True for per-user timeline payloads (data.user…), False for home feed.

    X no longer exposes readable GraphQL operation names, so the likes page
    is identified by content. Home-timeline and guide payloads carry other
    root keys and must never be mixed into the likes archive.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or "home" in data:
        return False
    return "user" in data or any(key.startswith("user_result") for key in data)


# X's current front end ships the first screen of a timeline as double-escaped
# JSON inside the main document response body, and the DOM is hydrated without
# keeping that payload. These patterns read the embedded tweet records.
_EMBED_RECORD_RE = re.compile(
    r'\\"created_at_ms\\":(\d+),\\"display_text_range\\":\[\d+,\d+\],'
    r'\\"full_text\\":\\"((?:\\.|[^"\\])*?)\\",\\"hashtag_entities'
)
_EMBED_CORE_RE = re.compile(
    r'\\"core\\":{\\"created_at_ms\\":\d+,\\"name\\":\\"((?:\\.|[^"\\])*?)\\",'
    r'\\"screen_name\\":\\"([A-Za-z0-9_]{1,20})\\"'
)
_EMBED_SCREEN_NAME_RE = re.compile(r'\\"screen_name\\":\\"([A-Za-z0-9_]{1,20})\\"')
_EMBED_TID_RE = re.compile(r'\\"edit_tweet_ids\\":\[([^\]]+)\]')
_EMBED_USER_ID_RE = re.compile(r'\\"user_id_str\\":\\"(\d+)\\"')
_EMBED_PHOTO_RE = re.compile(
    r'media_url_https\\?":\\?"(https://pbs\.twimg\.com/media/[^"\\]+)'
)
_EMBED_VARIANTS_BLOCK_RE = re.compile(r'variants\\?":\[(.*?)\]', re.S)
_EMBED_VIDEO_RE = re.compile(
    r'bitrate\\?":(\d+),\\?"content_type\\?":\\?"video/mp4\\?",\\?"url\\?":\\?"([^"\\]+)'
)
_EMBED_NOTE_RE = re.compile(
    r'\\"note_tweet_results\\":{\\"id\\":\\"[^"\\]+\\",\\"result\\":{'
    r'.*?\\"text\\":\\"((?:\\.|[^"\\])*?)\\"', re.S
)
_EMBED_QUOTE_RE = re.compile(
    r'\\"quoted_status_permalink\\":{\\"expanded\\":\\"https://(?:twitter|x)\.com/'
    r'([A-Za-z0-9_]{1,20})/status/(\d+)\\"'
)
_EMBED_QUOTED_RESULT_TID_RE = re.compile(
    r'\\"(?:nested_)?quoted_tweet_results\\":{\\"id\\":\\"[^"\\]+\\",\\"rest_id\\":\\"(\d+)\\"'
)


def _decode_embedded_string(raw_val: str) -> str:
    """Strings inside the main-document payload are JSON-escaped twice."""
    try:
        once = json.loads(f'"{raw_val}"')
    except ValueError:
        return raw_val
    try:
        return json.loads(f'"{once}"')
    except ValueError:
        return once


def _embedded_created_at(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%a %b %d %H:%M:%S %z %Y"
    )


def embedded_likes_from_body(body: str) -> list[Tweet]:
    """Extract the first screen of liked posts embedded in the main document.

    The document payload no longer exposes a readable GraphQL operation name,
    so this is the only source for timeline page one. Records that are quoted
    content of another record (quoted_status_permalink or quoted_tweet_results)
    never become standalone likes.
    """
    if not body or '\\"full_text\\":\\"' not in body:
        return []
    matches = list(_EMBED_RECORD_RE.finditer(body))
    core_matches = list(_EMBED_CORE_RE.finditer(body))
    sn_matches = list(_EMBED_SCREEN_NAME_RE.finditer(body))
    core_idx = 0
    sn_idx = 0
    prev_start = 0
    last_core: re.Match[str] | None = None
    last_sn: re.Match[str] | None = None
    records: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        segment_end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        segment = body[match.start():segment_end]

        slice_core: re.Match[str] | None = None
        while core_idx < len(core_matches) and core_matches[core_idx].end() <= match.start():
            last_core = core_matches[core_idx]
            if last_core.start() >= prev_start:
                slice_core = last_core
            core_idx += 1

        slice_sn: re.Match[str] | None = None
        while sn_idx < len(sn_matches) and sn_matches[sn_idx].end() <= match.start():
            last_sn = sn_matches[sn_idx]
            if last_sn.start() >= prev_start:
                slice_sn = last_sn
            sn_idx += 1

        prev_start = match.end()

        author = ""
        author_name = ""
        if slice_core is not None:
            author = slice_core.group(2)
            author_name = _decode_embedded_string(slice_core.group(1))
        elif slice_sn is not None:
            author = slice_sn.group(1)
        elif last_core is not None:
            author = last_core.group(2)
            author_name = _decode_embedded_string(last_core.group(1))
        elif last_sn is not None:
            author = last_sn.group(1)

        tid_match = _EMBED_TID_RE.search(segment)
        tid_ids = re.findall(r"\d+", tid_match.group(1)) if tid_match else []
        if not author or not tid_ids:
            continue
        post_id = tid_ids[-1]

        if not author_name:
            for j in range(core_idx - 1, -1, -1):
                if core_matches[j].group(2).lower() == author.lower():
                    author_name = _decode_embedded_string(core_matches[j].group(1))
                    break
        # user_id_str serializes after full_text, so it lives in this record's
        # own segment, not in the preceding body.
        user_id_match = _EMBED_USER_ID_RE.search(segment)
        user_id = user_id_match.group(1) if user_id_match else ""

        note = _EMBED_NOTE_RE.search(segment)
        text = _decode_embedded_string(note.group(1) if note else match.group(2))

        media: list[Media] = []
        seen_urls: set[str] = set()
        for photo_match in _EMBED_PHOTO_RE.finditer(segment):
            source = original_image_url(_decode_embedded_string(photo_match.group(1)))
            if source not in seen_urls:
                seen_urls.add(source)
                media.append(Media(source, "image", extension_from_url(source, "jpg")))
        variant_blocks = _EMBED_VARIANTS_BLOCK_RE.findall(segment)
        if variant_blocks:
            for block in variant_blocks:
                variants = [
                    (int(bitrate), _decode_embedded_string(url))
                    for bitrate, url in _EMBED_VIDEO_RE.findall(block)
                ]
                if variants:
                    best_url = max(variants, key=lambda variant: variant[0])[1]
                    if best_url not in seen_urls:
                        seen_urls.add(best_url)
                        media.append(Media(best_url, "video", "mp4"))
        else:
            variants = [
                (int(bitrate), _decode_embedded_string(url))
                for bitrate, url in _EMBED_VIDEO_RE.findall(segment)
            ]
            if variants:
                best_url = max(variants, key=lambda variant: variant[0])[1]
                if best_url not in seen_urls:
                    seen_urls.add(best_url)
                    media.append(Media(best_url, "video", "mp4"))

        quote_match = _EMBED_QUOTE_RE.search(segment)
        records.append(
            {
                "post_id": post_id,
                "author": author,
                "author_id": user_id or author,
                "author_name": author_name,
                "text": text,
                "created_at": _embedded_created_at(int(match.group(1))),
                "media": tuple(media),
                "quote_id": quote_match.group(2) if quote_match else "",
            }
        )

    quoted_ids = {record["quote_id"] for record in records if record["quote_id"]}
    quoted_ids.update(_EMBED_QUOTED_RESULT_TID_RE.findall(body))

    tweets: list[Tweet] = []
    seen_posts: set[str] = set()
    for record in records:
        post_id = record["post_id"]
        if post_id in quoted_ids or post_id in seen_posts:
            continue
        seen_posts.add(post_id)
        tweets.append(
            Tweet(
                post_id=post_id,
                author_id=record["author_id"],
                author_handle=record["author"],
                text=record["text"],
                created_at=record["created_at"],
                post_url=f"https://x.com/{record['author']}/status/{post_id}",
                media=record["media"],
                author_name=record["author_name"],
            )
        )
    return tweets


def likes_response_has_known_structure(payload: Any) -> bool:
    """Weak structural signal that a Likes response keeps the known envelope."""

    def walk(node: Any, depth: int) -> bool:
        if depth > 40:
            return False
        if isinstance(node, dict):
            if "instructions" in node or "entries" in node:
                return True
            return any(walk(child, depth + 1) for child in node.values())
        if isinstance(node, list):
            return any(walk(child, depth + 1) for child in node)
        return False

    return walk(payload, 0)


def empty_timeline_error(likes_pages: dict[int, list[Tweet]], parse_failures: int) -> Exception | None:
    """Decide what an empty merged timeline means for the run outcome."""
    if parse_failures:
        return LikesDataUnavailableError()
    if not likes_pages:
        return RuntimeError(
            "没有获得点赞数据。请确认用户名正确、会话仍登录，并在浏览器窗口中能看到点赞列表。"
        )
    return None


def merge_likes_pages(pages: dict[int, list[Tweet]]) -> list[Tweet]:
    """Merge paginated Likes responses by request order, preserving page order."""
    merged: list[Tweet] = []
    seen: set[str] = set()
    for sequence in sorted(pages):
        for tweet in pages[sequence]:
            if tweet.post_id not in seen:
                seen.add(tweet.post_id)
                merged.append(tweet)
    return merged
