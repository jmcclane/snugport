"""The dashboard and the sign-in page are written in German and looked up in ui_en.json for English."""
import html.parser
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harbor.config import parse_config
from harbor.runtime import Runtime
from harbor.web import create_app

SRC = Path(__file__).parent.parent / "src" / "harbor"
PAGES = ("dashboard.html", "login.html")
SAME_IN_BOTH = {"iCloud Harbor"}


def texts(page: str) -> set[str]:
    """Every text a page shows: the T-tagged templates of its script and the texts of its markup."""
    source = (SRC / page).read_text(encoding="utf-8")
    script = source[source.index("<script>"):source.index("</script>")]
    found = {re.sub(r"\$\{[^}]*\}", "{}", t) for t in re.findall(r"T`((?:[^`\\]|\\.)*)`", script)}

    class Markup(html.parser.HTMLParser):
        skip = 0

        def handle_starttag(self, tag, attrs):
            self.skip += tag in ("script", "style")
            found.update(v for k, v in attrs if k in ("placeholder", "aria-label") and v)

        def handle_endtag(self, tag):
            self.skip -= tag in ("script", "style")

        def handle_data(self, data):
            if not self.skip and re.search("[A-Za-z]", data):
                found.add(data.strip())

    Markup().feed(source)
    return found - SAME_IN_BOTH


def table() -> dict[str, str]:
    return json.loads((SRC / "ui_en.json").read_text(encoding="utf-8"))


def test_every_text_has_an_english_one():
    used = set().union(*(texts(p) for p in PAGES))
    assert len(used) > 300  # the pages were read at all
    assert used - set(table()) == set()
    assert set(table()) - used == set()  # nothing left behind by a text that is gone


def test_english_texts_take_the_same_values():
    for german, english in table().items():
        slots = sorted(int(i) for i in re.findall(r"\{(\d+)\}", english))
        assert slots == list(range(german.count("{}"))), german
        assert "{}" not in english, german


def test_templates_stay_readable_for_the_check():
    # A value with braces or a nested template would split the text the check reads.
    for page in PAGES:
        for text in texts(page):
            assert "${" not in text and "}" not in text.replace("{}", ""), text


def client(tmp_path, monkeypatch, language=None):
    monkeypatch.delenv("HARBOR_UI_PASSWORD", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(f"data_dir: {tmp_path}/data\n" + (f"language: {language}\n" if language else ""))
    return TestClient(create_app(Runtime(path), run_scheduler=False))


def test_pages_are_german_by_default(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    for url in ("/", "/login"):
        page = c.get(url, follow_redirects=False)
        if page.status_code == 303:  # no password set: the sign-in page leads on to the dashboard
            continue
        assert '<html lang="de">' in page.text and "EN = /*EN*/{};" in page.text


def test_pages_in_english_carry_the_table(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch, "en")
    page = c.get("/").text
    assert '<html lang="en">' in page and "EN = /*EN*/{};" not in page
    assert '"Übersicht": "Overview"' in page


def test_sign_in_page_in_english(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch, "en")
    c.app.state  # the app exists; set a password so that the sign-in page is shown
    c.post("/api/password", json={"old": "", "new": "correct horse"}, headers={"X-Requested-With": "harbor"})
    page = TestClient(c.app).get("/login").text
    assert '<html lang="en">' in page and '"Angemeldet bleiben": "Keep me signed in"' in page


def test_language_is_german_or_english():
    assert parse_config("{}").language == "de"
    assert parse_config("language: en").language == "en"
    with pytest.raises(ValueError):
        parse_config("language: fr")
