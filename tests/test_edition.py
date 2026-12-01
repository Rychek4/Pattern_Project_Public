"""
Edition assembly + delivery tests (agency/newspaper/{edition,assembler,
delivery}.py): channel selection within budget, section mapping via source
affinities, the edition lifecycle (built → delivered stamps printed items;
failed → one-line notice, no number consumed), the briefing provider's
three behaviors, and the worker's once-per-day due logic.

Offline: slates are hand-built dicts; build_slate is monkeypatched for the
build path; DB is the real temp schema.
"""

import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.conftest import evict_core_stubs

evict_core_stubs()

import config
from agency.newspaper import assembler
from agency.newspaper import delivery
from agency.newspaper import edition as ed
from agency.newspaper import policy as pol
from agency.newspaper.delivery import EditionWorker, NewspaperBriefingProvider


@pytest.fixture
def newspaper_dir(tmp_path, monkeypatch):
    d = tmp_path / "newspaper"
    monkeypatch.setattr(config, "NEWSPAPER_DATA_DIR", d, raising=False)
    monkeypatch.setattr(pol, "_last_good_policy", None)
    monkeypatch.setattr(config, "NEWSPAPER_ENABLED", True, raising=False)
    return d


# Test-local policy data: invented desks and feeds appended to the shipped
# (empty) default policy, so nothing here depends on built-in content.
TEST_SECTIONS = '''
[[sections.section]]
name = "The World"
affinities = []

[[sections.section]]
name = "Technology"
affinities = ["tech", "open_source"]

[[sections.section]]
name = "Science"
affinities = ["science"]

[[sections.section]]
name = "Sport"
affinities = ["sport"]

[[sections.section]]
name = "Local"
affinities = ["local"]

[[sections.section]]
name = "Culture"
affinities = ["culture"]
'''

TEST_SOURCES = '''
[[source]]
name = "Example Wire One"
url = "https://wire-one.example.com/feed.xml"
layer = "wire"

[[source]]
name = "Example Tech Blog"
url = "https://example.com/feed.xml"
layer = "domain"
cluster_affinities = ["tech"]
trust_weight = 0.8

[[source]]
name = "Example Fanzine"
url = "https://fanzine.example.org/feed.xml"
layer = "domain"
cluster_affinities = ["sport"]
trust_weight = 0.7
'''


def _extend_policy(extra):
    """Create the default policy file and append test-local entries."""
    path = pol.ensure_policy_file()
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return path


@pytest.fixture
def sectioned_policy(newspaper_dir):
    """A policy with several invented desks (and still no sources)."""
    return _extend_policy(TEST_SECTIONS)


@pytest.fixture
def registered_source(fresh_db):
    """One registered feed, so the edition worker has a reason to build."""
    from agency.feeds.sources import sync_sources
    sync_sources([{"name": "Example Wire One",
                   "url": "https://wire-one.example.com/feed.xml",
                   "layer": "wire"}])


@pytest.fixture(autouse=True)
def _fresh_delivery_state(monkeypatch):
    """The no-sources notice and the policy stamp are per-process state."""
    monkeypatch.setattr(delivery, "_no_sources_noted", False)
    monkeypatch.setattr(delivery, "_policy_synced_stamp",
                        delivery._NEVER_SYNCED)


@pytest.fixture
def health_events(monkeypatch):
    events = []
    monkeypatch.setattr(
        ed, "record_health_event",
        lambda system, sev, msg, _e=events: _e.append((system, sev, msg)))
    return events


def _slate_item(id, title, composite, sources=None, convergence=0,
                corner=False, wire_summary=None, interest=None,
                has_full_text=False, author=None):
    return {
        "id": id, "title": title, "summary": f"summary {id}",
        "url": f"https://x/{id}",
        "has_full_text": has_full_text, "author": author,
        "sources": sources or [{"name": "ap", "layer": "wire"}],
        "published_at": None, "convergence": convergence,
        "scores": {"composite": composite, "relevance": composite,
                   "novelty": 1.0, "organic_relevance": 0.0},
        "cluster": None, "matched_interest": interest,
        "interest_matches": [], "corner_candidate": corner, "wire":
            {"summary": wire_summary, "entities": [], "claims": ["c1"],
             "is_primary_source": False} if wire_summary else None,
    }


