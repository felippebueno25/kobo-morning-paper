"""Shared configuration, PT-BR/EN localization, and cross-platform helpers.

Settings come from a JSON file. Lookup order:
  1. the path in the MORNING_PAPER_CONFIG environment variable
  2. ./config.json (the current working directory)
  3. config.json in the repository root (next to scripts/)

Secrets (GEMINI_API_KEY, optional CALIBRE_USERNAME / CALIBRE_PASSWORD) are loaded
from environment variables or a local .env file in the repo root (never config.json).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

# Prevent Windows cp1252 console crashes on CJK/emoji/accented titles.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_FEEDS: list[dict[str, Any]] = [
    # Pillar 1: Tech, Software Engineering & AI
    {"name": "Julia Evans", "url": "https://jvns.ca/atom.xml", "max_items": 4, "pillar": "Tech & IA"},
    {"name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/", "max_items": 5, "pillar": "Tech & IA"},
    {"name": "The Pragmatic Engineer", "url": "https://newsletter.pragmaticengineer.com/feed", "max_items": 4, "pillar": "Tech & IA"},
    {"name": "Lobsters", "url": "https://lobste.rs/rss", "max_items": 6, "pillar": "Tech & IA"},
    {"name": "One Useful Thing", "url": "https://www.oneusefulthing.org/feed", "max_items": 3, "pillar": "Tech & IA"},
    # Pillar 2: Brazil & World News / Geopolitics
    {"name": "BBC News Brasil", "url": "https://feeds.bbci.co.uk/portuguese/rss.xml", "max_items": 5, "pillar": "Brasil & Mundo"},
    {"name": "DW Brasil", "url": "https://rss.dw.com/xml/rss-br-all", "max_items": 5, "pillar": "Brasil & Mundo"},
    {"name": "Agência Pública", "url": "https://apublica.org/feed/", "max_items": 4, "pillar": "Brasil & Mundo"},
    {"name": "Outras Palavras", "url": "https://outraspalavras.net/feed/", "max_items": 4, "pillar": "Brasil & Mundo"},
    {"name": "Rest of World", "url": "https://restofworld.org/feed/latest/", "max_items": 4, "pillar": "Brasil & Mundo"},
    # Pillar 3: History, Philosophy, Society & Longform Essays
    {"name": "Aeon Essays", "url": "https://aeon.co/feed.rss", "max_items": 4, "pillar": "História & Ensaios"},
    {"name": "The Public Domain Review", "url": "https://publicdomainreview.org/rss.xml", "max_items": 4, "pillar": "História & Ensaios"},
    {"name": "The Conversation Brasil", "url": "https://theconversation.com/br/articles.atom", "max_items": 5, "pillar": "História & Ensaios"},
    {"name": "Nautilus", "url": "https://nautil.us/feed", "max_items": 4, "pillar": "História & Ensaios"},
    {"name": "Quanta Magazine", "url": "https://api.quantamagazine.org/feed/", "max_items": 4, "pillar": "História & Ensaios"},
    # Pillar 4: Eclectic International & Wild-Card Gems
    {"name": "Ruan Yifeng", "url": "https://feeds.feedburner.com/ruanyifeng", "max_items": 3, "pillar": "Descobertas"},
    {"name": "Colossal", "url": "https://www.thisiscolossal.com/feed/", "max_items": 4, "pillar": "Descobertas"},
    {"name": "Open Culture", "url": "https://www.openculture.com/feed", "max_items": 4, "pillar": "Descobertas"},
]

DEFAULTS: dict[str, Any] = {
    "data_dir": "~/morning-paper-data",
    "language": "pt-BR",
    "paper_title": "O Jornal da Manhã",
    "paper_tagline": "As Leituras Que Valem o Seu Tempo",
    "book_author": "O Jornal da Manhã",
    "edition_title_format": "{paper_title} — {date}",
    "max_age_days": 7,
    "max_editions": 7,
    "cover_width": 1264,
    "cover_height": 1680,
    "cover_grayscale": True,
    "lead_image_avoid_faces": True,
    "include_article_images": True,
    "max_article_images": 0,  # 0 = unlimited images per article
    "article_image_max_width": 1000,
    "min_image_dim": 120,
    "min_article_words": 250,
    "max_edition_articles": 10,
    "fonts_dir": "fonts",
    "masthead_font": "UnifrakturMaguntia-Book.ttf",
    "serif_bold_font": "PT_Serif-Web-Bold.ttf",
    "serif_regular_font": "PT_Serif-Web-Regular.ttf",
    # RSS / Atom intake
    "rss_feeds": [],
    "max_per_feed": 5,
    "max_feed_items": 60,
    # Gemini curation & translation
    "curation_enabled": True,
    "curate_command": "",
    "curate_target_count": 10,
    "curate_max_per_feed": 2,
    "curate_fallback_on_error": True,
    "curation_pillars": [
        "Tech, Software Engineering & AI (deep dives, dev essays, architecture, industry analysis)",
        "Brazil & World News / Geopolitics (in-depth journalism and context, not breaking noise)",
        "History, Philosophy, Society & Longform Essays (magazine-style deep reads)",
        "Eclectic International & Wild-Card Reads (surprising discoveries, global tech/culture like Ruan Yifeng, Atlas Obscura, Open Culture)",
    ],
    "curation_avoid": [
        "shopping deals, Black Friday, discounts, product promos, affiliate roundups",
        "clickbait, short link-only posts, podcasts or videos with no substantive prose",
        "duplicate coverage of the exact same news event across multiple feeds",
        "hard-paywalled teasers or stubs with only 1-2 paragraphs",
    ],
    "gemini_model": "gemini-3.5-flash-lite",
    "gemini_fallback_models": ["gemini-4-hydrogen"],
    "translate_articles": True,
    "translator_backend": "google",  # "google" (free, 0 tokens via deep-translator) or "gemini"
    # Calibre & Calibre-Web OPDS
    "calibre_enabled": True,
    "calibre_bin": "",
    "calibre_library": "",
    "calibre_tags": ["Jornal da Manhã"],
    "calibre_series": "O Jornal da Manhã",
    "calibre_web_app_db": "",
    "calibre_web_shelf": "",
}

_PT_WEEKDAYS = [
    "SEGUNDA-FEIRA",
    "TERÇA-FEIRA",
    "QUARTA-FEIRA",
    "QUINTA-FEIRA",
    "SEXTA-FEIRA",
    "SÁBADO",
    "DOMINGO",
]
_PT_MONTHS_LONG = [
    "",
    "JANEIRO",
    "FEVEREIRO",
    "MARÇO",
    "ABRIL",
    "MAIO",
    "JUNHO",
    "JULHO",
    "AGOSTO",
    "SETEMBRO",
    "OUTUBRO",
    "NOVEMBRO",
    "DEZEMBRO",
]
_PT_MONTHS_SHORT = [
    "",
    "jan.",
    "fev.",
    "mar.",
    "abr.",
    "mai.",
    "jun.",
    "jul.",
    "ago.",
    "set.",
    "out.",
    "nov.",
    "dez.",
]

STRINGS: dict[str, dict[str, str]] = {
    "pt-BR": {
        "daily_edition": "EDIÇÃO DIÁRIA",
        "vol_plain": "VOL. I  \u00b7  N\u00ba {n}",
        "vol_html": "VOL. I &middot; N&ordm; {n}",
        "article_singular": "ARTIGO",
        "article_plural": "ARTIGOS",
        "more_in_edition": "Mais nesta edição",
        "back_front_short": "&larr; Capa",
        "back_front_long": "&larr; Voltar para a Capa",
        "source": "fonte",
        "min_short": "min",
        "translated_from": "Traduzido do {lang}",
        "truncated_prefix": "[Truncado em ~{n} min.]",
        "continue_at": "Continue lendo em {domain}",
        "desc_fmt": "{title} edição nº {n} ({date}). Gerado em {stamp}.",
        "calibre_lang": "por",
        "html_lang": "pt-BR",
    },
    "en": {
        "daily_edition": "DAILY EDITION",
        "vol_plain": "VOL. I  \u00b7  No. {n}",
        "vol_html": "VOL. I &middot; No. {n}",
        "article_singular": "ARTICLE",
        "article_plural": "ARTICLES",
        "more_in_edition": "More in this edition",
        "back_front_short": "&larr; Front Page",
        "back_front_long": "&larr; Back to Front Page",
        "source": "source",
        "min_short": "min",
        "translated_from": "Translated from {lang}",
        "truncated_prefix": "[Truncated at ~{n} min.]",
        "continue_at": "Continue reading at {domain}",
        "desc_fmt": "{title} edition #{n} ({date}). Built {stamp}.",
        "calibre_lang": "eng",
        "html_lang": "en",
    },
}


def get_strings(lang: str | None = None) -> dict[str, str]:
    key = (lang or "pt-BR").strip()
    if key in STRINGS:
        return STRINGS[key]
    if key.lower().startswith("pt"):
        return STRINGS["pt-BR"]
    return STRINGS["en"]


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Load KEY=VALUE pairs from .env without overriding existing environment vars."""
    loaded: dict[str, str] = {}
    candidates = [Path(path)] if path else [Path.cwd() / ".env", REPO_ROOT / ".env"]
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen or not resolved.exists() or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
                loaded[key] = value
    return loaded


