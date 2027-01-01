#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mwparserfromhell>=0.7.3",
# ]
# ///
"""
Stream simplewiki-latest-pages-articles-multistream.xml.bz2 into Room 3-ready
SQLite databases (full_simplewiki.db + 500-article starter.db) with FTS5 and
resolved outbound link edges.

Usage:
  # Fast smoke test (first 2,000 pages)
  uv run build_simplewiki_db.py simplewiki-latest-pages-articles-multistream.xml.bz2 \
      --out-dir ./out --limit 2000

  # Full build (auto-downloads the latest dump if it is not already on disk)
  uv run build_simplewiki_db.py --out-dir ./out
"""

from __future__ import annotations

import argparse
import bz2
import html
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import mwparserfromhell

# Non-article wikilink prefixes to exclude from outbound link edges and prose.
NON_ARTICLE_PREFIXES = frozenset({
    "file", "image", "media", "category", "cat", "template", "wikipedia",
    "wp", "help", "portal", "special", "module", "draft", "talk", "user",
    "user talk", "wikipedia talk", "file talk", "template talk", "category talk",
    "mediawiki", "timedtext", "wikt", "wiktionary", "commons", "wikidata",
    "wikiquote", "wikisource", "wikibooks", "wikinews", "wikivoyage",
    "wikispecies", "meta", "en", "de", "fr", "es", "it", "pt", "ru", "ja", "zh",
})

# Regexes compiled once for hot-loop performance.
RE_REDIRECT = re.compile(r"^\s*#redirect\s*:?\s*\[\[([^\]|#]+)", re.IGNORECASE)
RE_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# <nowiki> suppresses wikitext interpretation; for text extraction we WANT the
# content interpreted (and thereby stripped), so unwrap instead of keeping it
# literal. mwparserfromhell otherwise passes the wrapped markup through.
RE_NOWIKI = re.compile(r"<nowiki>(.*?)</nowiki\s*>", re.IGNORECASE | re.DOTALL)
# Vandalized/typo'd wikilinks like [[Sicily] (one closing bracket) cannot be
# parsed, so they survive strip_code as literal text. Repair to plain text.
# The (?!\]) lookahead keeps balanced [[Foo]] links untouched.
RE_UNBALANCED_LINK = re.compile(r"\[\{2}([^\[\]]+)\](?!\])")
RE_SELF_CLOSING_REF = re.compile(r"<ref\b[^>]*/\s*>", re.IGNORECASE)
RE_REF_BLOCK = re.compile(r"<ref\b[^>]*>.*?</ref\s*>", re.IGNORECASE | re.DOTALL)
RE_DROP_TAG_BLOCKS = re.compile(
    r"<(gallery|math|chem|score|timeline|syntaxhighlight|source|code|pre|mapframe|graph)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
RE_MAGIC_WORDS = re.compile(r"__[A-Z0-9_]+__")
RE_HTML_TAGS = re.compile(r"</?[a-zA-Z][^>]*>")
RE_CATEGORY = re.compile(
    r"\[\[\s*(?:Category|Cat)\s*:\s*([^\]|#]+)(?:[^\]]*)\]\]",
    re.IGNORECASE,
)
RE_NOISY_CATEGORY = re.compile(
    r"\b(?:stub|stubs|articles |pages |wikipedia|cs1|short description|"
    r"commons category|wikidata|redirect|disambig|all |use .* dates|"
    r"use .* english|cleanup|orphaned|citation|unreferenced|dead link|"
    r"webarchive|hidden|maintenance|living people|births|deaths|people from)\b",
    re.IGNORECASE,
)
RE_DISAMBIG_TEMPLATE = re.compile(
    r"\{\{\s*(?:disambig|disambiguation|dab|hndis|geodis|letter-number|"
    r"numberdis|schooldis|given name|surname|set index|airport disambig|"
    r"call sign disambig|road disambig|ship index|species latin name disambiguation)"
    r"\s*(?:\||\}\})",
    re.IGNORECASE,
)
RE_DISAMBIG_TITLE = re.compile(r"\(disambiguation\)\s*$", re.IGNORECASE)
RE_DISAMBIG_LEAD = re.compile(r"\b(?:may|can) refer to\s*:|\bis the name of several\b", re.IGNORECASE)
RE_STUB_TEMPLATE = re.compile(r"\{\{\s*(?:[a-z0-9-]+-)?stub\s*(?:\||\}\})", re.IGNORECASE)
RE_TRAILING_SECTION = re.compile(
    r"^={2,}\s*(?:references|related pages|see also|other websites|external links|"
    r"notes|further reading|sources|bibliography|gallery|footnotes|works cited)\s*={2,}\s*$",
    re.IGNORECASE | re.MULTILINE,
)
RE_HEADING = re.compile(r"^={2,}\s*(.*?)\s*={2,}\s*$", re.MULTILINE)
RE_LIST_LINE = re.compile(r"^[*#:;]+\s*")
RE_EMPTY_PARENS = re.compile(r"\([^A-Za-z0-9]*\)")
RE_EMPTY_TEMPLATE = re.compile(r"\{\{\s*\}\}")
RE_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:!?])")
RE_MULTI_SPACE = re.compile(r"[ \t]{2,}")
RE_MULTI_NL = re.compile(r"\n{3,}")
RE_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
# Wikitext bold/italic markers ('''bold''', ''italic'') leak as literal text
# because we parse with skip_style_tags=True for speed; runs of 2+ apostrophes
# never occur in clean prose, so strip them all.
RE_STYLE_QUOTES = re.compile(r"'{2,}")
RE_BAD_STARTER_TITLE = re.compile(
    r"^(?:\d{1,4}(?:\s?(?:BC|AD|BCE|CE))?|"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}|"
    r"List of |Lists of |Deaths in |Index of )",
    re.IGNORECASE,
)
# Content image extraction (lead image only; URLs cached lazily by the app over
# Wi-Fi — the DB stores a URL, never image bytes). Matches [[File:x.jpg|...]]
# and infobox `| image = x.jpg` params. SVG icons/flags are skipped.
RE_FILE_LINK = re.compile(
    r"\[\[\s*(?:File|Image)\s*:\s*([^|\]\n#]+?\.(?:jpe?g|png|gif|webp))",
    re.IGNORECASE,
)
RE_INFOBOX_IMAGE = re.compile(
    r"\|\s*image\s*=\s*([^|\n}]+?\.(?:jpe?g|png|gif|webp))",
    re.IGNORECASE,
)
RE_ICON_IMAGE = re.compile(
    r"(?:icon|logo|flag|symbol|emblem|seal|barnstar|question book|ambox|"
    r"commons|wiki|edit|padlock|arrow|stub)",
    re.IGNORECASE,
)