def _slate(items, page_one=None, run_ref="slate-test"):
    items = sorted(items, key=lambda i: i["scores"]["composite"], reverse=True)
    return {
        "run_ref": run_ref, "trigger": "test",
        "generated_at": datetime.now().isoformat(), "duration_ms": 1,
        "policy_version": "1+testhash", "policy_stale": False,
        "source_sync": None, "interests_loaded": 0, "interests_review_due": [],
        "stage_counts": {"candidates": len(items), "unscoreable": 0,
                         "dedup_collapsed": 2, "suppressed": 1,
                         "delta_dropped": 3, "embargo_held": 0},
        "wire_room": None, "items": items,
        "page_one_candidates": page_one or [],
        "corner_candidates": [i["id"] for i in items if i["corner_candidate"]],
        "insert_candidates": {},
    }


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def test_select_channels_respects_quotas_and_budget(fresh_db, newspaper_dir,
                                                    monkeypatch):
    policy = pol.load_policy()
    # Tighten the budget so the test exercises the ceiling: 5 total.
    path = newspaper_dir / "policy.toml"
    text = re.sub(r"max_items = \d+", "max_items = 5", path.read_text())
    path.write_text(text.replace("corner_cap = 2", "corner_cap = 1"))
    policy = pol.load_policy()

    items = [
        _slate_item(1, "converged A", 0.5, convergence=3),
        _slate_item(2, "converged B", 0.4, convergence=2),
        _slate_item(3, "converged C", 0.3, convergence=2),
        _slate_item(4, "flyer", 0.2, corner=True),
        _slate_item(5, "flyer 2", 0.15, corner=True),
        _slate_item(6, "story", 0.9),
        _slate_item(7, "story", 0.8),
        _slate_item(8, "story", 0.7),
    ]
    selection = assembler.select_channels(
        _slate(items, page_one=[1, 2, 3]), policy)

    assert selection["page_one"] == [1, 2]          # quota 2 despite 3 candidates
    assert selection["corner"] == [4]               # cap tightened to 1
    assert selection["total"] == 5                  # budget ceiling
    section_ids = [i for ids in selection["sections"].values() for i in ids]
    assert section_ids == [6, 7]                    # best composites fill the rest
    assert 3 not in section_ids                     # page-one leftovers compete normally


def test_page_one_is_never_empty_without_convergence(fresh_db, newspaper_dir):
    """A newspaper always has a front page. Convergence is how a story earns
    the lead, not a precondition for having one — outlets differentiate at
    the story level now, so most mornings nothing converges at all."""
    policy = pol.load_policy()
    items = [
        _slate_item(1, "strongest", 0.9),
        _slate_item(2, "next", 0.8),
        _slate_item(3, "third", 0.7),
    ]
    selection = assembler.select_channels(_slate(items, page_one=[]), policy)

    assert selection["page_one"] == [1, 2]   # quota filled by composite
    section_ids = [i for ids in selection["sections"].values() for i in ids]
    assert section_ids == [3]                # the rest fall through as usual
    assert 1 not in section_ids              # and are not printed twice


def test_convergence_still_gets_first_claim_on_page_one(fresh_db, newspaper_dir):
    """The fallback fills what convergence leaves; it never displaces it."""
    policy = pol.load_policy()
    items = [
        _slate_item(1, "high composite, alone", 0.9),
        _slate_item(2, "corroborated", 0.2, convergence=3),
    ]
    selection = assembler.select_channels(_slate(items, page_one=[2]), policy)

    assert selection["page_one"] == [2, 1]   # corroborated leads, then the best


def test_map_section_uses_registry_affinities(fresh_db):
    from agency.feeds.sources import sync_sources
    sync_sources([
        {"name": "labnotes", "url": "https://a/rss", "layer": "domain",
         "cluster_affinities": ["science", "space"]},
        {"name": "ap", "url": "https://b/rss", "layer": "wire"},
    ])
    affinities = assembler._source_affinity_map()
    sections = [{"name": "Science", "affinities": ["science", "space"]},
                {"name": "Technology", "affinities": ["tech"]}]

    science_item = _slate_item(1, "telescope news", 0.5,
                               sources=[{"name": "labnotes", "layer": "domain"}])
    wire_item = _slate_item(2, "world news", 0.5,
                            sources=[{"name": "ap", "layer": "wire"}])
    assert assembler.map_section(science_item, affinities, sections, "The World") == "Science"
    assert assembler.map_section(wire_item, affinities, sections, "The World") == "The World"
    # No sections declared at all: everything files under the default desk.
    assert assembler.map_section(science_item, affinities, [], "The World") == "The World"


