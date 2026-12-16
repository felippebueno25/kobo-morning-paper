"""Offline test suite for KOReader Morning Paper (Windows-compatible, no network, no Calibre)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def _load_script(name: str, filename: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _write_article(articles_dir: Path, slugify_fn, *, url: str, title: str, published: str, html: str | None = None):
    articles_dir.mkdir(parents=True, exist_ok=True)
    slug = slugify_fn(url)
    payload = {
        "url": url,
        "title": title,
        "domain": "example.com",
        "published": published,
        "saved": f"{published}T06:00:00+00:00",
        "image": None,
        "html": html or f"<p>{title} body paragraph with clean prose for testing.</p>",
    }
    (articles_dir / f"{slug}.json").write_text(json.dumps(payload), encoding="utf-8")
    return slug


def test_dry_build_makes_koreader_epub(tmp_path):
    shutil.copytree(ROOT / "fixtures" / "articles", tmp_path / "articles")
    env = os.environ.copy()
    env["MORNING_PAPER_CONFIG"] = str(tmp_path / "none.json")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "paper-build.py"),
            "--dry-build",
            str(tmp_path),
            "--date",
            "2099-01-02",
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    dated_epub = tmp_path / "editions" / "morning-paper-2099-01-02.epub"
    latest_epub = tmp_path / "latest.epub"
    assert dated_epub.exists()
    assert latest_epub.exists()

    with zipfile.ZipFile(dated_epub) as zf:
        names = zf.namelist()
        assert "mimetype" in names
        assert "EPUB/frontpage.xhtml" in names
        assert "EPUB/styles/paper.css" in names
        assert "EPUB/art_0.xhtml" in names
        assert "EPUB/art_1.xhtml" in names
        assert "EPUB/cover.jpg" in names
        # Confirm baked Kobo JPEG front-page blocks are gone.
        assert not any("fp_0.jpg" in n for n in names)

        frontpage = zf.read("EPUB/frontpage.xhtml").decode("utf-8")
        art0 = zf.read("EPUB/art_0.xhtml").decode("utf-8")
        css = zf.read("EPUB/styles/paper.css").decode("utf-8")

    assert 'href="art_0.xhtml"' in frontpage or "href='art_0.xhtml'" in frontpage
    assert 'href="art_1.xhtml"' in frontpage or "href='art_1.xhtml'" in frontpage
    assert "Example Article" in frontpage
    assert "Example Article" in art0
    assert "frontpage.xhtml" in art0
    # Confirm 5,200-char Kobo footnote-popup filler hack is completely removed.
    assert len(art0) < 3500
    assert "background: white" not in css.lower() and "background-color: white" not in css.lower()


def test_fresh_per_edition_and_same_day_rebuild(tmp_path):
    builder = _load_script("paper_build_test", "paper-build.py")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "data_dir": str(tmp_path),
                "calibre_enabled": False,
                "max_age_days": 7,
                "max_editions": 7,
                "min_article_words": 0,
            }
        ),
        encoding="utf-8",
    )

    articles_dir = tmp_path / "articles"
    slug_a = _write_article(articles_dir, builder.slugify, url="https://example.com/a", title="Story A", published="2026-11-26")
    slug_b = _write_article(articles_dir, builder.slugify, url="https://example.com/b", title="Story B", published="2026-11-26")

    # Day 1 build: A and B -> edition #1.
    assert builder.main(["--config", str(cfg_path), "--date", "2026-11-26"]) == 0
    state = json.loads((tmp_path / "editions.json").read_text(encoding="utf-8"))
    assert state["next_edition"] == 2
    assert state["editions"]["2026-11-26"]["edition"] == 1
    assert set(state["editions"]["2026-11-26"]["slugs"]) == {slug_a, slug_b}

    # Same-day rebuild after adding C: still edition #1, now A + B + C.
    slug_c = _write_article(articles_dir, builder.slugify, url="https://example.com/c", title="Story C", published="2026-11-26")
    assert builder.main(["--config", str(cfg_path), "--date", "2026-11-26"]) == 0
    state = json.loads((tmp_path / "editions.json").read_text(encoding="utf-8"))
    assert state["next_edition"] == 2
    assert state["editions"]["2026-11-26"]["edition"] == 1
    assert set(state["editions"]["2026-11-26"]["slugs"]) == {slug_a, slug_b, slug_c}

    # Day 2 build after adding D: edition #2 contains ONLY D (no repeats from Day 1).
    slug_d = _write_article(articles_dir, builder.slugify, url="https://example.com/d", title="Story D", published="2026-11-27")
    assert builder.main(["--config", str(cfg_path), "--date", "2026-11-27"]) == 0
    state = json.loads((tmp_path / "editions.json").read_text(encoding="utf-8"))
    assert state["next_edition"] == 3
    assert state["editions"]["2026-11-27"]["edition"] == 2
    assert state["editions"]["2026-11-27"]["slugs"] == [slug_d]

    # Day 3 with no new articles: skips cleanly without creating an empty edition.
    assert builder.main(["--config", str(cfg_path), "--date", "2026-11-28"]) == 0
    state = json.loads((tmp_path / "editions.json").read_text(encoding="utf-8"))
    assert "2026-11-28" not in state["editions"]
    assert state["next_edition"] == 3

    # Verify seen_urls.json recorded all published URLs.
    seen = json.loads((tmp_path / "seen_urls.json").read_text(encoding="utf-8"))
    assert set(seen["urls"].keys()) == {
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
        "https://example.com/d",
    }


def test_rss_and_atom_feed_collector(tmp_path):
    feeds_mod = _load_script("paper_feeds_test", "paper-feeds.py")

    rss_xml = tmp_path / "rss.xml"
    rss_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <title>Sample RSS</title>
          <item>
            <title>Fresh RSS One</title>
            <link>https://example.com/rss-1</link>
            <pubDate>Thu, 26 Nov 2026 05:00:00 GMT</pubDate>
            <description>&lt;p&gt;Summary one.&lt;/p&gt;</description>
          </item>
          <item>
            <title>Already Seen RSS</title>
            <link>https://example.com/already-seen</link>
            <pubDate>Thu, 26 Nov 2026 04:00:00 GMT</pubDate>
          </item>
          <item>
            <title>Stale RSS Story</title>
            <link>https://example.com/stale</link>
            <pubDate>Thu, 01 Oct 2026 04:00:00 GMT</pubDate>
          </item>
          <item>
            <title>Fresh RSS Two</title>
            <link>https://example.com/rss-2</link>
            <pubDate>Wed, 25 Nov 2026 05:00:00 GMT</pubDate>
          </item>
        </channel></rss>""",
        encoding="utf-8",
    )

    atom_xml = tmp_path / "atom.xml"
    atom_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Sample Atom</title>
          <entry>
            <title>Fresh Atom Story</title>
            <link href="https://example.org/atom-1"/>
            <updated>2026-11-26T08:00:00Z</updated>
            <summary>Atom summary text.</summary>
          </entry>
          <entry>
            <title>Already Queued Atom</title>
            <link href="https://example.org/queued"/>
            <updated>2026-11-26T07:00:00Z</updated>
          </entry>
        </feed>""",
        encoding="utf-8",
    )

    candidates, errors = feeds_mod.collect_feed_entries(
        [
            {"name": "My RSS", "url": str(rss_xml), "max_items": 1},
            str(atom_xml),
        ],
        max_age_days=7,
        max_per_feed=5,
        max_feed_items=10,
        seen_urls={"https://example.com/already-seen"},
        queued_urls={"https://example.org/queued"},
        today_date=date(2026, 11, 26),
    )
    assert errors == []
    urls = [c["url"] for c in candidates]
    # rss-2 dropped by max_items=1, already-seen & queued skipped, stale filtered out.
    assert set(urls) == {"https://example.com/rss-1", "https://example.org/atom-1"}

    # Test CLI with --candidates-only vs direct queue append (when curation_enabled is false).
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"data_dir": str(tmp_path), "max_age_days": 36500, "curation_enabled": False}),
        encoding="utf-8",
    )
    assert feeds_mod.main(
        ["--config", str(cfg_path), "--feed-file", str(atom_xml), "--candidates-only"]
    ) == 0
    assert (tmp_path / "candidates.json").exists()
    assert not (tmp_path / "queue.txt").exists()

    assert feeds_mod.main(["--config", str(cfg_path), "--feed-file", str(atom_xml)]) == 0
    queued_lines = (tmp_path / "queue.txt").read_text(encoding="utf-8").splitlines()
    assert "https://example.org/atom-1" in queued_lines


def test_queue_intake_prefixes_bare_and_pin(tmp_path):
    qmod = _load_script("paper_queue_test", "paper-queue.py")
    msg = (
        "ignore this\n"
        "koreader: https://example.com/a\n"
        "read: <https://example.org/b>\n"
        "paper: https://example.net/c\n"
        "kobo: https://example.com/d\n"
        "https://example.com/bare\n"
    )
    assert qmod.extract_urls(msg, allow_bare=False) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://example.net/c",
        "https://example.com/d",
    ]
    assert qmod.extract_urls(msg, allow_bare=True)[-1] == "https://example.com/bare"

    (tmp_path / "seen_urls.json").write_text(
        json.dumps({"urls": {"https://example.com/a": "2026-11-20"}}),
        encoding="utf-8",
    )
    new, skipped, pinned = qmod.queue_urls(
        ["https://example.com/a", "https://example.org/b", "https://example.org/b"],
        data_dir=tmp_path,
        pin=True,
    )
    assert new == ["https://example.org/b"]
    assert skipped == 2
    assert pinned == 2
    assert (tmp_path / "queue.txt").read_text(encoding="utf-8").splitlines() == ["https://example.org/b"]
    assert set((tmp_path / "pinned.txt").read_text(encoding="utf-8").splitlines()) == {
        "https://example.com/a",
        "https://example.org/b",
    }


def test_calibre_publish_replace_and_prune(tmp_path):
    builder = _load_script("paper_build_calibre_test", "paper-build.py")
    cfg = {
        "book_author": "The Morning Paper",
        "calibre_tags": ["Morning Paper", "News"],
        "calibre_series": "The Morning Paper",
        "max_editions": 2,
    }
    builder.configure_paths(tmp_path, cfg)

    calls: list[list[str]] = []

    def fake_runner(args, _cfg):
        calls.append(args)
        if args[0] == "add":
            return SimpleNamespace(returncode=0, stdout="Added book ids: 77\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="OK\n", stderr="")

    epub_file = tmp_path / "editions" / "morning-paper-2026-11-26.epub"
    epub_file.parent.mkdir(parents=True, exist_ok=True)
    epub_file.write_bytes(b"fake-epub")
    cover_file = tmp_path / "cover.jpg"
    cover_file.write_bytes(b"fake-jpg")

    # 1. Fresh add
    book_id = builder.publish_to_calibre(
        epub_file,
        cover_file,
        edition_title="The Morning Paper — 2026-11-26",
        edition_num=5,
        existing_book_id=None,
        cfg=cfg,
        runner=fake_runner,
    )
    assert book_id == 77
    assert calls[0][0] == "add"
    assert "--languages" in calls[0] and "por" in calls[0]
    assert "--tags" in calls[0] and "Morning Paper,News" in calls[0]
    assert "--series" in calls[0] and "--series-index" in calls[0]
    assert calls[1][0] == "set_metadata" and f"cover:{cover_file}" in calls[1]

    # 1b. Localized calibredb add output (e.g. Portuguese)
    def fake_pt_runner(args, _cfg):
        if args[0] == "add":
            return SimpleNamespace(returncode=0, stdout="IDs de livro adicionados: 91\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="OK\n", stderr="")

    pt_id = builder.publish_to_calibre(
        epub_file,
        cover_file,
        edition_title="The Morning Paper — 2026-11-26",
        edition_num=5,
        existing_book_id=None,
        cfg=cfg,
        runner=fake_pt_runner,
    )
    assert pt_id == 91

    # 2. Same-day replace
    calls.clear()
    same_id = builder.publish_to_calibre(
        epub_file,
        cover_file,
        edition_title="The Morning Paper — 2026-11-26",
        edition_num=5,
        existing_book_id=77,
        cfg=cfg,
        runner=fake_runner,
    )
    assert same_id == 77
    assert calls[0] == ["add_format", "77", str(epub_file)]
    assert calls[1][0] == "set_metadata"

    # 3. Auto-pruning beyond max_editions=2
    old_epub = tmp_path / "editions" / "morning-paper-2026-11-20.epub"
    old_epub.write_bytes(b"old")
    (tmp_path / "articles").mkdir(exist_ok=True)
    old_art = tmp_path / "articles" / "oldslug.json"
    old_art.write_text("{}", encoding="utf-8")
    kept_art = tmp_path / "articles" / "keptslug.json"
    kept_art.write_text("{}", encoding="utf-8")

    state = {
        "next_edition": 4,
        "editions": {
            "2026-11-20": {"edition": 1, "book_id": 11, "epub": "editions/morning-paper-2026-11-20.epub", "slugs": ["oldslug"]},
            "2026-11-25": {"edition": 2, "book_id": 12, "epub": "editions/morning-paper-2026-11-25.epub", "slugs": ["keptslug"]},
            "2026-11-26": {"edition": 3, "book_id": 77, "epub": "editions/morning-paper-2026-11-26.epub", "slugs": ["keptslug"]},
        },
    }
    calls.clear()
    pruned = builder.prune_old_editions(state, cfg, calibre_enabled=True, runner=fake_runner)
    assert pruned == [11]
    assert calls == [["remove", "11"]]
    assert "2026-11-20" not in state["editions"]
    assert not old_epub.exists()
    assert not old_art.exists()
    assert kept_art.exists()


def test_calibre_web_shelf_sync(tmp_path):
    builder = _load_script("paper_build_shelf_test", "paper-build.py")
    app_db = tmp_path / "app.db"
    conn = sqlite3.connect(str(app_db))
    conn.execute("CREATE TABLE shelf (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute(
        "CREATE TABLE book_shelf_link (id INTEGER PRIMARY KEY, book_id INTEGER, [order] INTEGER, shelf INTEGER, date_added TEXT)"
    )
    conn.execute("INSERT INTO shelf (id, name) VALUES (3, 'Morning Paper')")
    conn.execute(
        "INSERT INTO book_shelf_link (book_id, [order], shelf, date_added) VALUES (11, 1, 3, '2026-11-20 06:00:00')"
    )
    conn.commit()
    conn.close()

    cfg = {"calibre_web_app_db": str(app_db), "calibre_web_shelf": "morning paper"}
    assert builder.sync_calibre_web_shelf(77, [11], cfg) is True
    # Idempotent second call should not duplicate book 77.
    assert builder.sync_calibre_web_shelf(77, [], cfg) is True

    conn = sqlite3.connect(str(app_db))
    rows = conn.execute("SELECT book_id, shelf FROM book_shelf_link ORDER BY book_id").fetchall()
    conn.close()
    assert rows == [(77, 3)]


def test_ptbr_localization_and_dotenv(tmp_path, monkeypatch):
    cfg_mod = _load_script("paper_config_test", "paper_config.py")
    assert cfg_mod.fmt_long_date(date(2026, 11, 26), lang="pt-BR") == "QUINTA-FEIRA, 26 DE NOVEMBRO DE 2026"
    assert cfg_mod.fmt_short_date(date(2026, 11, 26), lang="pt-BR") == "26 nov. 2026"
    assert cfg_mod.fmt_long_date(date(2026, 11, 26), lang="en") == "THURSDAY, NOVEMBER 26, 2026"

    # Test .env loading without overriding existing env vars.
    env_file = tmp_path / ".env"
    env_file.write_text("# comment\nTEST_KMP_NEW='abc123'\nTEST_KMP_EXISTING=from_file\n", encoding="utf-8")
    monkeypatch.delenv("TEST_KMP_NEW", raising=False)
    monkeypatch.setenv("TEST_KMP_EXISTING", "from_os")
    cfg_mod.load_dotenv(env_file)
    assert os.environ["TEST_KMP_NEW"] == "abc123"
    assert os.environ["TEST_KMP_EXISTING"] == "from_os"

    # Verify PT-BR strings inside dry-built EPUB.
    shutil.copytree(ROOT / "fixtures" / "articles", tmp_path / "articles")
    env = os.environ.copy()
    env["MORNING_PAPER_CONFIG"] = str(tmp_path / "none.json")
    res = subprocess.run(
        [sys.executable, str(SCRIPTS / "paper-build.py"), "--dry-build", str(tmp_path), "--date", "2099-01-02"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    with zipfile.ZipFile(tmp_path / "editions" / "morning-paper-2099-01-02.epub") as zf:
        fp = zf.read("EPUB/frontpage.xhtml").decode("utf-8")
        art0 = zf.read("EPUB/art_0.xhtml").decode("utf-8")
    assert "O Jornal da Manhã" in fp
    assert "2 DE JANEIRO DE 2099" in fp
    assert "Mais nesta edição" in fp
    assert "pt-BR" in fp
    assert "Capa" in art0


def test_gemini_curator_validation_and_fallback(tmp_path):
    curate = _load_script("paper_curate_test", "paper-curate.py")
    candidates = [
        {"url": "https://a.test/1", "title": "A1", "feed": "FeedA", "pillar": "Tech & AI", "published": "2026-11-26", "summary": "Deep dive 1"},
        {"url": "https://a.test/2", "title": "A2", "feed": "FeedA", "pillar": "Tech & AI", "published": "2026-11-26", "summary": "Deep dive 2"},
        {"url": "https://a.test/3", "title": "A3", "feed": "FeedA", "pillar": "Tech & AI", "published": "2026-11-26", "summary": "Third from same feed"},
        {"url": "https://b.test/1", "title": "B1", "feed": "FeedB", "pillar": "Brasil & Mundo", "published": "2026-11-26", "summary": "News"},
    ]

    class FakeInteractions:
        def create(self, **kwargs):
            assert kwargs["store"] is False
            assert kwargs["response_format"]["mime_type"] == "application/json"
            payload = {
                "selected": [
                    {"id": 1, "pillar": "Tech & AI", "reason": "Excelente análise técnica."},
                    {"id": 2, "pillar": "Tech & AI", "reason": "Bom ensaio."},
                    {"id": 3, "pillar": "Tech & AI", "reason": "Excede limite por feed."},
                    {"id": 999, "pillar": "Fake", "reason": "ID alucinado deve ser ignorado."},
                    {"id": 4, "pillar": "Brasil & Mundo", "reason": "Contexto relevante."},
                ]
            }
            return SimpleNamespace(output_text=json.dumps(payload))

    fake_client = SimpleNamespace(interactions=FakeInteractions())
    cfg = {"gemini_model": "gemini-4-hydrogen", "curate_target_count": 10, "curate_max_per_feed": 2, "language": "pt-BR"}
    picked = curate.curate_with_gemini(candidates, cfg=cfg, client=fake_client)
    # ID 3 dropped by curate_max_per_feed=2; ID 999 dropped as hallucinated.
    assert [p["url"] for p in picked] == ["https://a.test/1", "https://a.test/2", "https://b.test/1"]

    # Round-robin fallback enforces max_per_feed and balances feeds.
    fb = curate.round_robin_fallback(candidates, target_count=3, max_per_feed=1)
    assert [p["url"] for p in fb] == ["https://a.test/1", "https://b.test/1"]


def test_ptbr_translator_skip_translate_and_cache(tmp_path):
    trans = _load_script("paper_translate_test", "paper_translate.py")
    builder = _load_script("paper_build_trans_test", "paper-build.py")
    cfg = {"gemini_model": "gemini-4-hydrogen", "language": "pt-BR", "translate_articles": True}
    builder.configure_paths(tmp_path, cfg)

    calls = 0

    class FakeInteractions:
        def create(self, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                output_text=json.dumps(
                    {
                        "source_lang": "ZH",
                        "title": "Semanal de Tecnologia #421",
                        "html": "<p>Texto traduzido com <code>print('ok')</code> preservado.</p>",
                    }
                )
            )

    fake_client = SimpleNamespace(interactions=FakeInteractions())

    # 1. Article already in Portuguese skips Gemini completely.
    pt_art = {
        "url": "https://manualdousuario.net/teste/",
        "domain": "manualdousuario.net",
        "title": "Como funciona o jornal diário",
        "html": "<p>Este artigo já está em português e não precisa ser traduzido para nossa edição.</p>",
    }
    out_pt, did_pt = trans.translate_article(pt_art, target_lang="pt-BR", cfg=cfg, client=fake_client)
    assert did_pt is False
    assert calls == 0

    # 2. Chinese article translates once and caches in articles/<slug>.json.
    zh_url = "https://www.ruanyifeng.com/blog/2026/11/weekly-421.html"
    slug = builder.slugify(zh_url)
    zh_art = {
        "_slug": slug,
        "url": zh_url,
        "domain": "ruanyifeng.com",
        "title": "科技爱好者周刊（第 421 期）",
        "html": "<p>这是一篇关于人工智能和软件工程的文章。</p>",
    }
    (tmp_path / "articles").mkdir(parents=True, exist_ok=True)
    res1 = builder.translate_selected_articles([zh_art], cfg, client=fake_client)
    assert calls == 1
    assert res1[0]["title"] == "Semanal de Tecnologia #421"
    assert res1[0]["source_lang"] == "ZH"
    assert res1[0]["translated_to"] == "pt-BR"
    cached = json.loads((tmp_path / "articles" / f"{slug}.json").read_text(encoding="utf-8"))
    assert cached["translated_to"] == "pt-BR"

    # 3. Second call with cached article makes zero API calls.
    cached["_slug"] = slug
    res2 = builder.translate_selected_articles([cached], cfg, client=fake_client)
    assert calls == 1
    assert res2[0]["title"] == "Semanal de Tecnologia #421"

    # 4. Zero-token Google backend preserves HTML tags and leaves <code> untouched.
    google_cfg = {"language": "pt-BR", "translate_articles": True, "translator_backend": "google"}
    en_art = {
        "url": "https://example.com/en-post",
        "domain": "example.com",
        "title": "Hello World",
        "html": "<p>First paragraph with <em>emphasis</em> and <code>keep_this_code()</code> here.</p><pre>raw_block()</pre>",
    }
    out_g, did_g = trans.translate_article(
        en_art,
        target_lang="pt-BR",
        cfg=google_cfg,
        translate_fn=lambda text: "\n".join(
            line if "KMP_SEG" in line else f"[PT]{line}" for line in text.splitlines()
        ),
    )
    assert did_g is True
    assert out_g["translated_to"] == "pt-BR"
    assert out_g["title"] == "[PT]Hello World"
    assert "<code>keep_this_code()</code>" in out_g["html"]
    assert "<pre>raw_block()</pre>" in out_g["html"]
    assert "<em>[PT]emphasis</em>" in out_g["html"]


def test_inline_article_images_unlimited_filter_and_resize():
    from ebooklib import epub
    from PIL import Image

    builder = _load_script("paper_build_imgs_test", "paper-build.py")
    book = epub.EpubBook()

    big_img = Image.new("RGB", (1400, 700), (100, 120, 140))
    med_img = Image.new("RGB", (500, 400), (80, 90, 100))
    tiny_icon = Image.new("RGB", (48, 48), (200, 200, 200))

    fake_images = {
        "https://cdn.test/big.jpg": big_img,
        "https://cdn.test/med1.jpg": med_img,
        "https://cdn.test/med2.jpg": med_img,
        "https://cdn.test/icon.png": tiny_icon,
        "https://cdn.test/broken.jpg": None,
    }
    html = (
        "<p>Intro</p>"
        "<img src='https://cdn.test/big.jpg' alt='Big'/>"
        "<img src='https://cdn.test/icon.png' alt='Tiny'/>"
        "<img src='/med1.jpg' alt='Rel'/>"
        "<img src='https://cdn.test/med2.jpg' alt='Third'/>"
        "<img src='https://cdn.test/broken.jpg' alt='Broken'/>"
    )
    cfg = {
        "include_article_images": True,
        "max_article_images": 0,  # unlimited
        "article_image_max_width": 1000,
        "min_image_dim": 120,
        "cover_grayscale": True,
    }
    rewritten, count = builder._embed_article_images(
        book,
        html,
        art_idx=0,
        base_url="https://cdn.test/article",
        cfg=cfg,
        image_loader=lambda u: fake_images.get(u),
    )
    assert count == 3  # big + med1 + med2; tiny icon and broken img dropped
    assert "images/art_0_0.jpg" in rewritten
    assert "images/art_0_1.jpg" in rewritten
    assert "images/art_0_2.jpg" in rewritten
    assert "icon.png" not in rewritten
    assert "broken.jpg" not in rewritten

    # Verify big image was resized down to 1000x500.
    from io import BytesIO

    first_item = next(it for it in book.get_items() if it.file_name == "images/art_0_0.jpg")
    resized = Image.open(BytesIO(first_item.content))
    assert resized.size == (1000, 500)


def test_editorial_cleanup_rss_fallback_and_video_filter(tmp_path):
    builder = _load_script("paper_build_clean_test", "paper-build.py")
    feeds_mod = _load_script("paper_feeds_video_test", "paper-feeds.py")

    assert builder._clean_title("Trabuco aceita convite - BBC News Brasil") == "Trabuco aceita convite"
    assert builder._clean_title("Garage v2.6.0 released | Garage blog") == "Garage v2.6.0 released"
    assert builder._clean_title("Os roedores da Tailândia - Nautilus") == "Os roedores da Tailândia"

    raw_html = (
        "<h1>Trabuco aceita convite</h1>"
        "<p>Author, Fulano de Tal Published Tempo de leitura: 5 min</p>"
        "<p>Parágrafo principal com o conteúdo jornalístico real.</p>"
        "<p>Gostando do site? Assine nosso boletim informativo gratuito.</p>"
    )
    cleaned = builder._clean_article_html(raw_html, title="Trabuco aceita convite", base_url="https://ex.test/p")
    assert "<h1>" not in cleaned
    assert "Author, Fulano" not in cleaned
    assert "Assine nosso boletim" not in cleaned
    assert "Parágrafo principal" in cleaned

    # Generic RSS full-content fallback builds a complete article when HTTP fails.
    long_prose = " ".join(["Palavra"] * 120)
    cand = {
        "title": "Artigo completo via RSS | Meu Blog",
        "published": "2026-11-27",
        "content_html": f"<p>{long_prose}</p><p><img src='/foto.jpg'/></p>" + ("<p>Mais contexto detalhado sobre o assunto.</p>" * 25),
    }
    fb = builder._extract_from_rss_fallback("https://ex.test/post", cand, include_images=True)
    assert fb is not None
    assert fb["title"] == "Artigo completo via RSS"
    assert fb["image"] == "https://ex.test/foto.jpg"

    # Generic /videos/ filter in paper-feeds.py skips video pages and keeps prose articles.
    xml = tmp_path / "feed.xml"
    xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Mixed</title>
          <item><title>Video Item</title><link>https://aeon.co/videos/some-film</link>
                <pubDate>Fri, 27 Nov 2026 05:00:00 GMT</pubDate></item>
          <item><title>Essay Item</title><link>https://aeon.co/essays/real-prose</link>
                <pubDate>Fri, 27 Nov 2026 05:00:00 GMT</pubDate></item>
        </channel></rss>""",
        encoding="utf-8",
    )
    cands, _errs = feeds_mod.collect_feed_entries([str(xml)], max_age_days=7, today_date=date(2026, 11, 27))
    assert [c["url"] for c in cands] == ["https://aeon.co/essays/real-prose"]