# Wikimedia dump source (respect the user-agent policy: identify yourself).
WIKI_DUMP_URL = "https://dumps.wikimedia.org/simplewiki/latest/simplewiki-latest-pages-articles-multistream.xml.bz2"
DEFAULT_DUMP_NAME = "simplewiki-latest-pages-articles-multistream.xml.bz2"
USER_AGENT = "ykipedia-etl/0.1 (personal offline Wikipedia reader; contact via GitHub)"


def download_dump(dest: Path) -> None:
    """Fetch the latest simplewiki dump with a progress bar (salvaged from main.py)."""
    req = urllib.request.Request(WIKI_DUMP_URL, headers={"User-Agent": USER_AGENT})
    print(f"  Dump not found locally. Downloading {WIKI_DUMP_URL} ...")
    with urllib.request.urlopen(req) as response, open(dest, "wb") as fh:
        total = int(response.headers.get("Content-Length", -1))
        done = 0
        while True:
            chunk = response.read(512 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            done += len(chunk)
            if total > 0:
                sys.stdout.write(
                    f"\r  {done * 100 / total:5.1f}% "
                    f"({done / (1024 * 1024):,.0f} / {total / (1024 * 1024):,.0f} MB)"
                )
                sys.stdout.flush()
    print("\n  Download complete.")


@dataclass(slots=True)
class BuildStats:
    pages_seen: int = 0
    non_main_ns: int = 0
    redirects: int = 0
    disambig: int = 0
    lists_skipped: int = 0
    stubs_skipped: int = 0
    parse_errors: int = 0
    markup_failed: int = 0
    kept: int = 0
    links_raw: int = 0


def normalize_title(raw: str) -> str:
    """Apply MediaWiki canonical title normalization for link/redirect matching."""
    t = html.unescape(raw).split("#", 1)[0].replace("_", " ").strip()
    if t.startswith(":"):
        t = t[1:].strip()
    t = RE_MULTI_SPACE.sub(" ", t)
    if not t:
        return ""
    return t[0].upper() + t[1:]


def clean_display_title(raw: str) -> str:
    return RE_MULTI_SPACE.sub(
        " ", RE_STYLE_QUOTES.sub("", html.unescape(raw).replace("_", " ").strip())
    )


def strip_wiki_tables(text: str) -> str:
    """O(n) stack-free removal of nested MediaWiki {| ... |} tables."""
    if "{|" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    depth = 0
    while i < n:
        ch = text[i]
        if ch == "{" and i + 1 < n and text[i + 1] == "|":
            depth += 1
            i += 2
            continue
        if depth > 0 and ch == "|" and i + 1 < n and text[i + 1] == "}":
            depth -= 1
            i += 2
            continue
        if depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


def extract_categories(wikitext: str) -> tuple[str, str]:
    """Return (pipe-joined categories, primary_category) from raw wikitext."""
    cats: list[str] = []
    seen: set[str] = set()
    for m in RE_CATEGORY.finditer(wikitext):
        cat = clean_display_title(m.group(1))
        if not cat or RE_NOISY_CATEGORY.search(cat):
            continue
        key = cat.lower()
        if key not in seen:
            seen.add(key)
            cats.append(cat)
    primary = cats[0] if cats else "General"
    # Keep top 5 clean categories for display and FTS5 indexing.
    return " | ".join(cats[:5]), primary


def clean_plain_text(text: str) -> str:
    """Normalize plain text left behind after wikitext stripping."""
    text = RE_STYLE_QUOTES.sub("", text)
    text = RE_EMPTY_TEMPLATE.sub("", text)
    text = html.unescape(text).replace("\u00a0", " ")
    text = RE_HTML_TAGS.sub(" ", text)
    text = RE_MAGIC_WORDS.sub("", text)
    # Remove leftover empty parentheses iteratively (e.g. from stripped IPA templates).
    prev = None
    while prev != text:
        prev = text
        text = RE_EMPTY_PARENS.sub("", text)
    text = RE_SPACE_BEFORE_PUNCT.sub(r"\1", text)
    # Clean stray leading punctuation inside parens like "( ; born 1900)" -> "(born 1900)".
    text = re.sub(r"\(\s*[;,:]+\s*", "(", text)
    text = re.sub(r"\s*[;,:]+\s*\)", ")", text)
    # Clean line-by-line while preserving paragraph breaks.
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = RE_LIST_LINE.sub("", raw_line).strip()
        line = RE_MULTI_SPACE.sub(" ", line)
        lines.append(line)
    text = "\n".join(lines)
    text = RE_MULTI_NL.sub("\n\n", text).strip()
    return text


def extract_summary(lead_text: str, max_chars: int = 380, max_sentences: int = 3) -> str:
    """Grab 2-3 clean sentences from the lead paragraph for reel cards."""
    first_para = ""
    for block in lead_text.split("\n\n"):
        b = block.strip()
        if len(b) >= 40:
            first_para = b.replace("\n", " ")
            break
    if not first_para:
        first_para = lead_text.replace("\n", " ").strip()
    first_para = RE_MULTI_SPACE.sub(" ", first_para)

    sentences = RE_SENTENCE_SPLIT.split(first_para)
    chosen: list[str] = []
    total = 0
    for s in sentences[:max_sentences]:
        s = s.strip()
        if not s:
            continue
        if chosen and total + len(s) + 1 > max_chars:
            break
        chosen.append(s)
        total += len(s) + 1
        if total >= 160 and len(chosen) >= 2:
            break

    summary = " ".join(chosen) if chosen else first_para
    if len(summary) > max_chars + 40:
        cut = summary[:max_chars].rsplit(" ", 1)[0].rstrip(",;:")
        summary = f"{cut}..."
    return summary


def is_non_article_link(target_raw: str) -> bool:
    if ":" not in target_raw:
        return False
    prefix = target_raw.split(":", 1)[0].strip().lower()
    return prefix in NON_ARTICLE_PREFIXES


def has_residual_markup(summary: str, body: str) -> bool:
    """
    Final quality filter: a few dozen vandalized or tokenizer-breaking pages
    (stray '{{' documentation fragments, links with braces inside, malformed
    templates) still carry wikitext after cleaning. Skipping the ugliest
    fraction of the corpus is cheaper than chasing every edge case — and the
    ship gate (check_output.py) asserts the result is zero.
    """
    return any(tok in text for tok in ("{{", "[[", "<ref") for text in (summary, body))


def extract_image_url(raw_text: str) -> str | None:
    """
    Return a 320px thumbnail URL for the article's lead image, or None.

    Stored as a URL only — the Android app caches thumbnails opportunistically
    over Wi-Fi. Fetching at view-time also keeps Wikimedia's attribution on
    their file pages instead of redistributing images in the pack.
    """
    for pattern in (RE_FILE_LINK, RE_INFOBOX_IMAGE):
        for match in pattern.finditer(raw_text):
            filename = clean_display_title(match.group(1)).strip()
            if not filename or RE_ICON_IMAGE.search(filename):
                continue
            # Special:FilePath resolves both local and Commons files and
            # redirects to upload.wikimedia.org; width=320 is card-sized.
            encoded = urllib.parse.quote(filename.replace(" ", "_"))
            return (
                f"https://simple.wikipedia.org/wiki/Special:FilePath/{encoded}?width=320"
            )
    return None


def parse_article_wikitext(
    raw_text: str,
    title: str,
    max_links: int,
    max_body_chars: int,
) -> tuple[str, str, str, str, int, list[tuple[str, str, int]], str | None, bool, bool]:
    """
    Returns:
      (summary, body, categories, primary_category, word_count,
       outbound_links[(target_norm, anchor_text, rank)], image_url,
       is_disambig, is_stub)
    """
    is_stub = bool(RE_STUB_TEMPLATE.search(raw_text))
    is_disambig = bool(RE_DISAMBIG_TITLE.search(title) or RE_DISAMBIG_TEMPLATE.search(raw_text))
    if is_disambig:
        return "", "", "", "General", 0, [], None, True, is_stub

    categories, primary_category = extract_categories(raw_text)
    image_url = extract_image_url(raw_text)

    # Pre-strip noisy blocks before handing to mwparserfromhell for speed and accuracy.
    text = RE_COMMENT.sub("", raw_text)
    text = RE_NOWIKI.sub(r"\1", text)
    text = RE_SELF_CLOSING_REF.sub("", text)
    text = RE_REF_BLOCK.sub("", text)
    text = RE_DROP_TAG_BLOCKS.sub("", text)
    text = RE_TRAILING_SECTION.split(text, maxsplit=1)[0]
    text = strip_wiki_tables(text)
    text = RE_UNBALANCED_LINK.sub(r"\1", text)

    wikicode = mwparserfromhell.parse(text, skip_style_tags=True)

    # Extract top-level prose wikilinks (skips links inside infobox/navbox/cite templates)
    # and strip non-article wikilinks (File:, Image:, Category:) so captions never leak.
    outbound: list[tuple[str, str, int]] = []
    seen_targets: set[str] = set()
    to_remove = []
    for wl in wikicode.ifilter_wikilinks(recursive=False):
        target_raw = str(wl.title).strip()
        if is_non_article_link(target_raw):
            to_remove.append(wl)
            continue
        target_norm = normalize_title(target_raw)
        if not target_norm or target_norm in seen_targets:
            continue
        if len(outbound) < max_links:
            anchor = str(wl.text).strip() if wl.text else target_raw.split("#", 1)[0]
            anchor = re.sub(r"\s*\([^)]*\)\s*$", "", clean_display_title(anchor)) or target_norm
            outbound.append((target_norm, anchor[:80], len(outbound)))
            seen_targets.add(target_norm)

    for node in to_remove:
        try:
            wikicode.remove(node)
        except ValueError:
            pass

    # Strip templates/markup cleanly.
    plain_raw = wikicode.strip_code(normalize=True, collapse=True, keep_template_params=False)

    # Split lead vs body using first heading if present.
    heading_match = RE_HEADING.search(text)
    if heading_match:
        lead_code = mwparserfromhell.parse(text[: heading_match.start()], skip_style_tags=True)
        for wl in list(lead_code.ifilter_wikilinks(recursive=False)):
            if is_non_article_link(str(wl.title)):
                try:
                    lead_code.remove(wl)
                except ValueError:
                    pass
        lead_plain = clean_plain_text(
            lead_code.strip_code(normalize=True, collapse=True, keep_template_params=False)
        )
    else:
        lead_plain = clean_plain_text(plain_raw)

    if RE_DISAMBIG_LEAD.search(lead_plain[:300]):
        return "", "", "", "General", 0, [], None, True, is_stub

    body = clean_plain_text(plain_raw)
    if len(body) > max_body_chars:
        body = body[:max_body_chars].rsplit("\n", 1)[0].strip()

    summary = extract_summary(lead_plain)
    word_count = len(body.split())
    return (
        summary,
        body,
        categories,
        primary_category,
        word_count,
        outbound,
        image_url,
        False,
        is_stub,
    )


def init_schema(conn: sqlite3.Connection, include_staging: bool) -> None:
    """Create Room 3-compatible tables (without room_master_table)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER NOT NULL PRIMARY KEY,
            title TEXT NOT NULL,
            title_norm TEXT NOT NULL,
            summary TEXT NOT NULL,
            body TEXT NOT NULL,
            categories TEXT NOT NULL,
            primary_category TEXT NOT NULL,
            word_count INTEGER NOT NULL,
            read_seconds INTEGER NOT NULL,
            in_degree INTEGER NOT NULL,
            image_url TEXT
        );

        CREATE TABLE IF NOT EXISTS article_links (
            source_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            anchor_text TEXT NOT NULL,
            rank INTEGER NOT NULL,
            PRIMARY KEY (source_id, target_id),
            FOREIGN KEY (source_id) REFERENCES articles(id) ON DELETE CASCADE,
            FOREIGN KEY (target_id) REFERENCES articles(id) ON DELETE CASCADE
        );
        """
    )
    if include_staging:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS raw_redirects (
                src_norm TEXT NOT NULL PRIMARY KEY,
                target_norm TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS raw_links (
                source_id INTEGER NOT NULL,
                target_norm TEXT NOT NULL,
                anchor_text TEXT NOT NULL,
                rank INTEGER NOT NULL
            );
            """
        )


def finalize_fts_and_indexes(conn: sqlite3.Connection) -> None:
    """Create Room 3-friendly indexes and external-content FTS5 table + triggers."""
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS index_articles_title_norm
            ON articles (title_norm);
        CREATE INDEX IF NOT EXISTS index_articles_primary_category
            ON articles (primary_category);
        CREATE INDEX IF NOT EXISTS index_articles_in_degree
            ON articles (in_degree);
        CREATE INDEX IF NOT EXISTS index_article_links_target_id
            ON article_links (target_id);

        CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
            title,
            summary,
            categories,
            content='articles',
            content_rowid='id',
            tokenize='unicode61'
        );

        -- Populate FTS5 index in one pass (far faster than firing triggers during bulk load).
        INSERT INTO articles_fts(articles_fts) VALUES('rebuild');
        INSERT INTO articles_fts(articles_fts) VALUES('optimize');

        -- Keep FTS5 synchronized if rows are mutated on-device later.
        CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
            INSERT INTO articles_fts(rowid, title, summary, categories)
            VALUES (new.id, new.title, new.summary, new.categories);
        END;

        CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
            INSERT INTO articles_fts(articles_fts, rowid, title, summary, categories)
            VALUES('delete', old.id, old.title, old.summary, old.categories);
        END;

        CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE ON articles BEGIN
            INSERT INTO articles_fts(articles_fts, rowid, title, summary, categories)
            VALUES('delete', old.id, old.title, old.summary, old.categories);
            INSERT INTO articles_fts(rowid, title, summary, categories)
            VALUES (new.id, new.title, new.summary, new.categories);
        END;

        ANALYZE;
        """
    )


