"""Cached article translation into PT-BR (zero-token Google Translate default, or Gemini).

Skips articles already in Portuguese (via fast domain + stopword heuristic) and
articles already cached with `translated_to == target_lang`.

Backends (`translator_backend` in config.json):
  - "google" (default): uses `deep-translator` GoogleTranslator (0 LLM tokens,
    no API key). Preserves HTML structure and skips <code>/<pre> blocks by
    translating text nodes via lxml in batched chunks.
  - "gemini": uses google-genai Interactions API with fallback models.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

import requests

_PT_DOMAINS_OR_PATHS = (
    ".com.br",
    ".org.br",
    ".gov.br",
    ".edu.br",
    "bbc.co.uk/portuguese",
    "manualdousuario.net",
    "apublica.org",
    "outraspalavras.net",
    "theconversation.com/br",
    "dw.com/pt-br",
    "tecnoblog.net",
    "tabnews.com.br",
)

_PT_STOPWORDS = {
    "não", "nao", "para", "uma", "como", "mais", "pelo", "pela", "pelos", "pelas",
    "também", "tambem", "entre", "sobre", "após", "apos", "está", "esta", "estão",
    "são", "sao", "foram", "ainda", "pode", "podem", "isso", "porque", "quando",
    "muito", "fazer", "disse", "segundo", "anos", "contra", "seja", "têm", "tem",
    "já", "até", "ate", "dos", "das", "nos", "nas", "com", "por", "que",
    "seu", "sua", "seus", "suas", "mas", "foi", "ser", "sem", "aos", "num", "numa",
}

_SKIP_TAGS = {"pre", "code", "script", "style"}
_BATCH_SEP = "\n[[[KMP_SEG]]]\n"
_BATCH_SEP_RE = re.compile(r"\s*\[\[\[\s*KMP_SEG\s*\]\]\]\s*")

_TRANSLATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_lang": {"type": "string"},
        "title": {"type": "string"},
        "html": {"type": "string"},
    },
    "required": ["source_lang", "title", "html"],
}

_CHUNK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "html": {"type": "string"},
    },
    "required": ["html"],
}


def looks_portuguese(article: dict[str, Any]) -> bool:
    """Fast zero-API heuristic to detect whether an article is already in Portuguese."""
    url = (article.get("url") or "").lower()
    domain = (article.get("domain") or "").lower()
    if any(marker in url or marker in domain for marker in _PT_DOMAINS_OR_PATHS):
        return True

    sample = (article.get("title") or "") + " " + re.sub(r"<[^>]+>", " ", article.get("html") or "")[:2000]
    sample = re.sub(r"\s+", " ", sample).strip()
    if not sample:
        return False

    non_latin = sum(1 for ch in sample if ord(ch) > 0x024F and not ch.isspace())
    if len(sample) > 20 and (non_latin / len(sample)) > 0.15:
        return False

    words = re.findall(r"[a-zA-ZáàâãéêíóôõúçÁÀÂÃÉÊÍÓÔÕÚÇ]+", sample.lower())
    if len(words) < 12:
        return False
    pt_hits = sum(1 for w in words if w in _PT_STOPWORDS)
    ratio = pt_hits / len(words)
    has_pt_chars = any(c in sample.lower() for c in ("ã", "õ", "ç"))
    return (pt_hits >= 6 and ratio >= 0.07) or (has_pt_chars and pt_hits >= 4 and ratio >= 0.045)


def guess_source_lang(article: dict[str, Any]) -> str:
    sample = (article.get("title") or "") + " " + re.sub(r"<[^>]+>", " ", article.get("html") or "")[:1000]
    cjk = sum(1 for ch in sample if 0x4E00 <= ord(ch) <= 0x9FFF)
    if cjk > 10:
        return "ZH"
    return "EN"


def split_html_chunks(html_text: str, max_chars: int = 22000) -> list[str]:
    """Split long HTML articles on top-level block elements without breaking tags."""
    if len(html_text) <= max_chars:
        return [html_text]
    try:
        import lxml.html
        from lxml.html import tostring

        fragments = lxml.html.fragments_fromstring(html_text)
        chunks: list[str] = []
        current: list[str] = []
        cur_len = 0
        for frag in fragments:
            piece = frag if isinstance(frag, str) else tostring(frag, encoding="unicode")
            if current and cur_len + len(piece) > max_chars:
                chunks.append("".join(current))
                current = [piece]
                cur_len = len(piece)
            else:
                current.append(piece)
                cur_len += len(piece)
        if current:
            chunks.append("".join(current))
        return chunks or [html_text]
    except Exception:
        return [html_text[i : i + max_chars] for i in range(0, len(html_text), max_chars)]


def _translate_segments(
    texts: list[str],
    translate_fn: Callable[[str], str],
    *,
    max_batch_chars: int = 4000,
) -> list[str]:
    """Batch text segments into <= max_batch_chars calls, preserving 1:1 count."""
    if not texts:
        return []
    results: list[str] = []
    batch: list[str] = []
    batch_len = 0

    def flush(items: list[str]) -> list[str]:
        if len(items) == 1:
            single = items[0]
            if len(single) <= max_batch_chars:
                return [translate_fn(single) or single]
            parts = [single[i : i + max_batch_chars] for i in range(0, len(single), max_batch_chars)]
            return ["".join(translate_fn(p) or p for p in parts)]
        joined = _BATCH_SEP.join(items)
        translated = translate_fn(joined)
        if translated:
            split = _BATCH_SEP_RE.split(translated)
            if len(split) == len(items):
                return split
        mid = len(items) // 2
        return flush(items[:mid]) + flush(items[mid:])

    for item in texts:
        projected = batch_len + len(item) + (len(_BATCH_SEP) if batch else 0)
        if batch and projected > max_batch_chars:
            results.extend(flush(batch))
            batch = [item]
            batch_len = len(item)
        else:
            batch.append(item)
            batch_len = projected
    if batch:
        results.extend(flush(batch))
    return results


def translate_html_with_fn(html_text: str, translate_fn: Callable[[str], str]) -> str:
    """Translate HTML text nodes while preserving tags and skipping <code>/<pre>."""
    import lxml.html
    from lxml.html import tostring

    wrapper = lxml.html.fromstring(f"<div>{html_text}</div>")
    slots: list[tuple[Any, str, str, str, str]] = []  # (el, attr, lead_ws, core, trail_ws)

    def collect(el: Any, skip: bool) -> None:
        tag = el.tag.lower() if isinstance(el.tag, str) else ""
        in_skip = skip or (tag in _SKIP_TAGS)
        if not in_skip and el.text and el.text.strip():
            lead = el.text[: len(el.text) - len(el.text.lstrip())]
            trail = el.text[len(el.text.rstrip()) :]
            slots.append((el, "text", lead, el.text.strip(), trail))
        for child in el:
            collect(child, in_skip)
            if not skip and child.tail and child.tail.strip():
                lead = child.tail[: len(child.tail) - len(child.tail.lstrip())]
                trail = child.tail[len(child.tail.rstrip()) :]
                slots.append((child, "tail", lead, child.tail.strip(), trail))

    collect(wrapper, False)
    if not slots:
        return html_text

    translated = _translate_segments([s[3] for s in slots], translate_fn)
    for (el, attr, lead, _orig, trail), new_core in zip(slots, translated):
        setattr(el, attr, f"{lead}{new_core}{trail}")

    parts: list[str] = []
    if wrapper.text:
        parts.append(wrapper.text)
    for child in wrapper:
        parts.append(tostring(child, encoding="unicode"))
    return "".join(parts)


_SHARED_GOOGLE_TRANSLATORS: dict[str, Callable[[str], str]] = {}


def _parse_gtx_response(payload: Any) -> str:
    return "".join(seg[0] for seg in (payload[0] or []) if seg and seg[0])


def _parse_clients5_response(payload: Any) -> str:
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, list) and first and isinstance(first[0], str):
            return first[0]
        if isinstance(first, str):
            return first
    return ""


def _make_gtx_translator(
    target_lang: str,
    *,
    session: Any = None,
    min_interval: float = 0.6,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Callable[[str], str]:
    """Zero-token Google Translate with sticky failover (gtx -> clients5 dict-chrome-ex)."""
    gt_target = "pt-BR" if target_lang.lower().startswith("pt") else target_lang
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
                )
            }
        )

    endpoints = [
        (
            "https://translate.googleapis.com/translate_a/single",
            {"client": "gtx", "sl": "auto", "tl": gt_target, "dt": "t"},
            _parse_gtx_response,
        ),
        (
            "https://clients5.google.com/translate_a/t",
            {"client": "dict-chrome-ex", "sl": "auto", "tl": gt_target},
            _parse_clients5_response,
        ),
    ]
    active_idx = [0]
    last_call = [0.0]

    def _translate(text: str) -> str:
        if not text or not text.strip():
            return text
        last_resp = None
        order = [active_idx[0]] + [i for i in range(len(endpoints)) if i != active_idx[0]]
        for ep_idx in order:
            url, params, parser = endpoints[ep_idx]
            for attempt in range(3):
                wait = min_interval - (time.monotonic() - last_call[0])
                if wait > 0:
                    sleep_fn(wait)
                last_call[0] = time.monotonic()
                resp = session.post(url, params=params, data={"q": text}, timeout=15)
                last_resp = resp
                if resp.status_code == 200:
                    parsed = parser(resp.json())
                    if parsed:
                        active_idx[0] = ep_idx
                        return parsed
                if resp.status_code == 429:
                    if ep_idx != order[-1]:
                        break
                    if attempt < 2:
                        sleep_fn(2.0 * (attempt + 1))
                        continue
                elif resp.status_code in (500, 502, 503, 504) and attempt < 2:
                    sleep_fn(1.5 * (attempt + 1))
                    continue
                else:
                    break
        if last_resp is not None:
            last_resp.raise_for_status()
        return text

    return _translate


def _google_translate_article(
    article: dict[str, Any],
    *,
    target_lang: str,
    translate_fn: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], bool]:
    if translate_fn is None:
        translate_fn = _SHARED_GOOGLE_TRANSLATORS.get(target_lang)
        if translate_fn is None:
            translate_fn = _make_gtx_translator(target_lang)
            _SHARED_GOOGLE_TRANSLATORS[target_lang] = translate_fn

    orig_title = article.get("title", "")
    orig_html = article.get("html", "")
    new_title = (translate_fn(orig_title) or orig_title).strip() if orig_title else orig_title
    new_html = translate_html_with_fn(orig_html, translate_fn) if orig_html else orig_html

    updated = dict(article)
    updated.setdefault("original_title", orig_title)
    updated.setdefault("original_html", orig_html)
    updated["title"] = new_title
    updated["html"] = new_html
    updated["source_lang"] = guess_source_lang(article)
    updated["translated_to"] = target_lang
    return updated, True


def _call_gemini_with_fallback(
    client: Any,
    *,
    models: list[str],
    system_instruction: str,
    input_text: str,
    schema: dict[str, Any],
) -> Any:
    last_exc: Exception | None = None
    for model_name in models:
        try:
            return client.interactions.create(
                model=model_name,
                system_instruction=system_instruction,
                input=input_text,
                store=False,
                timeout=45.0,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
            )
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if any(k in msg for k in ("503", "429", "unavailable", "high demand", "overloaded", "resource_exhausted")):
                continue
            raise
    raise last_exc or RuntimeError("All Gemini models failed")


def _gemini_translate_article(
    article: dict[str, Any],
    *,
    target_lang: str,
    cfg: dict[str, Any],
    client: Any = None,
) -> tuple[dict[str, Any], bool]:
    if client is None:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY not set")
        from google import genai

        client = genai.Client(http_options={"retry_options": {"attempts": 2, "max_delay": 2.0}})

    raw_models = [str(cfg.get("gemini_model") or "gemini-4-hydrogen")] + [
        str(m) for m in (cfg.get("gemini_fallback_models") or []) if m
    ]
    models = list(dict.fromkeys(raw_models))
    lang_label = "Brazilian Portuguese (pt-BR)" if target_lang.lower().startswith("pt") else target_lang
    system_instruction = (
        f"You are an expert literary and journalistic translator translating articles into fluent, natural {lang_label}.\n"
        "Rules:\n"
        "- Preserve ALL HTML tags and structure (<p>, <h2>, <h3>, <ul>, <ol>, <li>, <blockquote>, <em>, <strong>, <pre>, <code>).\n"
        "- Do NOT translate code snippets, CLI commands, URLs, or identifiers inside <code> / <pre> blocks.\n"
        "- Do NOT summarize, omit paragraphs, or add commentary. Translate faithfully and completely.\n"
        "- Keep proper nouns, brand names, and well-known technical terms natural for Brazilian tech/news readers.\n"
        "- Set `source_lang` to a short uppercase ISO code of the source language (e.g. EN, ZH, ES, FR, DE)."
    )

    chunks = split_html_chunks(article.get("html") or "")
    first_input = json.dumps(
        {"title": article.get("title", ""), "html": chunks[0]},
        ensure_ascii=False,
    )
    first_res = _call_gemini_with_fallback(
        client,
        models=models,
        system_instruction=system_instruction,
        input_text=first_input,
        schema=_TRANSLATE_SCHEMA,
    )
    first_data = json.loads(first_res.output_text or "{}")
    translated_title = str(first_data.get("title") or article.get("title", "")).strip()
    translated_parts = [str(first_data.get("html") or chunks[0])]
    source_lang = str(first_data.get("source_lang") or "").strip().upper() or "AUTO"

    for chunk in chunks[1:]:
        chunk_res = _call_gemini_with_fallback(
            client,
            models=models,
            system_instruction=system_instruction,
            input_text=json.dumps({"html": chunk}, ensure_ascii=False),
            schema=_CHUNK_SCHEMA,
        )
        chunk_data = json.loads(chunk_res.output_text or "{}")
        translated_parts.append(str(chunk_data.get("html") or chunk))

    updated = dict(article)
    updated.setdefault("original_title", article.get("title", ""))
    updated.setdefault("original_html", article.get("html", ""))
    updated["title"] = translated_title
    updated["html"] = "".join(translated_parts)
    updated["source_lang"] = source_lang
    updated["translated_to"] = target_lang
    return updated, True


def translate_article(
    article: dict[str, Any],
    *,
    target_lang: str = "pt-BR",
    cfg: dict[str, Any],
    client: Any = None,
    translate_fn: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Translate an article into `target_lang` using the configured backend."""
    if article.get("translated_to") == target_lang:
        return article, False

    if target_lang.lower().startswith("pt") and looks_portuguese(article):
        updated = dict(article)
        updated.setdefault("source_lang", "PT-BR")
        return updated, False

    backend = str(cfg.get("translator_backend") or "google").strip().lower()
    if client is not None or backend == "gemini":
        return _gemini_translate_article(article, target_lang=target_lang, cfg=cfg, client=client)
    return _google_translate_article(article, target_lang=target_lang, translate_fn=translate_fn)