# ---------------------------------------------------------------------------
# Edition lifecycle
# ---------------------------------------------------------------------------

def _build_via_fake_slate(monkeypatch, items, page_one=None, build_date=None):
    slate = _slate(items, page_one=page_one)
    monkeypatch.setattr(assembler, "build_slate",
                        lambda include_wire=True, trigger="worker": slate)
    return assembler.build_edition(build_date or date.today())


def test_build_edition_writes_row_and_numbers(fresh_db, newspaper_dir, monkeypatch):
    built = _build_via_fake_slate(monkeypatch, [_slate_item(1, "s", 0.5)])
    assert built.status == "built" and built.edition_number == 1
    assert built.colophon["auctions_run"] == 0
    assert built.colophon["items_dropped_delta"] == 3

    # Same day: returns the existing row, builds nothing new.
    again = assembler.build_edition(date.today())
    assert again.id == built.id


def test_build_failure_writes_failed_row_without_number(fresh_db, newspaper_dir,
                                                        monkeypatch):
    def boom(include_wire=True, trigger="worker"):
        raise RuntimeError("pipeline exploded")
    monkeypatch.setattr(assembler, "build_slate", boom)
    failed = assembler.build_edition(date.today())
    assert failed.status == "failed" and "exploded" in failed.error
    assert failed.edition_number is None
    assert ed.next_edition_number() == 1  # failed day consumed no number


def _seed_items(*ids):
    from core.database import get_database
    with get_database().get_connection() as conn:
        for i in ids:
            conn.execute(
                "INSERT INTO feed_items (id, source_name, guid, fetched_at) "
                "VALUES (?, 'w', ?, ?)", (i, f"g{i}", datetime.now().isoformat()))


def _item_rows():
    from core.database import get_database
    with get_database().get_connection() as conn:
        return {r["id"]: dict(r) for r in
                conn.execute("SELECT * FROM feed_items").fetchall()}


def test_editor_record_is_what_gets_stamped(fresh_db, newspaper_dir, monkeypatch):
    """The clerk's shortlist is not the paper. An editor prints stories the
    ranking passed over and cuts shortlisted ones, so stamping the shortlist
    would bury stories that never ran and leave printed ones unrecorded.
    Only the editor's own account is stamped."""
    _seed_items(1, 2, 3, 4)
    built = _build_via_fake_slate(
        monkeypatch,
        [_slate_item(1, "shortlisted, printed", 0.9),
         _slate_item(2, "shortlisted, cut", 0.5),
         _slate_item(3, "shortlisted, cut", 0.2, corner=True),
         _slate_item(4, "shortlisted, cut", 0.1)],
        page_one=[1])

    # The editor printed one shortlisted story and merged in item 4.
    assert ed.record_printed_contents([1, 4], note="merged two wire items") == 2
    ed.mark_edition_delivered(built.id)

    assert ed.get_edition_for_date(date.today()).status == "delivered"
    rows = _item_rows()
    assert rows[1]["edition_ref"] == "ed-1" and rows[1]["channel"] == "printed"
    assert rows[4]["edition_ref"] == "ed-1"
    # Shortlisted-but-cut stories stay in the pool — never silently buried.
    assert rows[2]["edition_ref"] is None
    assert rows[3]["edition_ref"] is None


def test_delivery_without_a_record_stamps_nothing_and_says_so(
        fresh_db, newspaper_dir, monkeypatch, health_events):
    """If the editor never reports, prefer the visible failure (a story may
    repeat tomorrow) over the invisible one (burying stories that never ran)."""
    _seed_items(1, 2)
    built = _build_via_fake_slate(
        monkeypatch, [_slate_item(1, "a", 0.9), _slate_item(2, "b", 0.5)],
        page_one=[1])
    ed.mark_edition_delivered(built.id)

    assert all(r["edition_ref"] is None for r in _item_rows().values())
    assert any("did not call record_edition_contents" in msg
               for _, _, msg in health_events)