def compact_for_android(db_path: Path) -> None:
    """Ensure DELETE journal mode (no leftover -wal/-shm files) and compact via VACUUM."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("VACUUM;")
    finally:
        conn.close()


def resolve_links_and_centrality(conn: sqlite3.Connection) -> tuple[int, int]:
    """Resolve up to 2 redirect hops purely in SQL and compute article in_degree."""
    print("[2/4] Resolving redirects and building article_links graph...")
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_tmp_articles_title_norm ON articles(title_norm);
        CREATE INDEX IF NOT EXISTS idx_tmp_raw_links_target ON raw_links(target_norm);

        CREATE TEMP TABLE resolved_links AS
        SELECT rl.source_id,
               COALESCE(r2.target_norm, r1.target_norm, rl.target_norm) AS target_norm,
               rl.anchor_text,
               rl.rank
        FROM raw_links rl
        LEFT JOIN raw_redirects r1 ON rl.target_norm = r1.src_norm
        LEFT JOIN raw_redirects r2 ON r1.target_norm = r2.src_norm;

        INSERT OR IGNORE INTO article_links(source_id, target_id, anchor_text, rank)
        SELECT rl.source_id, a.id, rl.anchor_text, rl.rank
        FROM resolved_links rl
        JOIN articles a ON a.title_norm = rl.target_norm
        WHERE rl.source_id != a.id
        ORDER BY rl.source_id, rl.rank;

        CREATE TEMP TABLE deg_counts (
            id INTEGER PRIMARY KEY,
            deg INTEGER NOT NULL
        );

        INSERT INTO deg_counts(id, deg)
        SELECT target_id, COUNT(*) FROM article_links GROUP BY target_id;

        UPDATE articles
        SET in_degree = deg_counts.deg
        FROM deg_counts
        WHERE articles.id = deg_counts.id;

        DROP TABLE IF EXISTS raw_links;
        DROP TABLE IF EXISTS raw_redirects;
        DROP INDEX IF EXISTS idx_tmp_articles_title_norm;
        """
    )
    conn.commit()
    article_count = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    edge_count = conn.execute("SELECT COUNT(*) FROM article_links").fetchone()[0]
    return article_count, edge_count