def config_path() -> Path:
    env = os.environ.get("MORNING_PAPER_CONFIG")
    if env:
        return Path(env).expanduser()
    for candidate in (Path.cwd() / "config.json", REPO_ROOT / "config.json"):
        if candidate.exists():
            return candidate
    return Path("config.json")


def load(path: Path | None = None) -> dict[str, Any]:
    load_dotenv()
    cfg = dict(DEFAULTS)
    target = Path(path).expanduser() if path else config_path()
    if target.exists():
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        cfg.update({k: v for k, v in raw.items() if not k.startswith("_")})
    return cfg


def slugify(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def fmt_long_date(dt: date | datetime, lang: str = "pt-BR") -> str:
    """Cross-platform localized long dateline without GNU-only %-d or OS locale dependency."""
    if lang.lower().startswith("pt"):
        weekday = _PT_WEEKDAYS[dt.weekday()]
        month = _PT_MONTHS_LONG[dt.month]
        return f"{weekday}, {dt.day} DE {month} DE {dt.year}"
    return f"{dt.strftime('%A, %B')} {dt.day}, {dt.year}".upper()


def fmt_short_date(dt: date | datetime, lang: str = "pt-BR") -> str:
    """Cross-platform localized short date like '26 nov. 2026' or 'Nov 26, 2026'."""
    if lang.lower().startswith("pt"):
        return f"{dt.day} {_PT_MONTHS_SHORT[dt.month]} {dt.year}"
    return f"{dt.strftime('%b')} {dt.day}, {dt.year}"


def write_atomic_json(path: Path, data: Any) -> None:
    """Write JSON atomically on both Windows and POSIX."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def find_calibredb(configured: str = "") -> str | None:
    """Locate calibredb executable on Windows or POSIX."""
    if configured:
        expanded = str(Path(configured).expanduser())
        if Path(expanded).exists():
            return expanded
        found = shutil.which(configured)
        if found:
            return found
    found = shutil.which("calibredb")
    if found:
        return found
    for default_win in (
        r"C:\Program Files\Calibre2\calibredb.exe",
        r"C:\Program Files (x86)\Calibre2\calibredb.exe",
    ):
        if Path(default_win).exists():
            return default_win
    return None


CFG = load()
DATA_DIR = Path(CFG["data_dir"]).expanduser()