def test_record_tool_validates_and_reports(fresh_db, newspaper_dir, monkeypatch):
    """The tool is the editor's only path to the record, so it must fail
    loudly rather than silently accepting nothing."""
    from agency.tools.executor import ToolExecutor
    ex = ToolExecutor.__new__(ToolExecutor)

    bad = ex._exec_record_edition_contents({"item_ids": []}, "t1", {})
    assert bad.is_error and "No usable item ids" in bad.content

    _seed_items(1, 2)
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "a", 0.9),
                                        _slate_item(2, "b", 0.5)], page_one=[1])
    ok = ex._exec_record_edition_contents({"item_ids": [1, "2"]}, "t2", {})
    assert not ok.is_error and "Recorded 2 printed stories" in ok.content
    assert all(r["edition_ref"] == "ed-1" for r in _item_rows().values())

    # No edition for the day → says so instead of pretending it recorded.
    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute("DELETE FROM editions")
    none = ex._exec_record_edition_contents({"item_ids": [1]}, "t3", {})
    assert none.is_error and "no edition for today" in none.content


def test_record_ignores_already_printed_items(fresh_db, newspaper_dir,
                                              monkeypatch):
    """A re-report (or a story carried over) never re-stamps a prior edition."""
    _seed_items(1, 2)
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "a", 0.9),
                                        _slate_item(2, "b", 0.5)], page_one=[1])
    assert ed.record_printed_contents([1]) == 1
    assert ed.record_printed_contents([1, 2]) == 1   # only item 2 is new
    rows = _item_rows()
    assert rows[1]["edition_ref"] == "ed-1" and rows[2]["edition_ref"] == "ed-1"


# ---------------------------------------------------------------------------
# Briefing provider
# ---------------------------------------------------------------------------

def test_provider_serves_edition_and_marks_delivered(fresh_db, newspaper_dir,
                                                     monkeypatch):
    built = _build_via_fake_slate(
        monkeypatch,
        [_slate_item(1, "grid storage milestone", 0.9, convergence=2,
                     wire_summary="Storage crossed a threshold."),
         _slate_item(2, "quiet story", 0.5)],
        page_one=[1])

    provider = NewspaperBriefingProvider()
    block = provider.collect()
    assert block is not None and block.provider == "newspaper"
    assert "<newspaper_edition>" in block.text
    assert "The Record" in block.text            # masthead, from policy
    assert "Edition No. 1" in block.text
    assert "grid storage milestone" in block.text
    assert "Storage crossed a threshold." in block.text  # wire summary preferred
    assert 'present_document(mode="newspaper"' in block.text
    assert "Auctions run on your attention: 0." in block.text
    assert "DATA" in block.text                  # untrusted envelope framing

    provider.mark_delivered(block)
    assert ed.get_edition_for_date(date.today()).status == "delivered"
    assert provider.collect() is None            # never re-served


def test_envelope_full_text_reprint_and_no_links(fresh_db, newspaper_dir,
                                                 monkeypatch):
    """The reprint path: a selected item whose feed carried the whole article
    gets its full text (with byline) into the envelope; the briefing contains
    no URLs and instructs no-links, editor-authored copy."""
    from core.database import get_database
    body = "The complete match report, every paragraph of it. " * 30
    with get_database().get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO feed_items (source_name, guid, fetched_at, "
            "title_raw, content_raw, author) VALUES "
            "('fanzine', 'ft-1', ?, 'match report', ?, 'Jane Doe')",
            (datetime.now().isoformat(), body))
        full_id = cur.lastrowid

    _build_via_fake_slate(
        monkeypatch,
        [_slate_item(full_id, "match report", 0.9,
                     has_full_text=True, author="Jane Doe"),
         _slate_item(full_id + 1, "wire story", 0.8,
                     wire_summary="Something happened.")],
        page_one=[full_id])

    block = NewspaperBriefingProvider().collect()
    assert block is not None
    text = block.text
    # Reprint material rides the envelope, bylined.
    assert "FULL TEXT AVAILABLE" in text
    assert "FULL TEXTS (free articles" in text
    assert "By Jane Doe · fanzine" in text
    assert "The complete match report" in text
    # No URLs anywhere in the briefing; no link instruction survives.
    assert "https://" not in text and "link:" not in text
    assert "link each story" not in text
    assert "NO links or URLs anywhere" in text   # stated once, in the contract
    # The authorship instruction is present.
    assert "you are the staff writer" in text


