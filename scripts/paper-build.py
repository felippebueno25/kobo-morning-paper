#!/usr/bin/env python3
"""Build a dated daily EPUB newspaper for KOReader and publish it to Calibre / OPDS.

Pipeline:
  1. Fetch + extract any new URLs from queue.txt (and pinned.txt) via trafilatura
     into <data_dir>/articles/<slug>.json.
  2. Select fresh articles for today's dated edition (excluding articles already
     published in earlier editions, while preserving same-day articles on rebuilds
     and always honoring pinned.txt).
  3. Generate an NYT-style Pillow cover (cover.jpg) and build a native HTML/CSS
     EPUB optimized for KOReader's CREngine (reflowable typography, night-mode
     safe, embedded lead/secondary photos, clean navigation, no Kobo hacks).
  4. Publish the dated edition via native calibredb (add or same-day replace),
     prune editions older than max_editions, and optionally attach it to a named
     Calibre-Web shelf in app.db.

Usage:
  python scripts/paper-build.py
  python scripts/paper-build.py --dry-build DIR
  python scripts/paper-build.py --date 2026-11-26
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests
import trafilatura
from ebooklib import epub
from trafilatura.utils import decode_file

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_config import (  # noqa: E402
    CFG,
    DATA_DIR,
    find_calibredb,
    fmt_long_date,
    fmt_short_date,
    get_strings,
    load,
    slugify,
    write_atomic_json,
)
from paper_translate import translate_article  # noqa: E402

BASE = DATA_DIR
QUEUE = BASE / "queue.txt"
PINNED = BASE / "pinned.txt"
ARTICLES = BASE / "articles"
EDITIONS_DIR = BASE / "editions"
EDITIONS_FILE = BASE / "editions.json"
SEEN_FILE = BASE / "seen_urls.json"
LATEST_EPUB = BASE / "latest.epub"
COVER_OUT = BASE / "cover.jpg"
LOG = BASE / "build.log"
FONTS = BASE / "fonts"
MAST_FONT = str(FONTS / CFG["masthead_font"])
SERIF_B = str(FONTS / CFG["serif_bold_font"])
SERIF_R = str(FONTS / CFG["serif_regular_font"])

WORDS_PER_MIN = 200
CAP_MINUTES = 0  # 0 = full article text always

ARTICLE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


def configure_paths(base_dir: Path, cfg: dict[str, Any] | None = None) -> None:
    """Re-point module paths to a target data directory (used by CLI and tests)."""
    global BASE, QUEUE, PINNED, ARTICLES, EDITIONS_DIR, EDITIONS_FILE, SEEN_FILE
    global LATEST_EPUB, COVER_OUT, LOG, FONTS, MAST_FONT, SERIF_B, SERIF_R
    cfg = cfg or CFG
    BASE = Path(base_dir).expanduser()
    QUEUE = BASE / "queue.txt"
    PINNED = BASE / "pinned.txt"
    ARTICLES = BASE / "articles"
    EDITIONS_DIR = BASE / "editions"
    EDITIONS_FILE = BASE / "editions.json"
    SEEN_FILE = BASE / "seen_urls.json"
    LATEST_EPUB = BASE / "latest.epub"
    COVER_OUT = BASE / "cover.jpg"
    LOG = BASE / "build.log"
    fonts_cfg = Path(cfg.get("fonts_dir", "fonts")).expanduser()
    FONTS = fonts_cfg if fonts_cfg.is_absolute() else BASE / fonts_cfg
    MAST_FONT = str(FONTS / cfg.get("masthead_font", "UnifrakturMaguntia-Book.ttf"))
    SERIF_B = str(FONTS / cfg.get("serif_bold_font", "PT_Serif-Web-Bold.ttf"))
    SERIF_R = str(FONTS / cfg.get("serif_regular_font", "PT_Serif-Web-Regular.ttf"))


configure_paths(DATA_DIR, CFG)


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def reading_minutes(words: int) -> int:
    return max(1, round(words / WORDS_PER_MIN))


def _text_words(html_text: str) -> int:
    import lxml.html

    try:
        return len(lxml.html.fromstring(html_text).text_content().split())
    except Exception:
        return len(re.sub(r"<[^>]+>", " ", html_text or "").split())


def _continue_link(url: str, domain: str, lang: str = "pt-BR") -> str:
    strings = get_strings(lang)
    prefix = strings["truncated_prefix"].format(n=CAP_MINUTES)
    cont = strings["continue_at"].format(domain=html_lib.escape(domain))
    return (
        f"<p class='continue-link'><em>{html_lib.escape(prefix)} "
        f"<a href='{html_lib.escape(url, quote=True)}'>{cont}</a></em></p>"
    )


def truncate_html(html_text: str, cap_words: int, url: str, domain: str) -> str:
    import lxml.html
    from lxml.html import tostring

    try:
        root = lxml.html.fromstring(html_text)
    except Exception:
        words = re.sub(r"<[^>]+>", " ", html_text).split()
        if len(words) <= cap_words:
            return html_text
        return f"<p>{' '.join(words[:cap_words])} \u2026</p>{_continue_link(url, domain)}"
    body = root.body if root.tag == "html" and root.body is not None else root
    children = list(body.iterchildren())
    kept, count = [], 0
    for el in children:
        w = len((el.text_content() or "").split())
        if kept and count + w > cap_words:
            break
        kept.append(el)
        count += w
    if kept and len(kept) < len(children):
        parts = [tostring(el, encoding="unicode") for el in kept]
        parts.append(_continue_link(url, domain))
        return "".join(parts)
    words = body.text_content().split()
    if len(words) <= cap_words:
        return html_text
    return f"<p>{' '.join(words[:cap_words])} \u2026</p>{_continue_link(url, domain)}"


def read_url_file(path: Path) -> list[str]:
    if not path.exists():
        return []
    seen, out = set(), []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        item = line.strip()
        if item and not item.startswith("#") and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def read_queue() -> list[str]:
    return read_url_file(QUEUE)


def read_pinned() -> set[str]:
    return set(read_url_file(PINNED))


class ArticleFailure(Exception):
    """Reason suitable for per-URL logs and run summaries."""


def _declared_date(downloaded: str) -> str | None:
    """Prefer publisher-declared publish dates over heuristic extraction."""
    patterns = (
        r'<meta[^>]+property=["\']article:published_time["\'][^>]+content=["\'](\d{4}-\d{2}-\d{2})',
        r'<meta[^>]+content=["\'](\d{4}-\d{2}-\d{2})[^"\']*["\'][^>]+property=["\']article:published_time["\']',
        r'"datePublished"\s*:\s*["\'](\d{4}-\d{2}-\d{2})',
    )
    for pattern in patterns:
        match = re.search(pattern, downloaded, re.I)
        if match:
            return match.group(1)
    return None


_BOILERPLATE_START_RE = re.compile(
    r"^(?:"
    r"author,\s+.{0,180}(?:published|tempo de leitura)|"
    r"(?:listen to this (?:essay|article)|ouça este (?:ensaio|artigo))\b|"
    r"(?:tempo de leitura|reading time)\s*:\s*\d+|"
    r"(?:quer receber|assine a newsletter|subscribe to our|sign up for our|enjoying\s+\w+\?\s+subscribe)\b"
    r")",
    re.I,
)
_BOILERPLATE_END_RE = re.compile(
    r"^(?:"
    r"(?:gostando d[oa]|enjoying|like what you|support us|apoie nosso|faça uma doação|make a donation|become a (?:friend|member|supporter)|subscribe to our|assine nosso boletim)\b"
    r")",
    re.I,
)


def _norm_compare(text: str) -> str:
    return re.sub(r"[^a-z0-9\u00c0-\u024f\u4e00-\u9fff]+", "", (text or "").lower())


def _clean_title(title: str) -> str:
    """Strip generic trailing ' - Site Name' or ' | Site Name' brand suffixes."""
    cleaned = " ".join((title or "").split()).strip()
    if not cleaned:
        return cleaned
    match = re.match(r"^(.{18,}?)\s+(?:\||-|–|—)\s+([^|\-–—]{2,36})$", cleaned)
    if match:
        head, tail = match.group(1).strip(), match.group(2).strip()
        if len(tail.split()) <= 4 and not re.search(r"[.?!]$", tail):
            return head
    return cleaned


def _clean_article_html(html_text: str, title: str = "", base_url: str = "") -> str:
    """Generic site-agnostic HTML cleanup: resolve img URLs, drop duplicate H1 & boilerplate."""
    if not html_text:
        return html_text
    try:
        import lxml.html
        from lxml.html import tostring

        wrapper = lxml.html.fromstring(f"<div>{html_text}</div>")
    except Exception:
        return html_text

    # Resolve relative or lazy-loaded image URLs.
    for img in wrapper.xpath(".//img"):
        src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-lazy-src")
            or img.get("data-original")
            or ""
        ).strip()
        if src.startswith("data:") and img.get("data-src"):
            src = img.get("data-src", "").strip()
        if src and base_url and not src.startswith(("http://", "https://", "data:", "images/")):
            src = urljoin(base_url, src)
        if src:
            img.set("src", src)

    norm_title = _norm_compare(title)
    children = list(wrapper)

    # Drop leading H1/H2 if it repeats the article headline.
    if children and isinstance(children[0].tag, str) and children[0].tag.lower() in ("h1", "h2"):
        h_text = _norm_compare(children[0].text_content() or "")
        if h_text and norm_title and (h_text == norm_title or h_text in norm_title or norm_title in h_text):
            wrapper.remove(children[0])
            children = list(wrapper)

    # Drop generic leading metadata / audio / newsletter CTA paragraphs (up to first 3 elements).
    for el in list(children[:3]):
        if el.xpath(".//img"):
            continue
        txt = " ".join((el.text_content() or "").split()).strip()
        if not txt:
            wrapper.remove(el)
            continue
        if len(txt) <= 280 and _BOILERPLATE_START_RE.search(txt):
            wrapper.remove(el)

    # Drop generic trailing donation / newsletter CTA paragraphs (last 2 elements).
    for el in list(wrapper)[-2:]:
        if el.xpath(".//img"):
            continue
        txt = " ".join((el.text_content() or "").split()).strip()
        if txt and len(txt) <= 280 and _BOILERPLATE_END_RE.search(txt):
            wrapper.remove(el)

    parts: list[str] = []
    if wrapper.text and wrapper.text.strip():
        parts.append(wrapper.text)
    for child in wrapper:
        parts.append(tostring(child, encoding="unicode"))
    return "".join(parts)


def _first_html_image(html_text: str) -> str | None:
    match = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', html_text or "", re.I)
    return match.group(1) if match else None


def _extract_from_rss_fallback(url: str, candidate: dict[str, Any], include_images: bool) -> dict[str, Any] | None:
    rss_html = str(candidate.get("content_html") or "").strip()
    if len(rss_html) < 1200:
        return None
    extracted = trafilatura.extract(
        f"<html><body><article>{rss_html}</article></body></html>",
        output_format="html",
        include_links=False,
        include_images=include_images,
        favor_precision=True,
        deduplicate=True,
        with_metadata=False,
    )
    body_html = extracted or rss_html
    title = _clean_title(str(candidate.get("title") or url))[:200]
    body_html = _clean_article_html(body_html, title=title, base_url=url)
    if _text_words(body_html) < 80:
        return None
    domain = urlparse(url).netloc.replace("www.", "")
    pub_date = str(candidate.get("published") or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "url": url,
        "title": title,
        "domain": domain,
        "published": pub_date,
        "saved": datetime.now(timezone.utc).isoformat(),
        "image": _first_html_image(body_html),
        "html": body_html,
    }


def extract_article(
    url: str,
    *,
    candidate: dict[str, Any] | None = None,
    include_images: bool = True,
) -> dict[str, Any]:
    """Fetch + extract one article as clean HTML (with optional images and RSS fallback)."""
    downloaded = None
    fetch_err: str | None = None
    try:
        with requests.get(
            url,
            timeout=30,
            headers={
                "User-Agent": ARTICLE_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as response:
            if response.status_code in (401, 403, 429):
                fetch_err = f"blocked (HTTP {response.status_code})"
            elif not 200 <= response.status_code < 300:
                fetch_err = f"fetch error (HTTP {response.status_code})"
            else:
                downloaded = decode_file(response.content)
    except requests.RequestException as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        fetch_err = f"fetch error ({reason})"

    if fetch_err or not downloaded:
        if candidate:
            fallback = _extract_from_rss_fallback(url, candidate, include_images=include_images)
            if fallback:
                log(f"rss fallback used ({fetch_err}): {url}")
                return fallback
        raise ArticleFailure(fetch_err or "empty response")

    body_html = trafilatura.extract(
        downloaded,
        output_format="html",
        include_links=False,
        include_images=include_images,
        favor_precision=True,
        deduplicate=True,
        with_metadata=False,
    )
    if not body_html:
        if candidate:
            fallback = _extract_from_rss_fallback(url, candidate, include_images=include_images)
            if fallback:
                log(f"rss fallback used (no html extracted): {url}")
                return fallback
        raise ArticleFailure("no content extracted")

    meta = trafilatura.extract_metadata(downloaded)
    raw_title = (getattr(meta, "title", None) or url) if meta else url
    title = _clean_title(raw_title)[:200]
    body_html = _clean_article_html(body_html, title=title, base_url=url)
    guessed = getattr(meta, "date", None) if meta else None
    declared = _declared_date(downloaded)
    pub_date = declared or guessed or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if declared and guessed and not str(guessed).startswith(declared):
        log(f"date: using declared {declared} over extracted {guessed} for {url}")
    domain = urlparse(url).netloc.replace("www.", "")
    image = getattr(meta, "image", None) if meta else None
    if not image:
        match = re.search(
            r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)',
            downloaded,
            re.I,
        )
        if not match:
            match = re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)',
                downloaded,
                re.I,
            )
        image = match.group(1) if match else None
    if image and not image.startswith(("http://", "https://")):
        image = urljoin(url, image)
    if not image:
        image = _first_html_image(body_html)
    return {
        "url": url,
        "title": title,
        "domain": domain,
        "published": pub_date,
        "saved": datetime.now(timezone.utc).isoformat(),
        "image": image,
        "html": body_html,
    }


def _load_candidates_map() -> dict[str, dict[str, Any]]:
    cand_file = BASE / "candidates.json"
    if not cand_file.exists():
        return {}
    try:
        raw = json.loads(cand_file.read_text(encoding="utf-8-sig"))
        return {
            str(c["url"]): c
            for c in (raw.get("candidates") or [])
            if isinstance(c, dict) and c.get("url")
        }
    except (OSError, ValueError):
        return {}


def store_new(urls: list[str], *, include_images: bool = True) -> tuple[int, list[tuple[str, str]]]:
    ARTICLES.mkdir(parents=True, exist_ok=True)
    candidates_map = _load_candidates_map()
    added, failed = 0, []
    for url in urls:
        path = ARTICLES / f"{slugify(url)}.json"
        if path.exists():
            continue
        try:
            art = extract_article(url, candidate=candidates_map.get(url), include_images=include_images)
        except ArticleFailure as exc:
            reason = str(exc)
        except Exception as exc:
            reason = f"extract error ({type(exc).__name__})"
        else:
            path.write_text(json.dumps(art, ensure_ascii=False), encoding="utf-8")
            added += 1
            log(f"stored: {art['title']} ({art['domain']})")
            continue
        failed.append((url, reason))
        log(f"{reason}: {url}")
    return added, failed


def _date_key(article: dict[str, Any]) -> str:
    match = re.match(r"(\d{4}-\d{2}-\d{2})", (article.get("published") or "").strip())
    return match.group(1) if match else (article.get("saved", "")[:10] or "0000-00-00")


def _fmt_date(article: dict[str, Any], lang: str = "pt-BR") -> str:
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", (article.get("published") or "").strip())
    if not match:
        return ""
    try:
        dt = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return fmt_short_date(dt, lang=lang)
    except ValueError:
        return match.group(0)


# --- Edition state ledger & seen-URL history --------------------------------------------

def load_editions_state(path: Path | None = None) -> dict[str, Any]:
    target = path or EDITIONS_FILE
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                data.setdefault("next_edition", 1)
                data.setdefault("editions", {})
                return data
        except (OSError, ValueError):
            pass
    return {"next_edition": 1, "editions": {}}


def save_editions_state(state: dict[str, Any], path: Path | None = None) -> None:
    write_atomic_json(path or EDITIONS_FILE, state)


def record_seen_urls(urls: list[str], edition_date: str, path: Path | None = None) -> None:
    target = path or SEEN_FILE
    existing: dict[str, str] = {}
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and isinstance(raw.get("urls"), dict):
                existing = {str(k): str(v) for k, v in raw["urls"].items()}
            elif isinstance(raw, list):
                existing = {str(u): edition_date for u in raw}
        except (OSError, ValueError):
            existing = {}
    for url in urls:
        existing.setdefault(url, edition_date)
    write_atomic_json(target, {"urls": existing})


def _normalize_pillar_label(raw: str, lang: str = "pt-BR") -> str:
    txt = (raw or "").strip()
    if not txt:
        return ""
    low = txt.lower()
    if lang.lower().startswith("pt"):
        if any(k in low for k in ("tech", "ai", "ia", "software", "engineering")):
            return "TECH & IA"
        if any(k in low for k in ("brasil", "brazil", "world", "mundo", "geopolit")):
            return "BRASIL & MUNDO"
        if any(k in low for k in ("hist", "philosoph", "ensaio", "essay", "society")):
            return "HISTÓRIA & ENSAIOS"
        if any(k in low for k in ("descobert", "eclectic", "wild", "cultur")):
            return "DESCOBERTAS"
    return txt.upper()[:28]


def _load_curation_map() -> dict[str, dict[str, Any]]:
    report_file = BASE / "curation_report.json"
    if not report_file.exists():
        return {}
    try:
        raw = json.loads(report_file.read_text(encoding="utf-8-sig"))
        out: dict[str, dict[str, Any]] = {}
        for rank, item in enumerate(raw.get("selected") or []):
            if isinstance(item, dict) and item.get("url"):
                out[str(item["url"])] = {
                    "rank": rank,
                    "pillar": str(item.get("pillar") or ""),
                    "reason": str(item.get("reason") or ""),
                }
        return out
    except (OSError, ValueError):
        return {}


def select_edition_articles(
    edition_date: str,
    state: dict[str, Any],
    *,
    max_age_days: int,
    min_words: int = 0,
    max_articles: int = 0,
    lang: str = "pt-BR",
    dry: bool = False,
) -> list[dict[str, Any]]:
    """Select fresh articles for `edition_date`, honoring curator ranking and caps."""
    arts: list[tuple[str, dict[str, Any]]] = []
    if ARTICLES.exists():
        for path in sorted(ARTICLES.glob("*.json")):
            try:
                art = json.loads(path.read_text(encoding="utf-8-sig"))
                slug = slugify(art["url"]) if art.get("url") else path.stem
                arts.append((slug, art))
            except (OSError, ValueError):
                continue

    ref_date = date.fromisoformat(edition_date)
    cutoff = (ref_date - timedelta(days=max_age_days)).isoformat()
    pinned = read_pinned()
    curation_map = {} if dry else _load_curation_map()
    candidates_map = {} if dry else _load_candidates_map()

    editions = state.get("editions", {})
    today_slugs = set(editions.get(edition_date, {}).get("slugs", []))
    earlier_slugs: set[str] = set()
    for ed_date, info in editions.items():
        if ed_date != edition_date:
            earlier_slugs.update(info.get("slugs", []))

    selected: list[dict[str, Any]] = []
    for slug, art in arts:
        url = art.get("url", "")
        is_pinned = url in pinned
        is_fresh = _date_key(art) >= cutoff
        is_today = slug in today_slugs

        if dry:
            keep = is_fresh or is_pinned
        elif is_today:
            keep = True
        elif is_pinned:
            keep = True
        elif slug in earlier_slugs:
            keep = False
        else:
            keep = is_fresh

        if keep and not dry and not is_pinned and not is_today and min_words > 0:
            words = _text_words(art.get("html") or "")
            if words < min_words:
                log(f"excluded short ({words}w < {min_words}w): {art.get('title', '')[:50]}")
                keep = False

        if keep:
            art_copy = dict(art)
            art_copy["_slug"] = slug
            art_copy["_pinned"] = is_pinned
            art_copy["_today"] = is_today
            cur = curation_map.get(url)
            if cur:
                art_copy["_rank"] = cur["rank"]
                art_copy["_pillar"] = _normalize_pillar_label(cur["pillar"], lang=lang)
                art_copy["_reason"] = cur["reason"]
            else:
                art_copy["_rank"] = None
                cand_pillar = (candidates_map.get(url) or {}).get("pillar", "")
                art_copy["_pillar"] = _normalize_pillar_label(cand_pillar, lang=lang)
                art_copy["_reason"] = ""
            selected.append(art_copy)
        elif not is_fresh and slug not in earlier_slugs:
            log(f"excluded stale ({_date_key(art)}, >{max_age_days}d): {art.get('title', '')[:50]}")

    # Curated picks first in Gemini rank order; unranked articles newest-first by date.
    curated_part = sorted([a for a in selected if a["_rank"] is not None], key=lambda a: a["_rank"])
    unranked_part = sorted(
        [a for a in selected if a["_rank"] is None],
        key=lambda a: (_date_key(a), a.get("title", "")),
        reverse=True,
    )
    ordered = curated_part + unranked_part

    if not dry and max_articles > 0:
        cap = max(max_articles, len(today_slugs))
        if len(ordered) > cap:
            kept: list[dict[str, Any]] = []
            for a in ordered:
                if a["_pinned"] or a["_today"] or len(kept) < cap:
                    kept.append(a)
            ordered = kept
    return ordered


# --- Images & Cover Generation ----------------------------------------------------------

def _font(path: str, size: int):
    from PIL import ImageFont

    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default(size)


def _fit_font(draw, text: str, font_path: str, max_w: int, start: int, floor: int):
    size = start
    while size > floor:
        font = _font(font_path, size)
        if draw.textlength(text, font=font) <= max_w:
            return font
        size -= 2
    return _font(font_path, floor)


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for word in words:
        candidate = (cur + " " + word).strip()
        if draw.textlength(candidate, font=font) <= max_w:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _download_image(url: str | None, *, grayscale: bool = True, allow_network: bool = True):
    if not url or not allow_network:
        return None
    from PIL import Image

    try:
        req = urllib.request.Request(url, headers={"User-Agent": ARTICLE_USER_AGENT})
        data = urllib.request.urlopen(req, timeout=10).read()
        img = Image.open(BytesIO(data))
        return img.convert("L").convert("RGB") if grayscale else img.convert("RGB")
    except Exception:
        return None


def _photo_score(url: str | None, *, allow_network: bool = True) -> float:
    im = _download_image(url, grayscale=False, allow_network=allow_network)
    if not im:
        return -1.0
    try:
        small = im.convert("RGB").resize((80, 80))
        pixels = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
        total = len(pixels) or 1
        counts = Counter((r >> 4, g >> 4, b >> 4) for r, g, b in pixels)
        top2 = sum(c for _, c in counts.most_common(2))
        return len(counts) * (1.0 - top2 / total)
    except Exception:
        return 0.0


def _has_prominent_face(url: str | None, cfg: dict[str, Any], *, allow_network: bool = True) -> bool:
    if not cfg.get("lead_image_avoid_faces", True):
        return False
    im = _download_image(url, grayscale=False, allow_network=allow_network)
    if not im:
        return False
    try:
        import cv2
        import numpy as np

        gray = cv2.cvtColor(np.array(im.convert("RGB")), cv2.COLOR_RGB2GRAY)
        height, width = gray.shape[:2]
        cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
        faces = cascade.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=6,
            minSize=(max(24, width // 14), max(24, height // 14)),
        )
        area = float(width * height) or 1.0
        return any((w * h) / area > 0.02 for (_x, _y, w, h) in faces)
    except Exception:
        return False


def _pick_visual_roles(
    articles: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    allow_network: bool = True,
) -> tuple[dict[str, Any] | None, bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Split articles into (lead, lead_photo_ok, secondary, roundup).

    When articles are curator-ranked, respects #1 curated pick as lead and prefers
    distinct domains for secondary highlights so the front page stays balanced.
    """
    facefree = [
        a for a in articles
        if a.get("image") and not _has_prominent_face(a.get("image"), cfg, allow_network=allow_network)
    ]
    ff_ids = {id(a) for a in facefree}
    has_curator_rank = bool(articles) and articles[0].get("_rank") is not None

    if has_curator_rank:
        lead = articles[0]
    else:
        lead = (
            next((a for a in facefree if _photo_score(a.get("image"), allow_network=allow_network) > 30), None)
            or (facefree[0] if facefree else None)
            or (articles[0] if articles else None)
        )
    lead_photo_ok = bool(lead) and id(lead) in ff_ids
    rest = [a for a in articles if a is not lead]

    # Prefer secondary photo stories from distinct domains (avoid stacking two stories from the same outlet).
    lead_domain = (lead or {}).get("domain", "")
    secondary: list[dict[str, Any]] = []
    used_domains = {lead_domain} if lead_domain else set()
    for art in rest:
        if len(secondary) >= 2:
            break
        if id(art) in ff_ids and art.get("domain") not in used_domains:
            secondary.append(art)
            used_domains.add(art.get("domain", ""))
    for art in rest:
        if len(secondary) >= 2:
            break
        if id(art) in ff_ids and art not in secondary:
            secondary.append(art)

    sec_ids = {id(a) for a in secondary}
    roundup = [a for a in rest if id(a) not in sec_ids]
    return lead, lead_photo_ok, secondary, roundup


