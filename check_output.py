#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Ship gate for the ykipedia ETL pipeline.

Run after every build; exits nonzero if any check fails, so it is safe to use
as the last step of a build script or in CI.

Usage:
  uv run check_output.py --out-dir ./out
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

# Below this, full_simplewiki.db is presumed to be a --limit smoke build.
FULL_DB_MIN_ARTICLES = 10_000


@dataclass(slots=True)
class Check:
    name: str
    ok: bool
    detail: str


def run_checks(db_path: Path, label: str, is_starter: bool) -> list[Check]:
    checks: list[Check] = []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)

    articles = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    edges = conn.execute("SELECT COUNT(*) FROM article_links").fetchone()[0]
    checks.append(
        Check(f"{label}: articles present", articles > 0, f"{articles:,} articles")
    )
    checks.append(
        Check(f"{label}: link edges present", edges > 0, f"{edges:,} edges")
    )

    # Leftover wikitext markup in card text.
    markup = conn.execute(
        """
        SELECT COUNT(*) FROM articles
        WHERE summary LIKE '%{{%' OR summary LIKE '%[[%' OR summary LIKE '%<ref%'
           OR body LIKE '%{{%' OR body LIKE '%[[%' OR body LIKE '%<ref%'
        """
    ).fetchone()[0]
    checks.append(
        Check(f"{label}: no wikitext markup", markup == 0, f"{markup:,} affected")
    )

    # Bold/italic style quotes ('''bold''') leaking through skip_style_tags.
    quotes = conn.execute(
        """
        SELECT COUNT(*) FROM articles
        WHERE instr(summary, char(39)||char(39)) > 0
           OR instr(body, char(39)||char(39)) > 0
        """
    ).fetchone()[0]
    checks.append(
        Check(f"{label}: no style quotes", quotes == 0, f"{quotes:,} affected")
    )
    bad_anchors = conn.execute(
        "SELECT COUNT(*) FROM article_links WHERE instr(anchor_text, char(39)||char(39)) > 0"
    ).fetchone()[0]
    checks.append(
        Check(f"{label}: clean anchors", bad_anchors == 0, f"{bad_anchors:,} affected")
    )

    # Every link edge resolves inside the same database (starter.db has zero
    # dead chips offline; full_simplewiki.db has zero dangling edges).
    dangling = conn.execute(
        """
        SELECT COUNT(*) FROM article_links l
        LEFT JOIN articles src ON src.id = l.source_id
        LEFT JOIN articles dst ON dst.id = l.target_id
        WHERE src.id IS NULL OR dst.id IS NULL
        """
    ).fetchone()[0]
    checks.append(
        Check(f"{label}: no dangling edges", dangling == 0, f"{dangling:,} dangling")
    )

    # FTS5 index covers every article.
    fts = conn.execute("SELECT COUNT(*) FROM articles_fts").fetchone()[0]
    checks.append(
        Check(f"{label}: FTS5 coverage", fts == articles, f"{fts:,}/{articles:,} rows")
    )

    # Image URLs: nullable, but when present must be a well-formed https URL.
    bad_images = conn.execute(
        "SELECT COUNT(*) FROM articles "
        "WHERE image_url IS NOT NULL AND image_url NOT LIKE 'https://%'"
    ).fetchone()[0]
    with_image = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE image_url IS NOT NULL"
    ).fetchone()[0]
    checks.append(
        Check(
            f"{label}: image URLs well-formed",
            bad_images == 0,
            f"{bad_images:,} malformed, {with_image:,}/{articles:,} have a lead image",
        )
    )

    # Room 3 readiness: Room adds room_master_table itself on first open.
    room_table = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 'room_master_table'"
    ).fetchone()[0]
    checks.append(
        Check(
            f"{label}: no room_master_table",
            room_table == 0,
            "Room validates the schema itself",
        )
    )

    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    checks.append(
        Check(
            f"{label}: DELETE journal mode",
            str(journal).lower() == "delete",
            f"journal_mode={journal} (no -wal/-shm leftovers wanted)",
        )
    )

    if is_starter:
        lists = conn.execute(
            "SELECT COUNT(*) FROM articles WHERE title LIKE 'List of%'"
        ).fetchone()[0]
        checks.append(
            Check(f"{label}: no 'List of' cards", lists == 0, f"{lists:,} found")
        )
    else:
        checks.append(
            Check(
                f"{label}: full corpus scale",
                articles >= FULL_DB_MIN_ARTICLES,
                f"{articles:,} articles (min {FULL_DB_MIN_ARTICLES:,}; "
                "a smaller count looks like a --limit smoke build)",
            )
        )

    conn.close()
    return checks


def main() -> None:
    parser = argparse.ArgumentParser(description="ykipedia ship gate")
    parser.add_argument("--out-dir", type=Path, default=Path("./out"))
    args = parser.parse_args()

    starter_db = args.out_dir / "starter.db"
    full_db = args.out_dir / "full_simplewiki.db"

    checks: list[Check] = []
    for db_path, is_starter in ((starter_db, True), (full_db, False)):
        if not db_path.exists():
            checks.append(Check(f"{db_path.name}: exists", False, "missing"))
            continue
        checks.append(Check(f"{db_path.name}: exists", True, str(db_path)))
        checks.extend(run_checks(db_path, db_path.name, is_starter))

    # No leftover SQLite sidecar files (compact_for_android should leave none).
    sidecars = [
        p.name for p in args.out_dir.glob("*") if p.suffix in {".db-wal", ".db-shm", "-wal", "-shm"}
    ]
    checks.append(
        Check("out dir: no -wal/-shm files", not sidecars, ", ".join(sidecars) or "clean")
    )

    failed = [c for c in checks if not c.ok]
    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        print(f"  [{mark}] {c.name} — {c.detail}")

    if failed:
        print(f"\nSHIP GATE: FAILED ({len(checks) - len(failed)}/{len(checks)} passed)")
        sys.exit(1)
    print(f"\nSHIP GATE: PASSED ({len(checks)}/{len(checks)} passed)")


if __name__ == "__main__":
    main()