def test_envelope_without_full_text_has_no_reprint_block(fresh_db,
                                                         newspaper_dir,
                                                         monkeypatch):
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "plain story", 0.7)])
    block = NewspaperBriefingProvider().collect()
    assert block is not None
    assert "FULL TEXTS (free articles" not in block.text
    assert "FULL TEXT AVAILABLE" not in block.text
    assert "https://" not in block.text


def test_envelope_is_the_whole_day_filed_by_desk(fresh_db, sectioned_policy,
                                                 monkeypatch):
    """No shortlist. Every desk gets its own shelf, so the subject this
    household talks about most can't crowd the world off the menu."""
    wire = [{"name": "wire-one", "layer": "wire"}]
    preprints = [{"name": "preprint server", "layer": "domain"}]
    items = [_slate_item(i, f"ai paper {i}", 0.9 - i / 100, sources=preprints)
             for i in range(1, 20)]
    # Wire stories about the world, scored low against an AI topology.
    items.append(_slate_item(90, "harbour strike settled", 0.05, sources=wire))
    items.append(_slate_item(91, "regional court ruling", 0.04, sources=wire))

    _build_via_fake_slate(monkeypatch, items, page_one=[])
    text = NewspaperBriefingProvider().collect().text

    assert "TODAY'S STORIES" in text
    # Low-scoring wire stories reach the editor, on the World desk...
    assert "harbour strike settled" in text and "regional court ruling" in text
    assert text.index("harbour") < text.index("ai paper")   # World filed first
    # ...and the desk is honest about what it is holding back.
    assert "available, showing" in text
    # Nothing is pre-chosen, and no rule forbids printing any of it.
    assert "SUGGESTED LEAD" not in text and "never add" not in text
    assert "nothing has been chosen for you" in text
    assert "No single topic should own the paper" in text


def test_full_text_offered_for_any_printable_story(fresh_db, newspaper_dir,
                                                   monkeypatch):
    """'FULL TEXT AVAILABLE' must never be a promise the envelope breaks —
    a low-scoring story the editor may still print carries its text too."""
    from core.database import get_database
    body = "The whole match report, every paragraph of it. " * 30
    with get_database().get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO feed_items (source_name, guid, fetched_at, "
            "title_raw, content_raw, author) VALUES "
            "('fanzine', 'ft-9', ?, 'match report', ?, 'Jane Doe')",
            (datetime.now().isoformat(), body))
        printable = cur.lastrowid

    items = [_slate_item(i, f"filler {i}", 0.9) for i in range(1, 6)]
    items.append(_slate_item(printable, "match report", 0.01,
                             has_full_text=True, author="Jane Doe"))

    _build_via_fake_slate(monkeypatch, items, page_one=[])
    text = NewspaperBriefingProvider().collect().text

    assert "FULL TEXT AVAILABLE" in text
    assert "By Jane Doe · fanzine" in text
    assert "The whole match report" in text


def test_skeleton_carries_the_contract(fresh_db, sectioned_policy, monkeypatch):
    """The contract rides a literal skeleton the editor copies; prose
    statements of whole-document invariants decay across a long compose
    (desks run out of order, a correction rides in the ticker, a lead gets
    set as an h1). The heading grammar and the frame are code dependencies
    (the stylesheet is positional) and must be emitted, not described.
    Structure is emitted, so assert the emission."""
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "a story", 0.9)],
                          page_one=[])
    text = NewspaperBriefingProvider().collect().text

    skel = text[text.index("BEGIN SKELETON"):text.index("END SKELETON")]

    # Desks appear as literal h2 headings, in masthead order.
    names = [s["name"] for s in pol.load_policy().sections]
    assert names == ["The World", "Technology", "Science", "Sport", "Local",
                     "Culture"]
    positions = [skel.index(f"## {n}") for n in names]
    assert positions == sorted(positions)

    # Full page order: masthead → Page One slot → desks → ticker → Corner →
    # corrections → colophon.
    assert (skel.index("# ") < skel.index("[Page One") < positions[0]
            < positions[-1] < skel.index('class="np-data"')
            < skel.index('class="np-corner"')
            < skel.index('class="np-corrections"')
            < skel.index('class="np-colophon"'))

    # The Corner's standing name precedes the piece's own title.
    corner = skel[skel.index('class="np-corner"'):
                  skel.index('class="np-corrections"')]
    assert corner.index("standing name") < corner.index("piece's own title")

    # Corrections routing and ticker fencing are stated at the slot itself.
    assert "never in the ticker" in skel
    assert "watch updates only" in skel

    # The colophon is prefilled — real numbers and the exact final line,
    # no slots left for the editor to recompute.
    colophon = skel[skel.index('class="np-colophon"'):]
    assert "Auctions run on your attention: 0." in colophon
    assert "[" not in colophon
    assert "Items evaluated: 1" in colophon  # from the fake slate's counts

    # The grammar is stated as law: heading levels are code dependencies.
    assert "every story headline is an h3" in text
    assert "h1 is the masthead's alone" in text
    assert "add no headings or sections the skeleton doesn't show" in text