def generate_cover(
    articles: list[dict[str, Any]],
    *,
    edition_date: str,
    edition_num: int,
    cfg: dict[str, Any],
    allow_network: bool = True,
) -> Path | None:
    """Render an NYT-style broadsheet cover JPEG for OPDS and KOReader cover browser."""
    from PIL import Image, ImageDraw, ImageOps

    try:
        width = int(cfg.get("cover_width", 1264))
        height = int(cfg.get("cover_height", 1680))
        margin = max(40, int(width * 0.047))
        grayscale = bool(cfg.get("cover_grayscale", True))
        paper_title = cfg["paper_title"]
        paper_tagline = cfg["paper_tagline"]

        black, gray = (18, 18, 18), (95, 95, 95)
        img = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(img)
        y = 46

        mast = _fit_font(draw, paper_title, MAST_FONT, width - 2 * margin, 150, 60)
        tw = draw.textlength(paper_title, font=mast)
        draw.text(((width - tw) / 2, y), paper_title, font=mast, fill=black)
        y += mast.getbbox("Tg")[3] + 28
        draw.line([(margin, y), (width - margin, y)], fill=black, width=3)
        draw.line([(margin, y + 7), (width - margin, y + 7)], fill=black, width=1)
        y += 22

        tag_font = _font(SERIF_R, 26)
        draw.text(((width - draw.textlength(paper_tagline, font=tag_font)) / 2, y), paper_tagline, font=tag_font, fill=gray)
        y += 46
        draw.line([(margin, y), (width - margin, y)], fill=black, width=1)
        y += 9

        small = _font(SERIF_R, 20)
        lang = str(cfg.get("language", "pt-BR"))
        strings = get_strings(lang)
        dateline = fmt_long_date(date.fromisoformat(edition_date), lang=lang)
        draw.text((margin, y), strings["vol_plain"].format(n=edition_num), font=small, fill=black)
        right_label = strings["daily_edition"]
        draw.text((width - margin - draw.textlength(right_label, font=small), y), right_label, font=small, fill=black)
        draw.text(((width - draw.textlength(dateline, font=small)) / 2, y), dateline, font=small, fill=black)
        y += 30
        draw.line([(margin, y), (width - margin, y)], fill=black, width=1)
        y += 26

        lead_art, lead_photo_ok, _sec, _rnd = _pick_visual_roles(articles, cfg, allow_network=allow_network)
        lead_img = _download_image(lead_art["image"], grayscale=grayscale, allow_network=allow_network) if (lead_art and lead_photo_ok) else None
        if lead_img and lead_art:
            bw, bh = width - 2 * margin, int((width - 2 * margin) * 0.52)
            lead_img = ImageOps.fit(lead_img, (bw, bh), Image.LANCZOS)
            img.paste(lead_img, (margin, y))
            y += bh + 8
            cap = _font(SERIF_R, 18)
            for line in _wrap(draw, lead_art["title"], cap, width - 2 * margin)[:1]:
                draw.text((margin, y), line, font=cap, fill=gray)
            y += 30

        hl = _font(SERIF_B, 33)
        sub = _font(SERIF_R, 20)
        for art in articles:
            if y > height - 130:
                break
            draw.line([(margin, y), (width - margin, y)], fill=black, width=1)
            y += 14
            for line in _wrap(draw, art["title"], hl, width - 2 * margin)[:3]:
                draw.text((margin, y), line, font=hl, fill=black)
                y += hl.getbbox("Tg")[3] + 4
            mins = reading_minutes(_text_words(art["html"]))
            draw.text((margin, y), f"{art['domain']}  \u00b7  {mins} {strings['min_short']}", font=sub, fill=gray)
            y += 36

        COVER_OUT.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(COVER_OUT), "JPEG", quality=88)
        log(f"cover generated (edition {edition_num}, {len(articles)} headlines, image={'yes' if lead_img else 'no'})")
        return COVER_OUT
    except Exception as exc:
        log(f"cover generation failed: {type(exc).__name__}: {str(exc)[:100]}")
        return None