def test_curator_order_pillar_badges_and_caps(tmp_path):
    builder = _load_script("paper_build_order_test", "paper-build.py")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "data_dir": str(tmp_path),
                "calibre_enabled": False,
                "translate_articles": False,
                "max_age_days": 7,
                "min_article_words": 20,
                "max_edition_articles": 2,
            }
        ),
        encoding="utf-8",
    )
    long_body = "<p>" + ("Texto editorial consistente com várias frases úteis para leitura. " * 6) + "</p>"
    arts = tmp_path / "articles"
    _write_article(arts, builder.slugify, url="https://ex.test/lead", title="Manchete Curada", published="2026-11-25", html=long_body)
    _write_article(arts, builder.slugify, url="https://ex.test/second", title="Segunda Curada", published="2026-11-26", html=long_body)
    _write_article(arts, builder.slugify, url="https://ex.test/extra", title="Extra Não Curada", published="2026-11-27", html=long_body)
    _write_article(arts, builder.slugify, url="https://ex.test/short", title="Stub Curto", published="2026-11-27", html="<p>Curto demais.</p>")

    (tmp_path / "curation_report.json").write_text(
        json.dumps(
            {
                "selected": [
                    {"url": "https://ex.test/lead", "pillar": "Tech & AI", "reason": "Escolha principal do editor."},
                    {"url": "https://ex.test/second", "pillar": "Brasil & Mundo", "reason": "Contexto essencial."},
                ]
            }
        ),
        encoding="utf-8",
    )

    assert builder.main(["--config", str(cfg_path), "--date", "2026-11-27"]) == 0
    with zipfile.ZipFile(tmp_path / "editions" / "morning-paper-2026-11-27.epub") as zf:
        fp = zf.read("EPUB/frontpage.xhtml").decode("utf-8")
        art0 = zf.read("EPUB/art_0.xhtml").decode("utf-8")
        assert "EPUB/art_2.xhtml" not in zf.namelist()  # capped at max_edition_articles=2 & short stub dropped
    assert "TECH &amp; IA" in fp
    assert "BRASIL &amp; MUNDO" in fp
    assert "Escolha principal do editor." in fp
    assert "Manchete Curada" in art0  # #1 curated pick stayed art_0 even though older date!