def test_instructions_state_contract_and_leave_craft_alone(fresh_db,
                                                           newspaper_dir,
                                                           monkeypatch):
    """Contract in the skeleton, craft in the tool description.

    The layout hooks (np-lead, np-major, kickers, decks...) are documented
    once, in present_document's own description, and prescribing them a
    second time in the compose prose buries frame rules such as the
    Corner's standing head. So the compose instruction does NOT re-teach
    them, and the skeleton carries only frame markup (masthead, desks,
    np-data/np-corner/np-corrections/np-colophon), never the craft hooks."""
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "a story", 0.9)],
                          page_one=[])
    text = NewspaperBriefingProvider().collect().text
    instructions = text.split("</newspaper_edition>")[1]

    # The contract survives, in full — as a copyable frame plus two prose
    # rules (grammar and no-links).
    assert "standing name" in instructions
    assert "never this piece's title" in instructions
    assert 'class="np-corner"' in instructions
    assert 'class="np-colophon"' in instructions
    assert "Auctions run on your attention: 0." in instructions
    assert "NO links or URLs anywhere" in instructions

    # The craft is invited, not dictated.
    assert "give the page a shape" in instructions
    for hook in ("np-lead", "np-major", "np-kicker", "np-deck",
                 "np-briefs", "np-dateline", "np-byline"):
        assert hook not in instructions, f"{hook} re-prescribed in compose"


def test_provider_serves_failure_notice_once(fresh_db, newspaper_dir, monkeypatch):
    def boom(include_wire=True, trigger="worker"):
        raise RuntimeError("db locked")
    monkeypatch.setattr(assembler, "build_slate", boom)
    assembler.build_edition(date.today())

    provider = NewspaperBriefingProvider()
    block = provider.collect()
    assert block is not None
    assert "failed to assemble" in block.text and "db locked" in block.text
    assert "<newspaper_edition>" not in block.text  # one line, not a stale paper

    provider.mark_delivered(block)
    assert provider.collect() is None  # notice not repeated


def test_provider_silent_when_disabled_or_nothing(fresh_db, newspaper_dir,
                                                  monkeypatch):
    assert NewspaperBriefingProvider().collect() is None  # no edition today
    monkeypatch.setattr(config, "NEWSPAPER_ENABLED", False, raising=False)
    assert NewspaperBriefingProvider().collect() is None


# ---------------------------------------------------------------------------
# Worker due logic
# ---------------------------------------------------------------------------

def test_startup_syncs_sources_from_policy(fresh_db, newspaper_dir):
    """The registry is policy's projection, applied at startup — not a side
    effect of building a slate. Without this an install registers no
    sources until its first build, the feed worker finds nothing due, and
    the cold-start guard waits on an inventory that can never arrive."""
    from agency.feeds.sources import list_sources
    _extend_policy(TEST_SOURCES)
    assert list_sources() == []

    delivery.apply_sources_at_startup()

    sources = list_sources()
    assert len(sources) == 3           # exactly the policy's list
    assert {s.name for s in sources} == {"Example Wire One",
                                         "Example Tech Blog",
                                         "Example Fanzine"}


def test_startup_with_default_policy_registers_nothing(fresh_db, newspaper_dir,
                                                       monkeypatch):
    """The shipped policy lists no sources: startup is a quiet no-op — no
    registry rows, no health events, no error log."""
    from agency.feeds.sources import list_sources
    events, errors = [], []
    monkeypatch.setattr(
        "core.health_ledger.record_health_event",
        lambda system, sev, msg: events.append((system, sev, msg)))
    monkeypatch.setattr(delivery, "log_error", lambda msg: errors.append(msg))

    delivery.apply_sources_at_startup()

    assert list_sources(include_inactive=True) == []
    assert events == [] and errors == []