# --- Native HTML/CSS Front Page & EPUB Assembly (KOReader / CREngine) -------------------

def _fp_summary(html_text: str, max_sentences: int, max_chars: int) -> str:
    txt = re.sub(r"<[^>]+>", " ", html_text or "")
    txt = re.sub(r"\s+", " ", txt).strip()
    out, sents = "", 0
    for part in re.split(r"(?<=[.!?])\s+", txt):
        if not part:
            continue
        if out and len(out) + len(part) + 1 > max_chars:
            break
        out = (out + " " + part).strip()
        sents += 1
        if sents >= max_sentences:
            break
    return out or txt[:max_chars]


def _embed_article_images(
    book: epub.EpubBook,
    html_text: str,
    *,
    art_idx: int,
    base_url: str,
    cfg: dict[str, Any],
    allow_network: bool = True,
    image_loader: Callable[..., Any] | None = None,
) -> tuple[str, int]:
    """Download, filter (<min_image_dim), resize, and embed inline <img> tags in an article.

    `max_article_images == 0` means no limit per article. Broken or tiny images are
    stripped cleanly so KOReader never shows missing-image icons.
    """
    if not html_text or "<img" not in html_text.lower():
        return html_text, 0
    try:
        import lxml.html
        from lxml.html import tostring
        from PIL import Image

        wrapper = lxml.html.fromstring(f"<div>{html_text}</div>")
    except Exception:
        return html_text, 0

    include_images = bool(cfg.get("include_article_images", True))
    max_images = int(cfg.get("max_article_images", 0))  # 0 = unlimited
    max_width = int(cfg.get("article_image_max_width", 1000))
    min_dim = int(cfg.get("min_image_dim", 120))
    grayscale = bool(cfg.get("cover_grayscale", True))
    loader = image_loader or (lambda u: _download_image(u, grayscale=grayscale, allow_network=allow_network))

    embedded_map: dict[str, str] = {}
    embedded_count = 0

    for img in list(wrapper.xpath(".//img")):
        parent = img.getparent()
        if parent is None:
            continue
        if not include_images or (max_images > 0 and embedded_count >= max_images):
            parent.remove(img)
            continue

        src = (img.get("src") or img.get("data-src") or "").strip()
        if src and base_url and not src.startswith(("http://", "https://", "data:", "images/")):
            src = urljoin(base_url, src)
        if not src or src.startswith("data:"):
            parent.remove(img)
            continue

        if src in embedded_map:
            local_href = embedded_map[src]
        else:
            pil = loader(src)
            if pil is None:
                parent.remove(img)
                continue
            w, h = pil.size
            if w < min_dim or h < min_dim:
                parent.remove(img)
                continue
            if max_width > 0 and w > max_width:
                new_h = max(1, int(round(h * (max_width / float(w)))))
                pil = pil.resize((max_width, new_h), Image.LANCZOS)
            buf = BytesIO()
            pil.save(buf, "JPEG", quality=82)
            local_href = f"images/art_{art_idx}_{embedded_count}.jpg"
            book.add_item(
                epub.EpubItem(
                    uid=f"artimg_{art_idx}_{embedded_count}",
                    file_name=local_href,
                    media_type="image/jpeg",
                    content=buf.getvalue(),
                )
            )
            embedded_map[src] = local_href
            embedded_count += 1

        alt = (img.get("alt") or "").strip()
        img.attrib.clear()
        img.set("src", local_href)
        img.set("class", "article-img")
        img.set("alt", alt)

    parts: list[str] = []
    if wrapper.text:
        parts.append(wrapper.text)
    for child in wrapper:
        parts.append(tostring(child, encoding="unicode"))
    return "".join(parts), embedded_count


