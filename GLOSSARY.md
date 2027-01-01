# Glossary

Domain terms for ykipedia-server. Challenge any term here that feels fuzzy —
this file is the single source of truth for the repo's language.

- **ykipedia** — the offline-first Android app this pipeline feeds: a calm,
  reel-style Simple Wikipedia card feed paired with app limits and an AI
  Gatekeeper. The app lives elsewhere; this repo only builds its data packs.
- **dump** — `simplewiki-latest-pages-articles-multistream.xml.bz2`, the
  compressed MediaWiki XML snapshot from Wikimedia. ~360 MB compressed; never
  parsed on a phone.
- **starter.db** — the ~500-article curated database bundled in the APK
  `assets/` for instant first launch. Category-diverse, high-centrality,
  containing only internal link edges (no dead chips offline).
- **full_simplewiki.db** — the whole cleaned corpus with the resolved link
  graph and FTS5 index, offered as an optional on-device download.
- **card** — one article rendered as a swipeable vertical-pager item in the
  app: display title, reading-time pill, category tint, 2–3 sentence summary,
  and rabbit-hole chips.
- **summary** — the first 2–3 clean sentences of an article's lead, capped
  at ~380 characters, extracted for the card face.
- **rabbit-hole chips** — the 2–3 tappable outbound links at the bottom of a
  card, letting the user hop to a linked article offline.
- **link edge** — a row in `article_links`: source article → target article,
  with anchor text and rank. Redirects are resolved (up to 2 hops) before
  edges are written.
- **title_norm** — MediaWiki-canonical title form (underscores → spaces,
  HTML-unescaped, first letter capitalized, section anchor stripped) used to
  match links and redirects across articles.
- **in_degree** — how many kept articles link *to* a given article. The
  feed's ranking signal and the starter curation's main sort key.
- **image_url** — nullable 320px thumbnail URL for an article's lead image
  (`Special:FilePath` on simple.wikipedia.org). The app caches thumbnails
  lazily over Wi-Fi; the pack stores URLs only, never image bytes, which keeps
  downloads lean and leaves Wikimedia's attribution on their file pages.
- **Room 3** — the Android ORM (androidx.room3) the app uses; the schema here
  intentionally matches its expected table shapes, minus `room_master_table`.
- **FTS5** — SQLite's full-text search module. `articles_fts` is an
  external-content index over title, summary, and categories, kept in sync by
  triggers for later on-device writes.
- **ship gate** — the automated check (`uv run check_output.py`) run after
  every build: zero leftover wikitext markup, no dangling edges, full FTS5
  coverage, Room-readiness, and a full pack that is not a `--limit` smoke
  build. Exits nonzero on failure.
