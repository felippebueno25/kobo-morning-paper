#!/usr/bin/env python3
"""Queue article URLs into queue.txt (and optionally pinned.txt).

Accepted inputs:
  - Direct URL arguments:  python scripts/paper-queue.py https://example.com/a https://example.com/b
  - Prefixed lines from stdin or a message file:
        koreader: https://example.com/a
        read: <https://example.org/b>
        paper: https://example.net/c
        kobo: https://example.com/d
  - Bare URLs from stdin or a file when --bare is passed.

Options:
  --pin         Also add the URL(s) to pinned.txt so they bypass max_age_days.
  --store       Fetch newly queued URLs now and report freshness against the next build.
  --build-date  Override freshness target date (YYYY-MM-DD, default next local 6 AM).
  --data-dir    Override data_dir from config.json.

Exit 3 means no matching URL was found in the input.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_config import CFG, load, slugify  # noqa: E402

PREFIX_LINE = re.compile(
    r"^\s*(?:koreader|read|paper|kobo):\s*(?:<\s*(https?://[^<>\s]+)\s*>|(https?://[^<>\s]+))\s*$",
    re.I,
)
BARE_URL = re.compile(r"^\s*(?:<\s*(https?://[^<>\s]+)\s*>|(https?://[^<>\s]+))\s*$", re.I)


def _load_builder():
    spec = importlib.util.spec_from_file_location(
        "paper_build", Path(__file__).with_name("paper-build.py")
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def extract_urls(message: str, *, allow_bare: bool = False) -> list[str]:
    urls: list[str] = []
    for line in message.splitlines():
        match = PREFIX_LINE.fullmatch(line)
        if not match and allow_bare:
            match = BARE_URL.fullmatch(line)
        if match:
            urls.append(match.group(1) or match.group(2))
    return urls


def next_build_date(now: datetime | None = None) -> date:
    now = now or datetime.now()
    scheduled = now.replace(hour=6, minute=0, second=0, microsecond=0)
    return (scheduled if now < scheduled else scheduled + timedelta(days=1)).date()


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            out.append(stripped)
    return out


def _append_lines(path: Path, urls: list[str]) -> None:
    if not urls:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        handle.seek(0)
        contents = handle.read()
        if contents and not contents.endswith("\n"):
            handle.write("\n")
        handle.write("".join(f"{u}\n" for u in urls))


def _load_seen(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    if isinstance(data, dict) and isinstance(data.get("urls"), dict):
        return set(data["urls"].keys())
    if isinstance(data, list):
        return {str(u) for u in data}
    return set()


def queue_urls(
    urls: list[str],
    *,
    data_dir: Path,
    pin: bool = False,
) -> tuple[list[str], int, int]:
    """Append unseen URLs to queue.txt (and optionally pinned.txt).

    Returns (newly_queued, skipped_duplicates, newly_pinned).
    """
    queue_path = data_dir / "queue.txt"
    pinned_path = data_dir / "pinned.txt"
    articles_dir = data_dir / "articles"
    seen_path = data_dir / "seen_urls.json"

    existing_queue = set(_read_lines(queue_path))
    seen_history = _load_seen(seen_path)
    existing_pinned = set(_read_lines(pinned_path))

    new_queue: list[str] = []
    new_pins: list[str] = []
    skipped = 0

    for url in urls:
        already_have = (
            url in existing_queue
            or url in seen_history
            or (articles_dir / f"{slugify(url)}.json").exists()
        )
        if already_have:
            skipped += 1
        else:
            new_queue.append(url)
            existing_queue.add(url)
        if pin and url not in existing_pinned:
            new_pins.append(url)
            existing_pinned.add(url)

    _append_lines(queue_path, new_queue)
    if new_pins:
        _append_lines(pinned_path, new_pins)
    return new_queue, skipped, len(new_pins)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="URLs (http/https) or a single message file path (omit to read stdin)",
    )
    parser.add_argument("--bare", action="store_true", help="accept bare URLs without prefix in stdin/file")
    parser.add_argument("--pin", action="store_true", help="also add URLs to pinned.txt")
    parser.add_argument("--store", action="store_true", help="fetch newly queued URLs now")
    parser.add_argument(
        "--build-date",
        type=date.fromisoformat,
        help="freshness target YYYY-MM-DD (default: next local 6 AM)",
    )
    parser.add_argument("--config", type=Path, help="path to config.json")
    parser.add_argument("--data-dir", type=Path, help="override data_dir")
    args = parser.parse_args(argv)

    cfg = load(args.config) if args.config else dict(CFG)
    data_dir = (args.data_dir or Path(cfg["data_dir"])).expanduser()

    urls: list[str] = []
    if args.inputs:
        if len(args.inputs) == 1 and not re.match(r"^https?://", args.inputs[0], re.I):
            msg_path = Path(args.inputs[0])
            message = msg_path.read_text(encoding="utf-8")
            urls = extract_urls(message, allow_bare=args.bare)
        else:
            for item in args.inputs:
                cleaned = item.strip().strip("<>")
                if re.match(r"^https?://\S+$", cleaned, re.I):
                    urls.append(cleaned)
                else:
                    urls.extend(extract_urls(item, allow_bare=args.bare))
    else:
        message = sys.stdin.read()
        urls = extract_urls(message, allow_bare=args.bare)

    if not urls:
        print("No valid URL or prefixed line (koreader:/read:/paper:/kobo:) found.", file=sys.stderr)
        return 3

    new, skipped, pinned_count = queue_urls(urls, data_dir=data_dir, pin=args.pin)
    stored, failed = 0, []
    if args.store and new:
        builder = _load_builder()
        builder.configure_paths(data_dir, cfg)
        build_date = args.build_date or next_build_date()
        max_age = int(cfg.get("max_age_days", 7))
        cutoff = (build_date - timedelta(days=max_age)).isoformat()
        stored, failed = builder.store_new(new)
        failures = dict(failed)
        for url in new:
            if url in failures:
                print(f"{url} | failed: {failures[url]}")
                continue
            article = json.loads((data_dir / "articles" / f"{slugify(url)}.json").read_text(encoding="utf-8"))
            verdict = "fresh" if (args.pin or builder._date_key(article) >= cutoff) else "stale"
            title = " ".join(article["title"].split())
            published = " ".join((article.get("published") or "unknown").split())
            print(
                f"{url} | {title} | published: {published} | {verdict} "
                f"for build {build_date} (max {max_age} days)"
            )

    summary = f"queued: {len(new)}, skipped as duplicate: {skipped}"
    if args.pin:
        summary += f", pinned: {pinned_count}"
    if args.store:
        summary += f", stored: {stored}, failed: {len(failed)}"
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
