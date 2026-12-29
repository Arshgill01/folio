"""Local phrase evidence for topics beyond chapter headings and opening lines."""
import json
import re
import sqlite3

import pymupdf as fitz


def initialize(con):
    con.execute("CREATE TABLE IF NOT EXISTS page_counts(book TEXT PRIMARY KEY, counts TEXT)")
    # Python distributions without FTS5 still support the ordinary chapter ranker.
    if not con.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
        return False
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(book UNINDEXED, page UNINDEXED, body)")
    return True


def index_book(con: sqlite3.Connection, book_id: str, path: str, search: bool):
    counts = []
    with fitz.open(path) as doc:
        for page in doc:
            text = page.get_text("text")
            counts.append(len(text.split()))
            if search:
                con.execute("INSERT INTO passages(book, page, body) VALUES(?, ?, ?)",
                            (book_id, page.number + 1, re.sub(r"(?<=\w)-\n(?=\w)", "", text)))
    con.execute("INSERT OR REPLACE INTO page_counts VALUES(?, ?)", (book_id, json.dumps(counts)))


def word_counts(con, book_id):
    row = con.execute("SELECT counts FROM page_counts WHERE book = ?", (book_id,)).fetchone()
    return json.loads(row[0]) if row else []


def find_matches(con, rows, tokens):
    """Match contiguous phrases. A match never moves a bookmark or overrides exclusions."""
    terms = [t for t in tokens[:12] if t not in {"learn", "learning", "about"}]
    if len(terms) < 2:
        return
    # Tokens come from the intent parser. Quote each phrase as a literal FTS expression.
    phrases = [" ".join(terms[i:i+n]) for n in (4, 3, 2) for i in range(len(terms)-n+1)]
    phrases = [p for p in phrases if len(p) >= 9 and re.fullmatch(r"[\w ]+", p)]
    if not phrases:
        return
    expr = " OR ".join(f'"{p}"' for p in phrases)
    by_book = {}
    for ch in rows:
        if ch["shelf"] != "fiction_narrative":
            by_book.setdefault(ch["book_id"], []).append(ch)
    for hit in con.execute("""SELECT book, page, snippet(passages, 2, '[', ']', '…', 20) AS line
                              FROM passages WHERE passages MATCH ? ORDER BY rank LIMIT 120""", (expr,)):
        for ch in by_book.get(hit["book"], []):
            start = ch["start_page"] if ch["completed_at"] else ch["last_read_page"] or ch["start_page"]
            if not start <= hit["page"] <= ch["end_page"]:
                continue
            line = " ".join(hit["line"].split())
            phrase = next((p for p in phrases if f"[{p}]" in line.casefold()), None)
            if phrase and len(phrase) > len(ch.get("matched_phrase", "")):
                ch.update(matched_phrase=phrase, matched_page=hit["page"])
            break
