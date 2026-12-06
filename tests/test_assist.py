"""harvest assist: what Claude is shown, what comes back, and that nothing is installed.

The model here is a test double (scripted replies), never Claude. The recorded Claude drafts in
examples/assist/ are checked against the hand-written parsers on the same stored pages."""

from datetime import date
from pathlib import Path

import pytest

from harvest.assist import AssistError, Claude, Reply, assist, check_module, cost, split_reply
from harvest.catalog import parse_stored
from harvest.db import Database
from harvest.reparse import reparse
from harvest.report import NightReport
from harvest.sample.run import V1_PATH, run_nights
from harvest.source import load, load_file
from harvest.store import RawStore

ROOT = Path(__file__).parent.parent
SOURCES = ROOT / "sources"
NIGHTS = (date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28))
ALERT_NIGHT = date(2026, 11, 27)


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    data = tmp_path_factory.mktemp("assist")
    reports = {r.night: r for r in run_nights(data, SOURCES, nights=NIGHTS)}
    return data, reports


def pellbrook_night(reports: dict[date, NightReport], night: date):
    return next(s for s in reports[night].sources if s.source == "pellbrook")


class ScriptedModel:
    """A test double for Claude: returns a fixed reply and keeps the prompt it was given."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[str] = []

    def __call__(self, system: str, prompt: str) -> Reply:
        self.prompts.append(prompt)
        return Reply(self.text, "test-double", len(prompt) // 4, len(self.text) // 4, None)


def run_assist(sample, model, out_dir):
    data, reports = sample
    v1 = load_file(V1_PATH)
    db, store = Database(data / "harvest.duckdb"), RawStore(data / "raw")
    try:
        return assist(
            source=v1,
            module_text=V1_PATH.read_text(),
            report=pellbrook_night(reports, ALERT_NIGHT),
            db=db,
            store=store,
            model=model,
            out_dir=out_dir,
        )
    finally:
        db.close()


def test_prompt_shows_the_alert_and_each_page_before_and_after(sample, tmp_path):
    model = ScriptedModel("The buy box moved.\n```python\n" + (SOURCES / "pellbrook.py").read_text() + "```\n")
    run_assist(sample, model, tmp_path)
    prompt = model.prompts[0]
    assert "price, currency and availability empty on" in prompt
    assert prompt.count("previous version") == 3
    assert prompt.count('class="buy-box__price"') == 3  # tonight's layout
    assert prompt.count('<p class="price">') == 3  # the layout the module was written for
    assert "def parse(page: Page)" in prompt and "class Product(BaseModel)" in prompt


def test_a_draft_is_written_beside_the_sources_and_installs_nothing(sample, tmp_path):
    data, _ = sample
    before = (SOURCES / "pellbrook.py").read_text()
    model = ScriptedModel("The buy box moved.\n```python\n" + before + "```\n")
    draft, reply = run_assist(sample, model, tmp_path / "drafts")
    assert draft.module.parent == tmp_path / "drafts" and draft.warnings == []
    assert (SOURCES / "pellbrook.py").read_text() == before
    assert "The buy box moved." in draft.notes.read_text()
    assert reply.model == "test-double"

    db, store = Database(data / "harvest.duckdb"), RawStore(data / "raw")
    try:
        empty = "SELECT count(*) FROM observations WHERE source = 'pellbrook' AND price IS NULL"
        was = db.scalar(empty)
        tried = reparse(
            db, store, load_file(draft.module), ALERT_NIGHT, None, sample[1][ALERT_NIGHT].generated_at, True
        )
        assert tried.total("filled") > 0 and db.scalar(empty) == was  # a dry run: the rows are as they were
    finally:
        db.close()


def test_a_reply_without_a_module_writes_nothing(sample, tmp_path):
    with pytest.raises(AssistError, match="no ```python block"):
        run_assist(sample, ScriptedModel("I would need to see more pages."), tmp_path / "drafts")
    assert not (tmp_path / "drafts").exists()


def test_static_checks_flag_what_a_parser_should_not_do():
    notes = check_module("import httpx\nNAME = 'x'\ndef parse(page):\n    return httpx.get(page.url)\n")
    assert "imports httpx, which a parser should not need" in notes
    assert "HOSTS is not assigned at the top level" in notes
    assert "no function links()" in notes
    assert check_module("def parse(:\n")[0].startswith("line 1: syntax error")


def test_split_reply_takes_the_last_python_block():
    text = "Old:\n```python\nold()\n```\nNew module:\n```python\nNAME = 'x'\n```\n"
    explanation, module = split_reply(text)
    assert module == "NAME = 'x'\n" and explanation.endswith("New module:")


def test_claude_explains_a_missing_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(AssistError, match="harvest assist needs"):
        Claude(api_key=None)("system", "prompt")


def test_cost_is_priced_from_usage():
    assert cost("claude-sonnet-5-5", 5_505, 2_660) == 0.0376
    assert cost("a-model-with-no-price", 1, 1) is None


@pytest.mark.parametrize("night", [date(2026, 11, 26), ALERT_NIGHT, date(2026, 11, 28)])
def test_recorded_claude_draft_matches_the_hand_written_fix(sample, night):
    """examples/assist/pellbrook-2026-11-27/pellbrook.py, as Claude wrote it, against sources/pellbrook.py:
    the same rows on the old layout, the mixed night and the new layout."""
    data, _ = sample
    claude = load_file(ROOT / "examples/assist/pellbrook-2026-11-27/pellbrook.py")
    hand = load("pellbrook", SOURCES)
    db, store = Database(data / "harvest.duckdb", read_only=True), RawStore(data / "raw")
    try:
        run_id = f"pellbrook/{night}"
        ours, theirs = parse_stored(db, store, hand, run_id), parse_stored(db, store, claude, run_id)
        assert theirs.observations == ours.observations and len(ours.observations) == 109
    finally:
        db.close()
