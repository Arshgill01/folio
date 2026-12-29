"""Run with a folder containing the PDFs listed in public_pdfs.json."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from library import LibraryStore


async def evaluate(folder: Path, corpus: int):
    cases = json.loads(Path(__file__).with_name("public_pdfs.json" if corpus == 1 else "public_pdfs_2.json").read_text())
    docs = {d["id"]: d for d in cases["documents"]}
    with TemporaryDirectory() as tmp:
        pdfs = Path(tmp) / "corpus"
        pdfs.mkdir()
        by_name = {}
        for key, doc in docs.items():
            src = folder / doc["filename"]
            with src.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != doc["sha256"]:
                    raise ValueError(f"Different version of {src.name}. Check the source and digest.")
            shutil.copyfile(src, pdfs / src.name)
            by_name[src.name] = key
        for dup in cases["staged_duplicates"]:
            key = dup["source_doc_id"]
            dest = pdfs / dup["duplicate_filename"]
            shutil.copyfile(pdfs / docs[key]["filename"], dest)
            by_name[dest.name] = key

        store = LibraryStore(Path(tmp) / "index", Path(tmp) / "memory")
        await store.scan_folders([pdfs], min_pages=12, max_files=150, sarvam=None)
        lib = store.get_library_state()
        rows = {r["filename"]: r for group in ("books", "filtered", "duplicates") for r in lib[group]}
        by_id = {r["id"]: by_name[name] for name, r in rows.items()}
        books = shelves = 0
        for key, doc in docs.items():
            row = rows[doc["filename"]]
            books += bool(row["is_book"]) == doc["expected_is_book"]
            shelves += row["shelf"] == doc["expected_shelf"]
            if row["shelf"] != doc["expected_shelf"]:
                print(key, "expected", doc["expected_shelf"], "got", row["shelf"])
        print("Book decisions", books, "/", len(docs), "shelves", shelves, "/", len(docs))
        matched = {by_id[r["id"]] for r in lib["duplicates"]
                   if by_id[r["duplicate_of"]] == by_id[r["id"]]}
        print("Duplicate pairs", len(matched), "/", len(cases["staged_duplicates"]),
              "false flags", len(lib["duplicates"]) - len(matched))
        first = top_four = leaks = 0
        for q in cases["topic_queries"]:
            rec = await store.recommend_chapters(q["intent"], sarvam=None)
            picks = [by_id[p["book_id"]] for p in rec["picks"][:4]]
            hits = set(q["relevant_doc_ids"])
            first += bool(hits.intersection(picks[:1]))
            top_four += bool(hits.intersection(picks))
            leaks += sum(not docs[k]["expected_is_book"] for k in picks)
            print(q["id"], picks)
        print("Queries", len(cases["topic_queries"]), "hit at 1", first,
              "hit at 4", top_four, "non-book picks", leaks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--corpus", type=int, choices=[1, 2], default=1)
    args = parser.parse_args()
    asyncio.run(evaluate(args.folder, args.corpus))
