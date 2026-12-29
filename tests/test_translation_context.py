"""Translation that knows the scene: reviewed sample Hindi, one-to-one paragraphs, checks and fallback."""
import asyncio
import json
import re
from json import dumps, loads

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

import app as app_mod
import library as lib_mod
import make_demo_library as demo
import sarvam as sv

NAIL = "At seven she took the brass bell down from its nail and struck it twice."
NAIL_HI = "सात बजे उसने पीतल की घंटी कील से उतारी और उसे दो बार बजाया।"


@pytest.fixture(scope="module")
def ferry(tmp_path_factory):
    root = tmp_path_factory.mktemp("ferry")
    folder = demo.ensure_demo_library(root / "demo")
    only = root / "books"
    only.mkdir()
    (only / "ferry.pdf").write_bytes((folder / "ferry.pdf").read_bytes())
    store = lib_mod.LibraryStore(data_dir=root / "data", memory_dir=root / "mem")
    asyncio.run(store.scan_folders([only], sarvam=None, min_pages=4, clear_existing=True))
    return store, only / "ferry.pdf"


@pytest.fixture(autouse=True)
def empty_cache():
    sv._TRANSLATION_CACHE.clear()


def test_every_story_paragraph_has_reviewed_hindi(ferry):
    with fitz.open(ferry[1]) as doc:
        for n in range(3, 11):
            for para in lib_mod._extract_page_elements(doc[n - 1])[1]:
                hindi = sv.reviewed_translation(para, "hi-IN")
                assert hindi and re.search("[\u0900-\u097f]", hindi), para
                assert "\n" not in hindi and "नाखून" not in hindi
                assert sv.reviewed_translation(para, "ta-IN") is None
    assert sv.reviewed_translation("At seven she took the bell.", "hi-IN") is None


def test_reviewed_page_is_one_to_one_with_its_english(ferry, monkeypatch):
    store, _ = ferry
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    monkeypatch.setattr(app_mod, "_store", store)
    client = TestClient(app_mod.app)
    book = client.get("/api/library").json()["books"][0]
    ch = client.get(f"/api/books/{book['id']}").json()["chapters"][0]
    res = client.post(f"/api/chapters/{ch['id']}/translate", json={"target_language": "hi-IN", "page": 3}).json()
    assert res["model"] == "reviewed"
    out = res["translated_text"].split("\n\n")
    assert len(out) == len(res["sources"]) == 6
    blocks = [b["text"] for b in client.get(f"/api/chapters/{ch['id']}/blocks?page=3").json()["blocks"]]
    # The chapter title is not a block, so a positional match would be off by one for the whole page.
    assert res["sources"][1:] == blocks
    assert "कील" in out[res["sources"].index(next(b for b in blocks if "nail" in b))]


@pytest.mark.parametrize("bad, problem", [
    ("At seven she took the bell down.", "script"),
    (NAIL_HI + " Note: here nail means a metal nail.", "commentary"),
    (NAIL_HI * 4, "length"),
    ("सात बजे।", "length"),
])
def test_bad_model_output_is_named(bad, problem):
    assert sv._translation_problem(NAIL, bad, "hi-IN") == problem
    assert sv._translation_problem(NAIL, NAIL_HI, "hi-IN") == ""


def test_speech_and_technical_terms_must_survive():
    assert sv._translation_problem("'How much?'", "कितने?", "hi-IN") == "speech marks"
    assert sv._translation_problem("PPO needs the KL penalty.", "इसे दंड की ज़रूरत है।", "hi-IN") == "technical term"


class FakeHttp:
    """Answers the people list, then each batch with `reply(number, passage)`, and records every request."""

    def __init__(self, reply):
        self.reply, self.sent = reply, []

    async def post(self, url, headers=None, json=None):
        self.sent.append((url, json))
        if url.endswith("/translate"):
            return Reply({"translated_text": "मसौदा अनुवाद यहाँ है।"})
        if json["messages"][0]["content"].startswith("List the people"):
            return chat({"people": [{"name": "Babu", "gender": "male", "who": "her brother", "spelling": "बाबू"}]})
        return chat({k: self.reply(k, v) for k, v in loads(json["messages"][1]["content"]).items()})


class Reply:
    status_code, text = 200, ""

    def __init__(self, body):
        self.json = lambda: body


def chat(content):
    return Reply({"choices": [{"message": {"content": dumps(content, ensure_ascii=False)}}]})


def translate(http, paragraphs):
    return asyncio.run(sv.SarvamClient("test").translate_paragraphs(
        http, paragraphs, "hi-IN", scene="Her brother Babu.", before="Three buses crossed."))


def test_a_page_is_one_call_with_people_and_then_cached():
    http = FakeHttp(lambda k, v: NAIL_HI)
    page = [NAIL, "* * *", NAIL.replace("seven", "eight")]
    assert translate(http, page)["translations"] == [NAIL_HI, "* * *", NAIL_HI]
    assert len(http.sent) == 2  # the people list and one batch
    system = http.sent[1][1]["messages"][0]["content"]
    assert "Babu = बाबू: male, her brother" in system and "Three buses crossed." in system
    translate(http, page)
    assert len(http.sent) == 2


def test_only_the_bad_paragraph_falls_back_and_it_is_not_cached():
    other = "Nobody came, so she put the bell in her shopping bag and waited."
    http = FakeHttp(lambda k, v: NAIL_HI if v == NAIL else "Sorry, I cannot translate this.")
    res = translate(http, [NAIL, other])
    assert res["translations"] == [NAIL_HI, "मसौदा अनुवाद यहाँ है।"]
    assert res["model"] == "sarvam-105b+sarvam-translate:v1"
    assert any(NAIL in key for key in sv._TRANSLATION_CACHE)
    assert not any(other in key for key in sv._TRANSLATION_CACHE)


def test_long_paragraph_keeps_every_sentence_in_order():
    long = " ".join(f"Sentence number {n} of this long paragraph says a little more about the river." for n in range(30))
    http = FakeHttp(lambda k, v: " ".join(f"यह वाक्य संख्या {n} है और नदी के बारे में थोड़ा और बताता है, जैसा कि होना चाहिए।" for n in re.findall(r"\d+", v)))
    out = translate(http, [long])["translations"]
    assert len(out) == 1 and re.findall(r"\d+", out[0]) == [str(n) for n in range(30)]


def test_sample_file_states_where_its_hindi_came_from():
    path = sv.REVIEWED_TRANSLATIONS_DIR / "the_last_ferry.hi.translation.json"
    about = json.loads(path.read_text(encoding="utf-8"))["about"]
    assert "AI reviewer" in about and "No native-speaker review" in about