def test_gtx_failover_on_429_and_batch_bisect():
    trans = _load_script("paper_translate_failover_test", "paper_translate.py")
    posted_urls: list[str] = []

    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            raise RuntimeError(f"HTTP {self.status_code}")

    class FakeSession:
        def post(self, url, params=None, data=None, timeout=15):
            posted_urls.append(url)
            if "translate.googleapis.com" in url:
                return FakeResp(429, None)
            return FakeResp(200, [[f"PT:{data['q']}", "en"]])

    fn = trans._make_gtx_translator("pt-BR", session=FakeSession(), min_interval=0.0, sleep_fn=lambda _: None)
    assert fn("Hello") == "PT:Hello"
    assert fn("World") == "PT:World"
    assert posted_urls == [
        "https://translate.googleapis.com/translate_a/single",
        "https://clients5.google.com/translate_a/t",
        "https://clients5.google.com/translate_a/t",
    ]

    batch_calls: list[int] = []

    def flaky_batch(text: str) -> str:
        parts = trans._BATCH_SEP_RE.split(text)
        batch_calls.append(len(parts))
        if len(parts) >= 4:
            return "mangled_without_separator"
        return trans._BATCH_SEP.join(f"T:{p}" for p in parts)

    out = trans._translate_segments(["a", "b", "c", "d"], flaky_batch)
    assert out == ["T:a", "T:b", "T:c", "T:d"]
    assert batch_calls == [4, 2, 2]