def _embed_resized_photo(
    book: epub.EpubBook,
    url: str | None,
    *,
    uid: str,
    file_name: str,
    size: tuple[int, int],
    grayscale: bool,
    allow_network: bool,
) -> str | None:
    from PIL import Image, ImageOps

    im = _download_image(url, grayscale=grayscale, allow_network=allow_network)
    if not im:
        return None
    fitted = ImageOps.fit(im, size, Image.LANCZOS)
    buf = BytesIO()
    fitted.save(buf, "JPEG", quality=86)
    book.add_item(
        epub.EpubItem(
            uid=uid,
            file_name=file_name,
            media_type="image/jpeg",
            content=buf.getvalue(),
        )
    )
    return file_name


def _build_stylesheet(book: epub.EpubBook) -> epub.EpubItem:
    font_face_css = ""
    mast_path = Path(MAST_FONT)
    if mast_path.exists():
        book.add_item(
            epub.EpubItem(
                uid="font_masthead",
                file_name="fonts/masthead.ttf",
                media_type="font/ttf",
                content=mast_path.read_bytes(),
            )
        )
        font_face_css = (
            "@font-face {\n"
            "  font-family: 'PaperMasthead';\n"
            "  src: url('../fonts/masthead.ttf') format('truetype');\n"
            "  font-weight: normal;\n"
            "  font-style: normal;\n"
            "}\n"
        )

    # Night-mode-safe CSS for KOReader CREngine: no hardcoded background or black text.
    css = f"""{font_face_css}
body {{
  margin: 0.6em 0.8em;
  line-height: 1.45;
  font-family: Georgia, "Times New Roman", serif;
}}
a {{
  color: inherit;
  text-decoration: none;
}}
.masthead {{
  text-align: center;
  padding-bottom: 0.35em;
  border-bottom: 3px double currentColor;
  margin-bottom: 0.45em;
}}
.masthead-title {{
  font-family: 'PaperMasthead', Georgia, "Times New Roman", serif;
  font-size: 2.2em;
  font-weight: bold;
  letter-spacing: 0.02em;
  margin: 0;
  line-height: 1.1;
}}
.masthead-tagline {{
  font-size: 0.85em;
  font-style: italic;
  margin: 0.25em 0 0 0;
  opacity: 0.78;
}}
table.dateline {{
  width: 100%;
  border-collapse: collapse;
  border-bottom: 2px solid currentColor;
  margin-bottom: 0.9em;
  font-size: 0.72em;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}}
table.dateline td {{
  padding: 0.3em 0;
}}
table.dateline td.dl-center {{
  text-align: center;
  font-weight: bold;
}}
table.dateline td.dl-right {{
  text-align: right;
}}
.hero {{
  padding-bottom: 0.9em;
  border-bottom: 1px solid currentColor;
  margin-bottom: 0.9em;
}}
.hero h1 {{
  font-size: 1.55em;
  line-height: 1.2;
  margin: 0 0 0.45em 0;
}}
.hero-photo {{
  width: 100%;
  height: auto;
  display: block;
  margin: 0.45em 0 0.55em 0;
}}
.teaser {{
  font-size: 0.95em;
  margin: 0.35em 0;
}}
.meta {{
  font-size: 0.78em;
  opacity: 0.72;
  margin: 0.25em 0 0 0;
}}
.sec-story {{
  padding-bottom: 0.75em;
  border-bottom: 1px solid currentColor;
  margin-bottom: 0.75em;
}}
table.sec-layout {{
  width: 100%;
  border-collapse: collapse;
}}
table.sec-layout td {{
  vertical-align: top;
}}
table.sec-layout td.sec-thumb-cell {{
  width: 34%;
  padding-right: 0.75em;
}}
.sec-thumb {{
  width: 100%;
  height: auto;
  display: block;
}}
.sec-story h2 {{
  font-size: 1.15em;
  line-height: 1.25;
  margin: 0 0 0.3em 0;
}}
.section-label {{
  font-size: 0.85em;
  font-weight: bold;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  border-top: 2px solid currentColor;
  border-bottom: 1px solid currentColor;
  padding: 0.3em 0;
  margin: 0.9em 0 0.5em 0;
}}
.roundup-item {{
  padding: 0.45em 0;
  border-bottom: 1px solid #999;
}}
.roundup-item h3 {{
  font-size: 1.05em;
  line-height: 1.25;
  margin: 0 0 0.2em 0;
}}
.nav-top {{
  font-size: 0.82em;
  padding-bottom: 0.4em;
  margin-bottom: 0.7em;
  border-bottom: 1px solid #999;
}}
.nav-bottom {{
  font-size: 0.85em;
  margin-top: 1em;
  padding-top: 0.5em;
  border-top: 1px solid #999;
}}
.article-title {{
  font-size: 1.45em;
  line-height: 1.2;
  margin: 0.2em 0 0.35em 0;
}}
.article-meta {{
  font-size: 0.82em;
  opacity: 0.75;
  margin: 0 0 0.8em 0;
  padding-bottom: 0.5em;
  border-bottom: 1px solid #999;
}}
.article-meta a {{
  text-decoration: underline;
}}
.more-section {{
  margin-top: 1.5em;
  padding-top: 0.6em;
  border-top: 2px solid currentColor;
}}
.more-section h2 {{
  font-size: 1.0em;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  margin: 0 0 0.5em 0;
}}
.more-item {{
  margin: 0.5em 0;
}}
.more-item a {{
  font-weight: bold;
}}
.continue-link {{
  margin-top: 1em;
}}
.pillar-badge {{
  font-size: 0.72em;
  font-weight: bold;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  opacity: 0.75;
  margin: 0 0 0.25em 0;
}}
img.article-img {{
  max-width: 100%;
  height: auto;
  display: block;
  margin: 0.75em auto;
}}
figure {{
  margin: 0.9em 0;
  text-align: center;
}}
figcaption {{
  font-size: 0.8em;
  opacity: 0.75;
  margin-top: 0.25em;
}}
"""
    css_item = epub.EpubItem(
        uid="paper_css",
        file_name="styles/paper.css",
        media_type="text/css",
        content=css.encode("utf-8"),
    )
    book.add_item(css_item)
    return css_item


