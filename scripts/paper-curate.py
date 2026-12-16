#!/usr/bin/env python3
"""Curate RSS candidates from candidates.json into queue.txt using Gemini.

Reads <data_dir>/candidates.json (produced by scripts/paper-feeds.py), applies
editorial rules (topic pillars, max per feed, drop deals/clickbait/dupes/paywalls),
writes <data_dir>/curation_report.json, and appends the chosen URLs to queue.txt.

Uses the current google-genai Interactions API (default model: gemini-4-hydrogen).
Requires GEMINI_API_KEY in the environment or repo-root .env file. When the key is
missing or an API error occurs, falls back to balanced round-robin selection if
`curate_fallback_on_error` is true.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_config import CFG, load, write_atomic_json  # noqa: E402

CURATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "selected": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "pillar": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "pillar", "reason"],
            },
        }
    },
    "required": ["selected"],
}


def _read_queue(path: Path) -> list[str]:
    if not path.exists():
        return []
    out: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        item = line.strip()
        if item and not item.startswith("#"):
            out.append(item)
    return out


def _append_queue(path: Path, urls: list[str]) -> int:
    existing = set(_read_queue(path))
    fresh = [u for u in urls if u not in existing]
    if not fresh:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        handle.seek(0)
        contents = handle.read()
        if contents and not contents.endswith("\n"):
            handle.write("\n")
        handle.write("".join(f"{u}\n" for u in fresh))
    return len(fresh)


def _recent_published_titles(data_dir: Path, max_editions: int = 3) -> list[str]:
    editions_path = data_dir / "editions.json"
    articles_dir = data_dir / "articles"
    if not editions_path.exists():
        return []
    try:
        state = json.loads(editions_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    editions = state.get("editions", {})
    titles: list[str] = []
    for ed_date in sorted(editions.keys(), reverse=True)[:max_editions]:
        for slug in editions[ed_date].get("slugs", []):
            art_file = articles_dir / f"{slug}.json"
            if not art_file.exists():
                continue
            try:
                art = json.loads(art_file.read_text(encoding="utf-8-sig"))
                title = art.get("original_title") or art.get("title")
                if title:
                    titles.append(str(title))
            except (OSError, ValueError):
                continue
    return titles[:40]


def round_robin_fallback(
    candidates: list[dict[str, Any]],
    *,
    target_count: int,
    max_per_feed: int,
) -> list[dict[str, Any]]:
    """Deterministic balanced fallback across pillars/feeds when Gemini is unavailable."""
    by_feed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in candidates:
        by_feed[str(item.get("feed") or "unknown")].append(item)

    feed_names = list(by_feed.keys())
    per_feed_counts: dict[str, int] = defaultdict(int)
    selected: list[dict[str, Any]] = []
    idx = 0
    while len(selected) < target_count and feed_names:
        progressed = False
        for feed in list(feed_names):
            if len(selected) >= target_count:
                break
            if max_per_feed > 0 and per_feed_counts[feed] >= max_per_feed:
                feed_names.remove(feed)
                continue
            bucket = by_feed[feed]
            if idx < len(bucket):
                cand = bucket[idx]
                selected.append(
                    {
                        "url": cand["url"],
                        "title": cand.get("title", ""),
                        "feed": feed,
                        "pillar": cand.get("pillar") or "Geral",
                        "reason": "Seleção balanceada automática (fallback).",
                    }
                )
                per_feed_counts[feed] += 1
                progressed = True
            else:
                feed_names.remove(feed)
        if not progressed:
            break
        idx += 1
    return selected


def build_curation_prompt(
    candidates: list[dict[str, Any]],
    *,
    cfg: dict[str, Any],
    recent_titles: list[str],
) -> tuple[str, str]:
    target_count = int(cfg.get("curate_target_count", 10))
    max_per_feed = int(cfg.get("curate_max_per_feed", 2))
    pillars = list(cfg.get("curation_pillars") or [])
    avoid = list(cfg.get("curation_avoid") or [])
    lang = str(cfg.get("language", "pt-BR"))

    reason_lang = "Brazilian Portuguese (pt-BR)" if lang.lower().startswith("pt") else "English"
    pillars_block = "\n".join(f"- {p}" for p in pillars) or "- High-signal longform articles and journalism"
    avoid_block = "\n".join(f"- {a}" for a in avoid) or "- Clickbait, deals, duplicates, paywalled stubs"

    system_instruction = (
        "You are the chief editor of a thoughtful daily morning newspaper read on an e-ink e-reader.\n"
        f"Select up to {target_count} of the best, most rewarding articles from the candidate list.\n\n"
        "Editorial pillars (aim for a balanced mix across all pillars, including 1-2 eclectic/international wild-cards):\n"
        f"{pillars_block}\n\n"
        "Strict exclusion rules:\n"
        f"{avoid_block}\n"
        f"- Pick at most {max_per_feed} articles from any single source feed.\n"
        "- Do not pick two candidates covering the exact same news story.\n"
        "- Do not repeat stories already covered in recent editions.\n"
        "- Only select candidate `id` numbers present in the input.\n\n"
        f"Write each `reason` in one short sentence in {reason_lang}. "
        "Order `selected` from strongest lead story to lightest closing read."
    )

    compact_candidates = [
        {
            "id": idx + 1,
            "feed": c.get("feed", ""),
            "pillar_hint": c.get("pillar", ""),
            "published": c.get("published", ""),
            "title": c.get("title", ""),
            "summary": (c.get("summary") or "")[:240],
        }
        for idx, c in enumerate(candidates)
    ]
    payload = {
        "target_count": target_count,
        "max_per_feed": max_per_feed,
        "already_covered_recently": recent_titles,
        "candidates": compact_candidates,
    }
    return system_instruction, json.dumps(payload, ensure_ascii=False, indent=2)


def curate_with_gemini(
    candidates: list[dict[str, Any]],
    *,
    cfg: dict[str, Any],
    recent_titles: list[str] | None = None,
    client: Any = None,
) -> list[dict[str, Any]]:
    """Use Gemini Interactions API to rank & filter candidates, validating IDs and caps."""
    if not candidates:
        return []
    if client is None:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is not set in environment or .env")
        from google import genai

        client = genai.Client(http_options={"timeout": 25000, "retry_options": {"attempts": 1}})

    system_instruction, user_payload = build_curation_prompt(
        candidates, cfg=cfg, recent_titles=recent_titles or []
    )
    model_candidates = [str(cfg.get("gemini_model") or "gemini-4-hydrogen")] + [
        str(m) for m in (cfg.get("gemini_fallback_models") or []) if m
    ]
    seen_models: list[str] = []
    for m in model_candidates:
        if m not in seen_models:
            seen_models.append(m)

    interaction = None
    last_exc: Exception | None = None
    for model_name in seen_models:
        try:
            interaction = client.interactions.create(
                model=model_name,
                system_instruction=system_instruction,
                input=user_payload,
                store=False,
                timeout=25.0,
                automatic_continuation=False,
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": CURATION_SCHEMA,
                },
            )
            break
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if any(k in msg for k in ("503", "429", "unavailable", "high demand", "overloaded", "resource_exhausted")):
                continue
            raise
    if interaction is None:
        raise last_exc or RuntimeError("All Gemini models failed")
    raw_text = interaction.output_text or ""
    parsed = json.loads(raw_text)
    raw_selected = parsed.get("selected", [])

    by_id = {idx + 1: cand for idx, cand in enumerate(candidates)}
    by_url = {cand["url"]: cand for cand in candidates}
    target_count = int(cfg.get("curate_target_count", 10))
    max_per_feed = int(cfg.get("curate_max_per_feed", 2))

    chosen: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    feed_counts: dict[str, int] = defaultdict(int)

    for entry in raw_selected:
        if len(chosen) >= target_count:
            break
        if not isinstance(entry, dict):
            continue
        cand = None
        if "id" in entry and isinstance(entry["id"], int):
            cand = by_id.get(entry["id"])
        if cand is None and entry.get("url"):
            cand = by_url.get(str(entry["url"]))
        if cand is None:
            continue  # drop hallucinated id/url
        url = cand["url"]
        if url in seen_urls:
            continue
        feed_name = str(cand.get("feed") or "unknown")
        if max_per_feed > 0 and feed_counts[feed_name] >= max_per_feed:
            continue
        seen_urls.add(url)
        feed_counts[feed_name] += 1
        chosen.append(
            {
                "url": url,
                "title": cand.get("title", ""),
                "feed": feed_name,
                "pillar": str(entry.get("pillar") or cand.get("pillar") or ""),
                "reason": str(entry.get("reason") or ""),
            }
        )
    return chosen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, help="path to config.json")
    parser.add_argument("--data-dir", type=Path, help="override data_dir")
    parser.add_argument("--dry-run", action="store_true", help="print curated picks without modifying queue.txt")
    args = parser.parse_args(argv)

    cfg = load(args.config) if args.config else dict(CFG)
    data_dir = (args.data_dir or Path(cfg["data_dir"])).expanduser()
    candidates_path = data_dir / "candidates.json"
    queue_path = data_dir / "queue.txt"
    report_path = data_dir / "curation_report.json"

    if not candidates_path.exists():
        print("No candidates.json found; nothing to curate.")
        return 0

    raw = json.loads(candidates_path.read_text(encoding="utf-8-sig"))
    candidates = list(raw.get("candidates") or [])
    if not candidates:
        print("candidates.json is empty; nothing to curate.")
        return 0

    recent_titles = _recent_published_titles(data_dir)
    mode = "gemini"
    error_note = ""
    try:
        selected = curate_with_gemini(candidates, cfg=cfg, recent_titles=recent_titles)
    except Exception as exc:
        if not cfg.get("curate_fallback_on_error", True):
            print(f"curation error: {exc}", file=sys.stderr)
            return 1
        mode = "fallback"
        error_note = str(exc)
        print(f"curation warning ({exc}); using round-robin fallback", file=sys.stderr)
        selected = round_robin_fallback(
            candidates,
            target_count=int(cfg.get("curate_target_count", 10)),
            max_per_feed=int(cfg.get("curate_max_per_feed", 2)),
        )

    if args.dry_run:
        for idx, item in enumerate(selected, 1):
            print(f"{idx:2d}. [{item['pillar']}] ({item['feed']}) {item['title']} — {item['reason']}")
        print(f"dry-run ({mode}): {len(selected)} selected from {len(candidates)} candidate(s)")
        return 0

    report = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode,
        "model": str(cfg.get("gemini_model") or "gemini-4-hydrogen"),
        "candidate_count": len(candidates),
        "selected_count": len(selected),
        "selected": selected,
    }
    if error_note:
        report["fallback_reason"] = error_note
    write_atomic_json(report_path, report)

    queued = _append_queue(queue_path, [item["url"] for item in selected])
    print(
        f"curated ({mode}): selected {len(selected)}/{len(candidates)} candidate(s), "
        f"queued {queued} -> {queue_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