def build_full_db(
    dump_path: Path,
    full_db_path: Path,
    min_words: int,
    stub_min_words: int,
    drop_all_stubs: bool,
    include_lists: bool,
    max_links: int,
    max_body_chars: int,
    limit: int | None,
) -> None:
    full_db_path.unlink(missing_ok=True)
    conn = sqlite3.connect(full_db_path)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -64000;")  # 64 MB page cache
    init_schema(conn, include_staging=True)

    stats = BuildStats()
    article_batch: list[tuple] = []
    redirect_batch: list[tuple[str, str]] = []
    link_batch: list[tuple[int, str, str, int]] = []
    t0 = time.monotonic()

    def flush() -> None:
        if article_batch:
            conn.executemany(
                """
                INSERT OR REPLACE INTO articles
                    (id, title, title_norm, summary, body, categories,
                     primary_category, word_count, read_seconds, in_degree, image_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                article_batch,
            )
            article_batch.clear()
        if redirect_batch:
            conn.executemany(
                "INSERT OR IGNORE INTO raw_redirects (src_norm, target_norm) VALUES (?, ?)",
                redirect_batch,
            )
            redirect_batch.clear()
        if link_batch:
            conn.executemany(
                "INSERT INTO raw_links (source_id, target_norm, anchor_text, rank) VALUES (?, ?, ?, ?)",
                link_batch,
            )
            link_batch.clear()
        conn.commit()

    print(f"[1/4] Streaming {dump_path.name} ...")
    with bz2.open(dump_path, "rb") as fh:
        context = ET.iterparse(fh, events=("start", "end"))
        _, root = next(context)
        ns_match = re.match(r"\{([^}]+)\}", root.tag)
        ns = f"{{{ns_match.group(1)}}}" if ns_match else ""

        tag_page = f"{ns}page"
        tag_ns = f"{ns}ns"
        tag_id = f"{ns}id"
        tag_title = f"{ns}title"
        tag_redirect = f"{ns}redirect"
        tag_revision = f"{ns}revision"
        tag_text = f"{ns}text"

        for event, elem in context:
            if event != "end" or elem.tag != tag_page:
                continue

            stats.pages_seen += 1
            if stats.pages_seen % 10_000 == 0:
                elapsed = time.monotonic() - t0
                rate = stats.pages_seen / max(elapsed, 0.001)
                print(
                    f"  seen={stats.pages_seen:,} kept={stats.kept:,} "
                    f"redirects={stats.redirects:,} stubs={stats.stubs_skipped:,} "
                    f"disambig={stats.disambig:,} ({rate:,.0f} pages/s)"
                )

            ns_el = elem.find(tag_ns)
            if ns_el is None or ns_el.text != "0":
                stats.non_main_ns += 1
                elem.clear()
                root.clear()
                continue

            id_el = elem.find(tag_id)
            title_el = elem.find(tag_title)
            if id_el is None or not id_el.text or title_el is None or not title_el.text:
                elem.clear()
                root.clear()
                continue

            page_id = int(id_el.text)
            title = clean_display_title(title_el.text)
            title_norm = normalize_title(title)

            # Check XML <redirect title="..."/> element first.
            redirect_el = elem.find(tag_redirect)
            if redirect_el is not None:
                target = normalize_title(redirect_el.attrib.get("title", ""))
                if title_norm and target:
                    redirect_batch.append((title_norm, target))
                stats.redirects += 1
                elem.clear()
                root.clear()
                if limit and stats.pages_seen >= limit:
                    break
                continue

            if not include_lists and title.startswith("List of "):
                stats.lists_skipped += 1
                elem.clear()
                root.clear()
                continue

            rev_el = elem.find(tag_revision)
            text_el = rev_el.find(tag_text) if rev_el is not None else None
            raw_text = text_el.text or "" if text_el is not None else ""

            # Fallback regex redirect check inside wikitext.
            rm = RE_REDIRECT.match(raw_text)
            if rm:
                target = normalize_title(rm.group(1))
                if title_norm and target:
                    redirect_batch.append((title_norm, target))
                stats.redirects += 1
                elem.clear()
                root.clear()
                if limit and stats.pages_seen >= limit:
                    break
                continue

            try:
                (
                    summary,
                    body,
                    categories,
                    primary_category,
                    word_count,
                    outbound,
                    image_url,
                    is_disambig,
                    is_stub,
                ) = parse_article_wikitext(raw_text, title, max_links, max_body_chars)
            except Exception:
                stats.parse_errors += 1
                elem.clear()
                root.clear()
                continue

            if is_disambig:
                stats.disambig += 1
            elif has_residual_markup(summary, body):
                stats.markup_failed += 1
            elif (
                word_count < min_words
                or len(summary) < 40
                or (is_stub and (drop_all_stubs or word_count < stub_min_words))
            ):
                stats.stubs_skipped += 1
            else:
                # ~200 words/min simple-English reading speed, clamped >= 15s.
                read_seconds = max(15, round(word_count / 3.3))
                article_batch.append(
                    (
                        page_id,
                        title,
                        title_norm,
                        summary,
                        body,
                        categories,
                        primary_category,
                        word_count,
                        read_seconds,
                        image_url,
                    )
                )
                for target_norm, anchor, rank in outbound:
                    link_batch.append((page_id, target_norm, anchor, rank))
                    stats.links_raw += 1
                stats.kept += 1

            if len(article_batch) >= 1_000 or len(redirect_batch) >= 5_000:
                flush()

            elem.clear()
            root.clear()

            if limit and stats.pages_seen >= limit:
                break

    flush()
    elapsed_parse = time.monotonic() - t0
    print(
        f"  Parse done in {elapsed_parse:.1f}s | seen={stats.pages_seen:,} "
        f"kept={stats.kept:,} redirects={stats.redirects:,} disambig={stats.disambig:,} "
        f"stubs={stats.stubs_skipped:,} markup_failed={stats.markup_failed:,} "
        f"errors={stats.parse_errors:,}"
    )

    article_count, edge_count = resolve_links_and_centrality(conn)
    print(f"  Graph ready: {article_count:,} articles, {edge_count:,} resolved link edges")

    print("[3/4] Building FTS5 index, triggers, and Room indexes...")
    finalize_fts_and_indexes(conn)
    conn.commit()
    conn.close()

    compact_for_android(full_db_path)


def build_starter_db(
    full_db_path: Path,
    starter_db_path: Path,
    starter_count: int = 500,
    max_per_category: int = 8,
) -> None:
    """Curate a diverse, high-centrality 500-article starter.db with closed internal links."""
    print(f"[4/4] Building {starter_db_path.name} ({starter_count} curated articles)...")
    starter_db_path.unlink(missing_ok=True)

    src = sqlite3.connect(f"file:{full_db_path}?mode=ro", uri=True)
    dst = sqlite3.connect(starter_db_path)
    dst.execute("PRAGMA journal_mode = WAL;")
    dst.execute("PRAGMA synchronous = OFF;")
    init_schema(dst, include_staging=False)

    # Pull top well-connected candidate articles ideal for mobile swipe cards.
    pool_size = max(starter_count * 12, 6000)
    candidates = src.execute(
        """
        SELECT id, title, title_norm, summary, body, categories,
               primary_category, word_count, read_seconds, in_degree, image_url
        FROM articles
        WHERE word_count BETWEEN 120 AND 1200
          AND LENGTH(summary) >= 120
        ORDER BY in_degree DESC, word_count ASC
        LIMIT ?
        """,
        (pool_size,),
    ).fetchall()

    selected: list[tuple] = []
    selected_ids: set[int] = set()
    cat_counts: Counter[str] = Counter()

    # Pass 1: diversity across primary categories (avoid drowning in countries/years).
    for row in candidates:
        title, primary_cat = row[1], row[6]
        if RE_BAD_STARTER_TITLE.match(title):
            continue
        cap = 20 if primary_cat == "General" else max_per_category
        if cat_counts[primary_cat] >= cap:
            continue
        selected.append(row)
        selected_ids.add(row[0])
        cat_counts[primary_cat] += 1
        if len(selected) >= starter_count:
            break

    # Pass 2: backfill from remaining top candidates if a small --limit test was run.
    if len(selected) < starter_count:
        for row in candidates:
            if row[0] in selected_ids:
                continue
            selected.append(row)
            selected_ids.add(row[0])
            if len(selected) >= starter_count:
                break

    dst.executemany(
        """
        INSERT INTO articles
            (id, title, title_norm, summary, body, categories,
             primary_category, word_count, read_seconds, in_degree, image_url)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        selected,
    )

    # Copy ONLY edges whose source and target are both in starter.db (zero dead offline chips).
    id_placeholders = ",".join("?" for _ in selected_ids)
    id_list = list(selected_ids)
    edges = src.execute(
        f"""
        SELECT source_id, target_id, anchor_text, rank
        FROM article_links
        WHERE source_id IN ({id_placeholders})
          AND target_id IN ({id_placeholders})
        """,
        id_list + id_list,
    ).fetchall()

    dst.executemany(
        """
        INSERT INTO article_links (source_id, target_id, anchor_text, rank)
        VALUES (?, ?, ?, ?)
        """,
        edges,
    )
    dst.commit()

    finalize_fts_and_indexes(dst)
    dst.commit()
    src.close()
    dst.close()

    compact_for_android(starter_db_path)
    print(f"  Starter DB ready: {len(selected):,} articles, {len(edges):,} internal links")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build Room 3-ready SimpleWiki SQLite databases (full + starter)."
    )
    parser.add_argument(
        "dump",
        type=Path,
        nargs="?",
        default=Path(DEFAULT_DUMP_NAME),
        help="Path to simplewiki-latest-pages-articles-multistream.xml.bz2 "
        "(omit to use / auto-download the latest dump).",
    )
    parser.add_argument("--out-dir", type=Path, default=Path("./out"))
    parser.add_argument("--min-words", type=int, default=60)
    parser.add_argument(
        "--stub-min-words",
        type=int,
        default=150,
        help="Drop {{stub}}-tagged pages shorter than this word count.",
    )
    parser.add_argument(
        "--drop-all-stubs",
        action="store_true",
        help="Drop every page carrying a {{stub}} template regardless of length.",
    )
    parser.add_argument(
        "--include-lists",
        action="store_true",
        help="Keep 'List of ...' pages.",
    )
    parser.add_argument("--max-links", type=int, default=25)
    parser.add_argument("--max-body-chars", type=int, default=16_000)
    parser.add_argument("--starter-count", type=int, default=500)
    parser.add_argument("--limit", type=int, default=None, help="Stop after N XML <page> nodes.")
    args = parser.parse_args()

    if not args.dump.exists():
        if args.dump.name == DEFAULT_DUMP_NAME:
            download_dump(args.dump)
        else:
            sys.exit(
                f"Dump file not found: {args.dump} "
                "(omit the argument to auto-download the latest simplewiki dump)"
            )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    full_db = args.out_dir / "full_simplewiki.db"
    starter_db = args.out_dir / "starter.db"

    t_start = time.monotonic()
    build_full_db(
        dump_path=args.dump,
        full_db_path=full_db,
        min_words=args.min_words,
        stub_min_words=args.stub_min_words,
        drop_all_stubs=args.drop_all_stubs,
        include_lists=args.include_lists,
        max_links=args.max_links,
        max_body_chars=args.max_body_chars,
        limit=args.limit,
    )
    build_starter_db(full_db, starter_db, starter_count=args.starter_count)

    total_s = time.monotonic() - t_start
    print("\nDone:")
    print(f"  {starter_db} -> {starter_db.stat().st_size / (1024 * 1024):.2f} MB")
    print(f"  {full_db}    -> {full_db.stat().st_size / (1024 * 1024):.2f} MB")
    print(f"  Total elapsed: {total_s:.1f}s")


if __name__ == "__main__":
    main()