def build_front_page(
    book: epub.EpubBook,
    articles: list[dict[str, Any]],
    css_item: epub.EpubItem,
    *,
    edition_date: str,
    edition_num: int,
    cfg: dict[str, Any],
    allow_network: bool = True,
) -> epub.EpubHtml:
    """Build a native, reflowable HTML/CSS broadsheet front page for KOReader."""
    grayscale = bool(cfg.get("cover_grayscale", True))
    lang = str(cfg.get("language", "pt-BR"))
    strings = get_strings(lang)
    paper_title = html_lib.escape(cfg["paper_title"])
    paper_tagline = html_lib.escape(cfg["paper_tagline"])
    dateline = html_lib.escape(fmt_long_date(date.fromisoformat(edition_date), lang=lang))
    idx = {id(a): i for i, a in enumerate(articles)}

    lead, lead_photo_ok, secondary, roundup = _pick_visual_roles(
        articles, cfg, allow_network=allow_network
    )

    art_count_label = strings["article_singular"] if len(articles) == 1 else strings["article_plural"]
    sections: list[str] = []
    sections.append(
        f"<header class='masthead'>"
        f"<div class='masthead-title'>{paper_title}</div>"
        f"<p class='masthead-tagline'>{paper_tagline}</p>"
        f"</header>"
        f"<table class='dateline'><tr>"
        f"<td>{strings['vol_html'].format(n=edition_num)}</td>"
        f"<td class='dl-center'>{dateline}</td>"
        f"<td class='dl-right'>{len(articles)} {art_count_label}</td>"
        f"</tr></table>"
    )

    if lead:
        lead_i = idx[id(lead)]
        lead_href = f"art_{lead_i}.xhtml"
        photo_tag = ""
        if lead_photo_ok and lead.get("image"):
            embedded = _embed_resized_photo(
                book,
                lead["image"],
                uid="fp_lead",
                file_name="images/lead.jpg",
                size=(1000, 520),
                grayscale=grayscale,
                allow_network=allow_network,
            )
            if embedded:
                photo_tag = (
                    f"<a href='{lead_href}'>"
                    f"<img class='hero-photo' src='{embedded}' alt='{html_lib.escape(lead['title'], quote=True)}'/>"
                    f"</a>"
                )
        lead_meta = " &middot; ".join(
            x
            for x in (
                html_lib.escape(lead["domain"]),
                html_lib.escape(_fmt_date(lead, lang=lang)),
                f"{reading_minutes(_text_words(lead['html']))} {strings['min_short']}",
            )
            if x
        )
        lead_summary = html_lib.escape(
            lead.get("_reason") or _fp_summary(_clean_article_html(lead["html"], lead["title"]), 3, 300)
        )
        lead_badge = (
            f"<div class='pillar-badge'>{html_lib.escape(lead['_pillar'])}</div>"
            if lead.get("_pillar")
            else ""
        )
        sections.append(
            f"<section class='hero'>"
            f"{lead_badge}"
            f"<h1><a href='{lead_href}'>{html_lib.escape(lead['title'])}</a></h1>"
            f"{photo_tag}"
            f"<p class='teaser'>{lead_summary}</p>"
            f"<p class='meta'>{lead_meta}</p>"
            f"</section>"
        )

    for sec_idx, art in enumerate(secondary):
        i = idx[id(art)]
        href = f"art_{i}.xhtml"
        thumb_href = _embed_resized_photo(
            book,
            art.get("image"),
            uid=f"fp_sec_{sec_idx}",
            file_name=f"images/sec_{sec_idx}.jpg",
            size=(360, 260),
            grayscale=grayscale,
            allow_network=allow_network,
        )
        meta = " &middot; ".join(
            x
            for x in (
                html_lib.escape(art["domain"]),
                html_lib.escape(_fmt_date(art, lang=lang)),
                f"{reading_minutes(_text_words(art['html']))} {strings['min_short']}",
            )
            if x
        )
        summary = html_lib.escape(
            art.get("_reason") or _fp_summary(_clean_article_html(art["html"], art["title"]), 2, 200)
        )
        sec_badge = (
            f"<div class='pillar-badge'>{html_lib.escape(art['_pillar'])}</div>"
            if art.get("_pillar")
            else ""
        )
        if thumb_href:
            inner = (
                f"<table class='sec-layout'><tr>"
                f"<td class='sec-thumb-cell'><a href='{href}'>"
                f"<img class='sec-thumb' src='{thumb_href}' alt=''/></a></td>"
                f"<td>{sec_badge}<h2><a href='{href}'>{html_lib.escape(art['title'])}</a></h2>"
                f"<p class='teaser'>{summary}</p>"
                f"<p class='meta'>{meta}</p></td>"
                f"</tr></table>"
            )
        else:
            inner = (
                f"{sec_badge}"
                f"<h2><a href='{href}'>{html_lib.escape(art['title'])}</a></h2>"
                f"<p class='teaser'>{summary}</p>"
                f"<p class='meta'>{meta}</p>"
            )
        sections.append(f"<section class='sec-story'>{inner}</section>")

    if roundup:
        items_html = []
        for art in roundup:
            i = idx[id(art)]
            href = f"art_{i}.xhtml"
            meta = " &middot; ".join(
                x
                for x in (
                    html_lib.escape(art["domain"]),
                    html_lib.escape(_fmt_date(art, lang=lang)),
                    f"{reading_minutes(_text_words(art['html']))} {strings['min_short']}",
                )
                if x
            )
            r_badge = (
                f"<div class='pillar-badge'>{html_lib.escape(art['_pillar'])}</div>"
                if art.get("_pillar")
                else ""
            )
            items_html.append(
                f"<div class='roundup-item'>"
                f"{r_badge}"
                f"<h3><a href='{href}'>{html_lib.escape(art['title'])}</a></h3>"
                f"<p class='meta'>{meta}</p>"
                f"</div>"
            )
        sections.append(
            f"<section class='roundup'>"
            f"<div class='section-label'>{html_lib.escape(strings['more_in_edition'])}</div>"
            f"{''.join(items_html)}"
            f"</section>"
        )

    front = epub.EpubHtml(title=cfg["paper_title"], file_name="frontpage.xhtml", lang=strings["html_lang"])
    front.add_item(css_item)
    front.content = (
        f"<html lang='{strings['html_lang']}'><head>"
        f"<title>{paper_title}</title>"
        "<link rel='stylesheet' type='text/css' href='styles/paper.css'/>"
        "</head><body>"
        f"{''.join(sections)}"
        "</body></html>"
    )
    book.add_item(front)
    return front


