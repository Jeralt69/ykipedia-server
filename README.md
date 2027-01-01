# ykipedia-server

Desktop ETL pipeline for **ykipedia**, an offline-first Android app that turns the
Simple English Wikipedia into a calm, reel-style card feed. This repo never runs
on a phone: it streams the Wikimedia dump on your machine and produces the two
SQLite databases the Android app ships with.

This is the repo's **only** job. If a hosted service is ever needed (e.g. a
fallback Gatekeeper gateway), that gets its own repo.

## What it produces

| File | Purpose |
| --- | --- |
| `out/starter.db` | ~500 curated, category-diverse, high-centrality articles bundled into the APK's `assets/` so the app works instantly on first launch. Only link edges *between* starter articles are included — zero dead chips offline. |
| `out/full_simplewiki.db` | The full cleaned corpus with outbound link edges, `in_degree` centrality, and an FTS5 index. Compressed and offered as an optional later download (WorkManager + CDN/GitHub Releases). |

## Usage

Requires [uv](https://docs.astral.sh/uv/) (or Python 3.11+ with
`mwparserfromhell>=0.7.3`). No project install needed — the script is
self-contained via PEP 723.

```bash
# Fast smoke test (first 2,000 pages)
uv run build_simplewiki_db.py simplewiki-latest-pages-articles-multistream.xml.bz2 \
    --out-dir ./out --limit 2000

# Full build — auto-downloads the latest dump if it is not on disk
uv run build_simplewiki_db.py --out-dir ./out
```

Tuning knobs (see `--help`): `--min-words`, `--stub-min-words`, `--drop-all-stubs`,
`--include-lists`, `--max-links`, `--max-body-chars`, `--starter-count`.

## Schema (Room 3-ready)

Both databases share one schema, ready for the Android app's Room 3 entities
(no `room_master_table` — Room validates it itself):

- `articles` — `id` (wiki page id), `title`, `title_norm`, `summary`
  (2–3 clean lead sentences for the card), `body`, `categories` (top 5,
  pipe-joined), `primary_category`, `word_count`, `read_seconds`,
  `in_degree` (how many kept articles link here — feed ranking signal),
  `image_url` (nullable 320px thumbnail URL; the app caches images lazily
  over Wi-Fi — image bytes are never bundled in the pack).
- `article_links` — resolved, redirect-followed edges
  (`source_id`, `target_id`, `anchor_text`, `rank`) powering the
  rabbit-hole chips at the bottom of each card.
- `articles_fts` — external-content FTS5 index over
  `title`, `summary`, `categories`, with sync triggers for later on-device
  writes.

## Pipeline stages

1. **Stream & clean** — `bz2` + `iterparse` in constant memory; strips redirects,
   stubs, disambiguation pages, `List of …`, tables, refs, galleries, `<nowiki>`
   wrappers, and non-article wikilink prefixes via `mwparserfromhell` + regex
   pre-stripping. Pages whose cleaned text still carries residual markup
   (vandalized or tokenizer-breaking edge cases, ~0.06% of the corpus) are
   dropped rather than chased.
2. **Resolve graph** — up to 2 redirect hops resolved in SQL; computes `in_degree`.
3. **Index** — FTS5 rebuild + optimize, Room-compatible indexes, `VACUUM`
   (DELETE journal mode, no leftover `-wal`/`-shm` files).
4. **Curate starter** — top well-connected candidates, capped per primary
   category to avoid drowning in countries/years; bad card titles
   (bare dates, `List of`, `Deaths in …`) filtered out.

## Ship gate

Run after every build (exits nonzero on failure, so it can close out any build
script or CI job):

```bash
uv run check_output.py --out-dir ./out
```

It verifies zero leftover wikitext markup (templates, links, refs, bold/italic
quotes) in summaries, bodies, and anchors; no dangling link edges; full FTS5
coverage; Room-readiness (no `room_master_table`, DELETE journal mode, no
`-wal`/`-shm` sidecar files); and that `full_simplewiki.db` is a real full
build, not a `--limit` smoke test. Then skim `starter.db` in a desktop SQLite
viewer to eyeball card quality — but close it before the next rebuild.
