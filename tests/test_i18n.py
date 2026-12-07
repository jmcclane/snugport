"""The dashboard and the sign-in page are written in German and looked up in ui_en.json for English."""
import ast
import html.parser
import json
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from snugport import i18n
from snugport.config import form_to_text, parse_config, text_to_form
from snugport.runtime import Runtime
from snugport.web import create_app

SRC = Path(__file__).parent.parent / "src" / "snugport"
PAGES = ("dashboard.html", "login.html")
SAME_IN_BOTH = {"Snugport"}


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
    monkeypatch.delenv("SNUGPORT_UI_PASSWORD", raising=False)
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
    c.post("/api/password", json={"old": "", "new": "correct horse"}, headers={"X-Requested-With": "snugport"})
    page = TestClient(c.app).get("/login").text
    assert '<html lang="en">' in page and '"Angemeldet bleiben": "Keep me signed in"' in page


def test_language_is_german_or_english():
    assert parse_config("{}").language == "de"
    assert parse_config("language: en").language == "en"
    with pytest.raises(ValueError):
        parse_config("language: fr")


# --- the service's own texts: tr("…") in the Python code, looked up in messages_en.json ---


@pytest.fixture(autouse=True)
def german_again():
    yield
    i18n.set_language("de")


def tr_calls() -> list[ast.Call]:
    calls = []
    for file in sorted(SRC.rglob("*.py")):
        calls += [n for n in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "tr"]
    return calls


def messages() -> dict[str, str]:
    return json.loads((SRC / "messages_en.json").read_text(encoding="utf-8"))


def slots(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def test_every_message_has_an_english_one():
    calls = tr_calls()
    assert len(calls) > 90
    assert all(isinstance(c.args[0], ast.Constant) for c in calls)  # a text put together at run time cannot be looked up
    used = {c.args[0].value for c in calls}
    assert used - set(messages()) == set()
    assert set(messages()) - used == set()


def test_messages_take_the_values_they_are_given():
    for call in tr_calls():
        german = call.args[0].value
        assert slots(german) == {k.arg for k in call.keywords}, german
        assert slots(messages()[german]) == slots(german), german


SMALL = """
data_dir: {tmp}/data
language: {language}
accounts:
  - {{name: home, apple_id: demo@example.com, provider: fake}}
photos:
  - {{name: fotos, account: home, target: {tmp}/photos}}
"""


@pytest.mark.parametrize("language, schedule, wrong, missing", [
    ("de", "alle 6 h", "Benutzername oder Passwort falsch.", "Job 'x' nicht gefunden"),
    ("en", "every 6 h", "Wrong username or password.", "Job 'x' not found"),
])
def test_service_speaks_the_configured_language(tmp_path, monkeypatch, language, schedule, wrong, missing):
    monkeypatch.delenv("SNUGPORT_UI_PASSWORD", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(SMALL.format(tmp=tmp_path, language=language))
    rt = Runtime(path)
    c = TestClient(create_app(rt, run_scheduler=False))
    h = {"X-Requested-With": "snugport"}
    assert c.get("/api/status").json()["jobs"][0]["schedule"] == schedule
    assert c.post("/api/jobs/x/run", json={}, headers=h).json()["detail"] == missing
    rt.set_ui_password("correct horse")
    assert TestClient(c.app).post("/api/login", json={"username": "admin", "password": "no"}, headers=h).json()["detail"] == wrong


def test_language_changes_when_the_configuration_is_saved(tmp_path, monkeypatch):
    monkeypatch.delenv("SNUGPORT_UI_PASSWORD", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(SMALL.format(tmp=tmp_path, language="de"))
    rt = Runtime(path)
    rt.apply_config(SMALL.format(tmp=tmp_path, language="en"))
    assert rt.service.status()["jobs"][0]["schedule"] == "every 6 h"
    rt.service.set_paused(True)
    assert rt.service.state.events(1)[0]["message"] == "Automatic runs paused."


def test_example_follows_the_language(tmp_path, monkeypatch):
    german, english = (yaml.safe_load((SRC / name).read_text(encoding="utf-8"))
                       for name in ("config.example.yaml", "config.example.en.yaml"))
    assert parse_config((SRC / "config.example.en.yaml").read_text(encoding="utf-8"), tmp_path).language == "en"
    shape = lambda v: {k: shape(x) for k, x in v.items()} if isinstance(v, dict) else [shape(x) for x in v] if isinstance(v, list) else None
    assert shape(english) == shape(german)  # the same options, only the words differ
    assert "example configuration" in client(tmp_path, monkeypatch, "en").get("/api/config").json()["example"]


def test_generated_file_is_headed_in_its_language():
    form = text_to_form("language: en\nstale_after_hours: 24")
    assert form_to_text(form).startswith("# Snugport - configuration (created in the dashboard)\n")
    assert form_to_text({**form, "language": "de"}).startswith("# Snugport - Konfiguration (im Dashboard erzeugt)\n")