def build_epub(
    articles: list[dict[str, Any]],
    *,
    edition_date: str,
    edition_num: int,
    edition_title: str,
    epub_out: Path,
    cfg: dict[str, Any],
    allow_network: bool = True,
) -> Path | None:
    lang = str(cfg.get("language", "pt-BR"))
    strings = get_strings(lang)

    book = epub.EpubBook()
    book.set_identifier(f"koreader-morning-paper-{edition_date}-{int(time.time())}")
    book.set_title(edition_title)
    book.set_language(strings["html_lang"])
    book.add_author(cfg["book_author"])
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    book.add_metadata(
        "DC",
        "description",
        strings["desc_fmt"].format(
            title=cfg["paper_title"], n=edition_num, date=edition_date, stamp=stamp
        ),
    )

    cover = generate_cover(
        articles,
        edition_date=edition_date,
        edition_num=edition_num,
        cfg=cfg,
        allow_network=allow_network,
    )
    if cover and cover.exists():
        book.set_cover("cover.jpg", cover.read_bytes())

    css_item = _build_stylesheet(book)
    front = build_front_page(
        book,
        articles,
        css_item,
        edition_date=edition_date,
        edition_num=edition_num,
        cfg=cfg,
        allow_network=allow_network,
    )

    chapters: list[epub.EpubHtml] = []
    total_inline_imgs = 0
    paper_title_esc = html_lib.escape(cfg["paper_title"])
    for i, art in enumerate(articles):
        full_min = reading_minutes(_text_words(art["html"]))
        body_html = _clean_article_html(art["html"], title=art["title"], base_url=art.get("url", ""))
        body_html, n_imgs = _embed_article_images(
            book,
            body_html,
            art_idx=i,
            base_url=art.get("url", ""),
            cfg=cfg,
            allow_network=allow_network,
        )
        total_inline_imgs += n_imgs
        if CAP_MINUTES and full_min > CAP_MINUTES:
            body_html = truncate_html(
                body_html, CAP_MINUTES * WORDS_PER_MIN, art["url"], art["domain"]
            )
        disp_title = f"{art['title']} ({full_min} {strings['min_short']})"
        ch = epub.EpubHtml(title=disp_title, file_name=f"art_{i}.xhtml", lang=strings["html_lang"])
        ch.add_item(css_item)

        pub_disp = _fmt_date(art, lang=lang) or art.get("published", "")
        trans_badge = ""
        if art.get("translated_to") and art.get("source_lang"):
            trans_badge = " &middot; " + html_lib.escape(
                strings["translated_from"].format(lang=art["source_lang"])
            )
        ch_badge = (
            f"<div class='pillar-badge'>{html_lib.escape(art['_pillar'])}</div>"
            if art.get("_pillar")
            else ""
        )
        nav_top = f"<div class='nav-top'><a href='frontpage.xhtml'>{strings['back_front_short']}</a></div>"
        head = (
            f"{ch_badge}"
            f"<h1 class='article-title'>{html_lib.escape(art['title'])}</h1>"
            f"<p class='article-meta'>{html_lib.escape(art['domain'])}"
            f"{' &middot; ' + html_lib.escape(pub_disp) if pub_disp else ''}"
            f" &middot; {full_min} {strings['min_short']}"
            f"{trans_badge}"
            f" &middot; <a href='{html_lib.escape(art['url'], quote=True)}'>{html_lib.escape(strings['source'])}</a></p>"
        )

        others_parts = []
        for j, other in enumerate(articles):
            if j == i:
                continue
            others_parts.append(
                f"<p class='more-item'><a href='art_{j}.xhtml'>{html_lib.escape(other['title'])}</a>"
                f"<br/><span class='meta'>{html_lib.escape(other['domain'])} &middot; "
                f"{reading_minutes(_text_words(other['html']))} {strings['min_short']}</span></p>"
            )
        more_block = (
            f"<section class='more-section'><h2>{html_lib.escape(strings['more_in_edition'])}</h2>{''.join(others_parts)}</section>"
            if others_parts
            else ""
        )
        nav_bottom = (
            f"<div class='nav-bottom'><a href='frontpage.xhtml'>{strings['back_front_long']}</a>"
            f" &middot; {paper_title_esc}</div>"
        )

        ch.content = (
            f"<html lang='{strings['html_lang']}'><head>"
            f"<title>{html_lib.escape(art['title'])}</title>"
            "<link rel='stylesheet' type='text/css' href='styles/paper.css'/>"
            "</head><body>"
            f"{nav_top}{head}{body_html}{more_block}{nav_bottom}"
            "</body></html>"
        )
        book.add_item(ch)
        chapters.append(ch)

    book.toc = tuple([front] + chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = [front] + chapters

    epub_out.parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(epub_out), book)
    try:
        shutil.copyfile(epub_out, LATEST_EPUB)
    except OSError:
        pass
    log(
        f"built EPUB with {len(chapters)} article(s), {total_inline_imgs} inline image(s) + HTML front page -> {epub_out}"
    )
    return cover