def test_startup_source_sync_survives_bad_policy(fresh_db, newspaper_dir,
                                                 monkeypatch):
    """A broken policy file must never stop the service from starting."""
    events = []
    monkeypatch.setattr(
        "core.health_ledger.record_health_event",
        lambda system, sev, msg: events.append((system, sev, msg)))
    monkeypatch.setattr(delivery, "log_error", lambda msg: None)
    monkeypatch.setattr(pol, "load_policy",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    delivery.apply_sources_at_startup()  # does not raise

    assert any("sync feed sources" in msg for _, _, msg in events)


def test_worker_cold_start_wait_is_bounded(fresh_db, newspaper_dir,
                                           registered_source, monkeypatch):
    """The wait for a cold inventory expires: a feed layer that never
    delivers still gets a paper that says so. Silence is never an outcome."""
    calls = []
    monkeypatch.setattr(assembler, "build_edition",
                        lambda d, trigger="worker": calls.append(d))
    monkeypatch.setattr(config, "NEWSPAPER_BUILD_TIME", "00:00", raising=False)
    monkeypatch.setattr(config, "FEEDS_ENABLED", True, raising=False)
    worker = EditionWorker(check_interval=999)

    worker._tick()
    assert calls == [] and worker._waiting_since is not None

    # Still inside the grace period: keep waiting.
    worker._waiting_since = datetime.now() - timedelta(
        minutes=EditionWorker.COLD_START_GRACE_MINUTES - 1)
    worker._tick()
    assert calls == []

    # Past it: print what we have rather than stay silent.
    worker._waiting_since = datetime.now() - timedelta(
        minutes=EditionWorker.COLD_START_GRACE_MINUTES + 1)
    worker._tick()
    assert calls == [date.today()]


def test_worker_cold_start_waits_for_feed_inventory(fresh_db, newspaper_dir,
                                                    registered_source,
                                                    monkeypatch):
    """A boot past build time must not print an empty paper before the feed
    worker's first fetch lands — the tick waits while inventory is bare."""
    calls = []
    monkeypatch.setattr(assembler, "build_edition",
                        lambda d, trigger="worker": calls.append(d))
    monkeypatch.setattr(config, "NEWSPAPER_BUILD_TIME", "00:00", raising=False)
    monkeypatch.setattr(config, "FEEDS_ENABLED", True, raising=False)
    worker = EditionWorker(check_interval=999)

    worker._tick()
    assert calls == []  # inventory empty: wait for feeds, consume no date

    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute("INSERT INTO feed_items (source_name, guid, fetched_at) "
                     "VALUES ('w', 'g-cold', ?)",
                     (datetime.now().isoformat(),))
    worker._tick()
    assert calls == [date.today()]  # inventory landed: build proceeds


def _quiet_worker(monkeypatch):
    """An EditionWorker past its build time, with build_edition, the info
    log and both health-event entry points captured."""
    seen = {"builds": [], "logs": [], "events": [], "errors": []}
    monkeypatch.setattr(assembler, "build_edition",
                        lambda d, trigger="worker": seen["builds"].append(d))
    monkeypatch.setattr(
        delivery, "log_info",
        lambda msg, prefix=None: seen["logs"].append(msg))
    monkeypatch.setattr(delivery, "log_error",
                        lambda msg: seen["errors"].append(msg))
    for target in ("core.health_ledger.record_health_event",
                   "agency.newspaper.policy.record_health_event",
                   "agency.feeds.sources.record_health_event"):
        monkeypatch.setattr(
            target,
            lambda system, sev, msg: seen["events"].append((system, sev, msg)))
    monkeypatch.setattr(config, "NEWSPAPER_BUILD_TIME", "00:00", raising=False)
    monkeypatch.setattr(config, "FEEDS_ENABLED", True, raising=False)
    return EditionWorker(check_interval=999), seen


def test_worker_with_no_sources_stays_dormant(fresh_db, newspaper_dir,
                                              monkeypatch):
    """The shipped policy lists no sources. The worker must then do nothing,
    gracefully: no build, no edition row (so no failure notice either), no
    health events — and one log line saying why, however often it ticks."""
    worker, seen = _quiet_worker(monkeypatch)

    for _ in range(5):
        worker._tick()

    assert seen["builds"] == []
    assert ed.get_edition_for_date(date.today()) is None
    assert ed.list_editions() == []
    assert NewspaperBriefingProvider().collect() is None
    assert seen["events"] == [] and seen["errors"] == []
    notices = [m for m in seen["logs"] if "no feed sources configured" in m]
    assert len(notices) == 1
    assert str(newspaper_dir / "policy.toml") in notices[0]
    assert worker._waiting_since is None      # never entered the cold-start wait


def test_worker_wakes_when_sources_are_added_to_policy(fresh_db, newspaper_dir,
                                                       monkeypatch):
    """Editing the policy file is the whole workflow: a dormant worker picks
    up sources added later, without re-parsing an unchanged file each tick."""
    from agency.feeds.sources import list_sources
    worker, seen = _quiet_worker(monkeypatch)
    loads = []
    real_load = pol.load_policy
    monkeypatch.setattr(pol, "load_policy",
                        lambda: (loads.append(1), real_load())[1])

    worker._tick()
    worker._tick()
    worker._tick()
    assert seen["builds"] == [] and len(loads) == 1   # unchanged file: one read

    _extend_policy(TEST_SOURCES)
    worker._tick()
    assert len(list_sources()) == 3
    # Sources exist now, so the ordinary cold-start wait takes over (the
    # inventory is still empty) instead of the dormant path.
    assert seen["builds"] == [] and worker._waiting_since is not None

    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute("INSERT INTO feed_items (source_name, guid, fetched_at) "
                     "VALUES ('Example Wire One', 'g-wake', ?)",
                     (datetime.now().isoformat(),))
    worker._tick()
    assert seen["builds"] == [date.today()]


def test_worker_builds_when_every_source_is_paused(fresh_db, newspaper_dir,
                                                   registered_source,
                                                   monkeypatch):
    """Paused is not unconfigured: feeds that are all failing are a problem
    the paper reports (after the bounded wait), never a silent dormancy."""
    from core.database import get_database
    with get_database().get_connection() as conn:
        conn.execute("UPDATE feed_sources SET status = 'paused'")
    worker, seen = _quiet_worker(monkeypatch)
    worker._waiting_since = datetime.now() - timedelta(
        minutes=EditionWorker.COLD_START_GRACE_MINUTES + 1)

    worker._tick()

    assert seen["builds"] == [date.today()]
    assert not any("no feed sources configured" in m for m in seen["logs"])


def test_empty_edition_renders_without_sections_or_stories(fresh_db,
                                                           newspaper_dir,
                                                           monkeypatch):
    """Default policy (no declared sections) and an empty slate: selection,
    the envelope and the skeleton all hold together with nothing in them."""
    built = _build_via_fake_slate(monkeypatch, [], page_one=[])
    assert built.status == "built"
    assert built.selection["total"] == 0
    assert built.selection["page_one"] == [] and built.selection["sections"] == {}

    text = NewspaperBriefingProvider().collect().text
    assert "(nothing survived the pipeline today)" in text
    skel = text[text.index("BEGIN SKELETON"):text.index("END SKELETON")]
    assert skel.count("\n## ") == 1 and "## The World" in skel  # one desk
    assert "Items evaluated: 0" in skel
    assert "The World desk carries the wire" in text


def test_compose_prompt_names_the_policys_default_desk(fresh_db, newspaper_dir,
                                                       monkeypatch):
    """The wire files to whatever the policy calls its default desk."""
    path = pol.ensure_policy_file()
    path.write_text(path.read_text().replace(
        'default_section = "The World"', 'default_section = "Front Desk"'))
    _build_via_fake_slate(monkeypatch, [_slate_item(1, "a story", 0.9)])
    text = NewspaperBriefingProvider().collect().text
    assert "Front Desk desk carries the wire" in text
    assert "## Front Desk" in text


def test_worker_due_logic(monkeypatch):
    monkeypatch.setattr(config, "NEWSPAPER_BUILD_TIME", "05:30", raising=False)
    early = datetime(2026, 8, 6, 4, 0)
    on_time = datetime(2026, 8, 6, 5, 30)
    later = datetime(2026, 8, 6, 9, 0)
    assert not EditionWorker.build_due(early, None)
    assert EditionWorker.build_due(on_time, None)
    assert EditionWorker.build_due(later, None)
    assert not EditionWorker.build_due(later, object())  # today's row exists