# --- Calibre (native calibredb.exe) & Optional Calibre-Web Shelf Sync -------------------

def run_calibredb(
    args: list[str],
    cfg: dict[str, Any],
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    calibre_bin = find_calibredb(cfg.get("calibre_bin", ""))
    if not calibre_bin:
        raise RuntimeError(
            "calibredb not found. Install Calibre or set `calibre_bin` in config.json."
        )
    library = str(cfg.get("calibre_library", "")).strip()
    if not library:
        raise RuntimeError("`calibre_library` is empty in config.json.")

    cmd = [calibre_bin] + args + ["--with-library", library]
    if library.lower().startswith(("http://", "https://")):
        user = os.environ.get("CALIBRE_USERNAME")
        password = os.environ.get("CALIBRE_PASSWORD")
        if user:
            cmd.extend(["--username", user])
        if password:
            cmd.extend(["--password", password])
    env = os.environ.copy()
    env.setdefault("CALIBRE_OVERRIDE_LANG", "en")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def _apply_calibre_metadata(
    book_id: int,
    cover_path: Path | None,
    *,
    edition_title: str,
    edition_num: int,
    cfg: dict[str, Any],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    meta_args = [
        "set_metadata",
        str(book_id),
        "--field",
        f"title:{edition_title}",
        "--field",
        f"authors:{cfg['book_author']}",
    ]
    tags = [str(t).strip() for t in (cfg.get("calibre_tags") or []) if str(t).strip()]
    if tags:
        meta_args.extend(["--field", f"tags:{','.join(tags)}"])
    series = str(cfg.get("calibre_series") or "").strip()
    if series:
        meta_args.extend(["--field", f"series:{series}"])
        meta_args.extend(["--field", f"series_index:{edition_num}"])
    if cover_path and cover_path.exists():
        meta_args.extend(["--field", f"cover:{cover_path}"])
    res = runner(meta_args, cfg)
    if res.returncode != 0:
        log(f"calibre set_metadata warning for book {book_id}: {(res.stderr or res.stdout).strip()[:160]}")


def publish_to_calibre(
    epub_path: Path,
    cover_path: Path | None,
    *,
    edition_title: str,
    edition_num: int,
    existing_book_id: int | None,
    cfg: dict[str, Any],
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_calibredb,
) -> int:
    """Add a new dated edition or replace today's existing edition in Calibre."""
    if existing_book_id:
        res = runner(["add_format", str(existing_book_id), str(epub_path)], cfg)
        if res.returncode == 0:
            log(f"replaced EPUB on Calibre book {existing_book_id} ({edition_title})")
            _apply_calibre_metadata(
                existing_book_id,
                cover_path,
                edition_title=edition_title,
                edition_num=edition_num,
                cfg=cfg,
                runner=runner,
            )
            return existing_book_id
        log(f"add_format failed for book {existing_book_id} ({(res.stderr or res.stdout).strip()[:120]}); adding fresh")

    calibre_lang = get_strings(cfg.get("language", "pt-BR"))["calibre_lang"]
    add_args = [
        "add",
        str(epub_path),
        "--title",
        edition_title,
        "--authors",
        cfg["book_author"],
        "--languages",
        calibre_lang,
    ]
    tags = [str(t).strip() for t in (cfg.get("calibre_tags") or []) if str(t).strip()]
    if tags:
        add_args.extend(["--tags", ",".join(tags)])
    series = str(cfg.get("calibre_series") or "").strip()
    if series:
        add_args.extend(["--series", series, "--series-index", str(edition_num)])

    res = runner(add_args, cfg)
    output = (res.stdout or "") + "\n" + (res.stderr or "")
    match = re.search(r"(?:Added book ids?|IDs?\s+de\s+livro\s+adicionados?):\s*(\d+)", output, re.I)
    if not match and res.returncode == 0:
        match = re.search(r":\s*(\d+)\b", output)
    if res.returncode != 0 or not match:
        raise RuntimeError(f"calibredb add failed: {output.strip()[:250]}")

    new_id = int(match.group(1))
    log(f"created Calibre book {new_id} ({edition_title})")
    if cover_path and cover_path.exists():
        cov = runner(["set_metadata", str(new_id), "--field", f"cover:{cover_path}"], cfg)
        if cov.returncode != 0:
            log(f"cover update warning for book {new_id}: {(cov.stderr or cov.stdout).strip()[:120]}")
    return new_id


def prune_old_editions(
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    calibre_enabled: bool = True,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_calibredb,
) -> list[int]:
    """Prune editions beyond `max_editions` from Calibre, local EPUBs, and stale article JSONs."""
    max_editions = int(cfg.get("max_editions", 7))
    if max_editions <= 0:
        return []
    editions = state.get("editions", {})
    sorted_dates = sorted(editions.keys(), reverse=True)
    to_prune = sorted_dates[max_editions:]
    if not to_prune:
        return []

    pruned_ids: list[int] = []
    for old_date in to_prune:
        info = editions.pop(old_date, {})
        book_id = info.get("book_id")
        if calibre_enabled and book_id:
            try:
                res = runner(["remove", str(book_id)], cfg)
                if res.returncode == 0:
                    log(f"pruned Calibre book {book_id} (edition {old_date})")
                else:
                    log(f"prune warning for book {book_id}: {(res.stderr or res.stdout).strip()[:120]}")
            except Exception as exc:
                log(f"prune error for book {book_id}: {exc}")
            pruned_ids.append(int(book_id))

        epub_rel = info.get("epub")
        if epub_rel:
            old_epub = Path(epub_rel)
            if not old_epub.is_absolute():
                old_epub = BASE / old_epub
            try:
                if old_epub.exists():
                    old_epub.unlink()
            except OSError:
                pass

    # Clean up cached article JSON files not referenced by any retained edition or pinned URL.
    kept_slugs: set[str] = set()
    for info in editions.values():
        kept_slugs.update(info.get("slugs", []))
    pinned_slugs = {slugify(u) for u in read_pinned()}
    if ARTICLES.exists():
        for art_file in ARTICLES.glob("*.json"):
            if art_file.stem not in kept_slugs and art_file.stem not in pinned_slugs:
                try:
                    art_file.unlink()
                except OSError:
                    pass

    return pruned_ids


def sync_calibre_web_shelf(
    book_id: int | None,
    pruned_book_ids: list[int],
    cfg: dict[str, Any],
) -> bool:
    """Optionally attach the edition to a named Calibre-Web shelf and unlink pruned IDs."""
    db_cfg = str(cfg.get("calibre_web_app_db") or "").strip()
    shelf_name = str(cfg.get("calibre_web_shelf") or "").strip()
    if not db_cfg or not shelf_name:
        return False
    db_path = Path(db_cfg).expanduser()
    if not db_path.exists():
        log(f"calibre_web_app_db not found ({db_path}); skipping shelf sync")
        return False

    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        for old_id in pruned_book_ids:
            conn.execute("DELETE FROM book_shelf_link WHERE book_id = ?", (old_id,))

        row = conn.execute(
            "SELECT id FROM shelf WHERE LOWER(name) = LOWER(?) ORDER BY id LIMIT 1",
            (shelf_name,),
        ).fetchone()
        if not row:
            log(f"Calibre-Web shelf '{shelf_name}' not found in app.db; create it once in Calibre-Web UI")
            conn.commit()
            return False

        shelf_id = row[0]
        if book_id is not None:
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
            exists = conn.execute(
                "SELECT 1 FROM book_shelf_link WHERE book_id = ? AND shelf = ?",
                (book_id, shelf_id),
            ).fetchone()
            if not exists:
                mx = conn.execute(
                    "SELECT COALESCE(MAX([order]), 0) FROM book_shelf_link WHERE shelf = ?",
                    (shelf_id,),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO book_shelf_link (book_id, [order], shelf, date_added) VALUES (?, ?, ?, ?)",
                    (book_id, mx + 1, shelf_id, now_str),
                )
                log(f"added book {book_id} to Calibre-Web shelf '{shelf_name}' (id={shelf_id})")
        conn.commit()
        return True
    except Exception as exc:
        log(f"Calibre-Web shelf sync warning: {type(exc).__name__}: {exc}")
        return False
    finally:
        conn.close()


def translate_selected_articles(
    articles: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    client: Any = None,
) -> list[dict[str, Any]]:
    """Translate non-target-language articles via Gemini and cache in articles/<slug>.json."""
    if not cfg.get("translate_articles", True):
        return articles
    target_lang = str(cfg.get("language", "pt-BR"))
    updated_list: list[dict[str, Any]] = []
    translated_count = 0
    for art in articles:
        slug = art.get("_slug") or (slugify(art["url"]) if art.get("url") else "")
        try:
            updated, did_translate = translate_article(
                art, target_lang=target_lang, cfg=cfg, client=client
            )
            if did_translate:
                translated_count += 1
                log(f"translated ({updated.get('source_lang', '?')} -> {target_lang}): {updated['title'][:70]}")
                if slug:
                    art_path = ARTICLES / f"{slug}.json"
                    to_save = {k: v for k, v in updated.items() if not k.startswith("_")}
                    art_path.write_text(json.dumps(to_save, ensure_ascii=False), encoding="utf-8")
            updated["_slug"] = slug
            updated_list.append(updated)
        except Exception as exc:
            log(f"translation skipped ({exc}): {art.get('title', '')[:60]}")
            updated_list.append(art)
    if translated_count:
        log(f"translated {translated_count} article(s) to {target_lang}")
    return updated_list


def _resolve_edition_date(override_arg: str | None) -> str:
    raw = override_arg or os.environ.get("PAPER_DATELINE_DATE")
    if raw:
        return date.fromisoformat(raw.strip()).isoformat()
    return date.today().isoformat()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, help="path to config.json")
    parser.add_argument("--data-dir", type=Path, help="override data_dir")
    parser.add_argument(
        "--dry-build",
        type=Path,
        help="offline EPUB-only build inside DIR (reads DIR/articles/*.json; no network, no Calibre)",
    )
    parser.add_argument(
        "--date",
        dest="edition_date",
        help="override edition date (YYYY-MM-DD, default local today)",
    )
    args = parser.parse_args(argv)

    cfg = load(args.config) if args.config else dict(CFG)
    dry_dir = args.dry_build
    target_dir = dry_dir if dry_dir else (args.data_dir or Path(cfg["data_dir"]))
    configure_paths(target_dir, cfg)
    BASE.mkdir(parents=True, exist_ok=True)

    edition_date = _resolve_edition_date(args.edition_date)
    max_age_days = int(cfg.get("max_age_days", 7))

    added, failed = 0, []
    if not dry_dir:
        queued_urls = read_queue()
        pinned_urls = list(read_pinned())
        urls_to_fetch = list(dict.fromkeys(queued_urls + pinned_urls))
        if urls_to_fetch:
            added, failed = store_new(
                urls_to_fetch,
                include_images=bool(cfg.get("include_article_images", True)),
            )
            if failed:
                log("failed URLs: " + ", ".join(f"{reason}: {url}" for url, reason in failed))

    state = load_editions_state()
    articles = select_edition_articles(
        edition_date,
        state,
        max_age_days=max_age_days,
        min_words=int(cfg.get("min_article_words", 250)),
        max_articles=int(cfg.get("max_edition_articles", 10)),
        lang=str(cfg.get("language", "pt-BR")),
        dry=bool(dry_dir),
    )
    if not articles:
        log(f"no fresh articles for {edition_date}; skipping build")
        if not dry_dir and QUEUE.exists():
            QUEUE.write_text("", encoding="utf-8")
        return 0

    if not dry_dir:
        articles = translate_selected_articles(articles, cfg)

    existing_entry = state["editions"].get(edition_date)
    if existing_entry:
        edition_num = int(existing_entry["edition"])
        existing_book_id = existing_entry.get("book_id")
    else:
        edition_num = int(state.get("next_edition", 1))
        existing_book_id = None

    edition_title = cfg["edition_title_format"].format(
        paper_title=cfg["paper_title"],
        date=edition_date,
        edition=edition_num,
    )
    epub_rel = Path("editions") / f"morning-paper-{edition_date}.epub"
    epub_out = BASE / epub_rel

    cover_path = build_epub(
        articles,
        edition_date=edition_date,
        edition_num=edition_num,
        edition_title=edition_title,
        epub_out=epub_out,
        cfg=cfg,
        allow_network=not bool(dry_dir),
    )

    if dry_dir:
        log(f"DRY BUILD DONE: {len(articles)} item(s) -> {epub_out} (no Calibre, no state saved)")
        return 0

    book_id = existing_book_id
    calibre_enabled = bool(cfg.get("calibre_enabled", True)) and bool(
        str(cfg.get("calibre_library") or "").strip()
    )
    if calibre_enabled:
        book_id = publish_to_calibre(
            epub_out,
            cover_path,
            edition_title=edition_title,
            edition_num=edition_num,
            existing_book_id=existing_book_id,
            cfg=cfg,
        )
    else:
        log(f"Calibre publish skipped (calibre_enabled={cfg.get('calibre_enabled')}, calibre_library set={bool(cfg.get('calibre_library'))})")

    # Update state ledger and seen-URL history.
    slugs = [a["_slug"] for a in articles]
    if not existing_entry:
        state["next_edition"] = edition_num + 1
    state["editions"][edition_date] = {
        "edition": edition_num,
        "title": edition_title,
        "book_id": book_id,
        "epub": epub_rel.as_posix(),
        "slugs": slugs,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    pruned_ids = prune_old_editions(state, cfg, calibre_enabled=calibre_enabled)
    if calibre_enabled:
        sync_calibre_web_shelf(book_id, pruned_ids, cfg)

    save_editions_state(state)
    record_seen_urls([a["url"] for a in articles if a.get("url")], edition_date)

    # Clear queue.txt after successful build (all queued URLs were stored or logged as failed).
    if QUEUE.exists():
        QUEUE.write_text("", encoding="utf-8")

    log(
        f"DONE: edition #{edition_num} ({edition_date}), +{added} new, {len(failed)} failed, "
        f"{len(articles)} article(s), Calibre book={book_id}, pruned={len(pruned_ids)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
