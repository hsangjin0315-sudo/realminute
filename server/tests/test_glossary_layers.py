from __future__ import annotations

import itertools
import json
import threading
import time

import pytest

from realminute import context
from realminute.context import GlossaryEntry, GlossaryStore, GlossaryVocabularyProvider, Scope

COMPANY, DEPT, ALICE, BOB = "company", "dept:sales", "user:alice", "user:bob"
LAYERS = (COMPANY, DEPT, ALICE, BOB)


def _store(tmp_path, *read, write=COMPANY):
    return GlossaryStore(tmp_path, Scope(read=read or (COMPANY,), write=write))


def _entry(canonical, *misheard, session="s1", status="confirmed", note="", origin="answer", **kw):
    evidence = {"session": session, "version": 1, "origin": origin}
    if note:
        evidence["note"] = note
    return GlossaryEntry(canonical=canonical, kind="용어", misheard=list(misheard),
                         status=status, evidence=evidence, **kw)


def _view(store):
    return {e.canonical: sorted(e.aliases + e.misheard) for e in store.load()}


def _rid(store, canonical, layers=LAYERS):
    (rid,) = [r["rid"] for r in store.records(layers) if r["entry"]["canonical"] == canonical]
    return rid


def _base_bytes(tmp_path):
    return (tmp_path / "glossary.jsonl").read_bytes()


READS = [tuple(l for l, on in zip(LAYERS, mask) if on)
         for mask in itertools.product((True, False), repeat=len(LAYERS))]


@pytest.mark.parametrize("write", (*LAYERS, None))
def test_learned_word_is_visible_only_where_its_layer_is_read(tmp_path, write):
    report = _store(tmp_path, write=write).record([_entry("Zephyr", "제퍼")])
    assert report["added"] == (0 if write is None else 1)
    for read in READS:
        store = GlossaryStore(tmp_path, Scope(read=read))
        provider = GlossaryVocabularyProvider(store)
        shown = write in read
        assert [e.canonical for e in store.load()] == (["Zephyr"] if shown else [])
        assert [e.canonical for e in store.load_strict()] == (["Zephyr"] if shown else [])
        assert provider.lookup_terms() == (["Zephyr"] if shown else [])
        assert [h["variant"] for h in provider.lookup_hints()] == (["제퍼"] if shown else [])
        assert bool(provider.lookup_bridge("제퍼 일정")) <= shown
        assert [r["layer"] for r in store.records(read)] == ([write] if shown else [])


def test_cli_reads_show_the_company_layer_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")
    _store(tmp_path, write=ALICE).record([_entry("Zephyr", "제퍼")])
    for argv in (["list", "--all"], ["terms", "any"], ["hints", "any"]):
        assert context.main(["glossary", *argv]) == 0
    assert "Zephyr" not in capsys.readouterr().out


def test_provider_learning_goes_to_the_log_and_leaves_the_base_file_alone(tmp_path):
    store = _store(tmp_path)
    store.upsert([_entry("Harbor", "하버")], "seed")
    before = _base_bytes(tmp_path)
    report = GlossaryVocabularyProvider(store).learn([_entry("Zephyr", "제퍼")], "learned")
    assert report["added"] == 1
    assert _base_bytes(tmp_path) == before
    assert set(_view(store)) == {"Harbor", "Zephyr"}


def test_base_file_alone_reads_as_before_and_is_not_rewritten(tmp_path):
    lines = [_entry("Harbor", "하버", status="tentative", updated_at="2001-01-01T00:00:00+00:00",
                    source="learned").to_dict(),
             _entry("Orchid", "오키드", source="user").to_dict()]
    raw = "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in lines) + "broken\n"
    (tmp_path / "glossary.jsonl").write_text(raw, encoding="utf-8")
    store = _store(tmp_path)
    provider = GlossaryVocabularyProvider(store)
    assert [e.to_dict() for e in store.load(include_retired=True)] == lines
    provider.lookup_terms(), provider.lookup_hints(), provider.lookup_bridge("하버")
    assert (tmp_path / "glossary.jsonl").read_text(encoding="utf-8") == raw
    assert not (tmp_path / "learned.jsonl").exists()


def test_two_meetings_make_two_lines_and_one_entry(tmp_path):
    store = _store(tmp_path)
    store.record([_entry("Zephyr", "제퍼", session="s1")])
    store.record([_entry("Zephyr", "제피르", session="s2")])
    store.record([_entry("Zephyr", "제피르", session="s2")])
    assert len(store.records([COMPANY])) == 2
    assert _view(store) == {"Zephyr": ["제퍼", "제피르"]}
    first = [r["rid"] for r in store.records([COMPANY]) if r["entry"]["misheard"] == ["제퍼"]][0]
    store.delete_record(first)
    assert _view(store) == {"Zephyr": ["제피르"]}


def test_recording_what_was_deleted_does_not_bring_it_back(tmp_path):
    store = _store(tmp_path)
    store.record([_entry("Zephyr", "제퍼")])
    rid = _rid(store, "Zephyr")
    store.delete_record(rid)
    store.delete_record(rid)
    assert store.record([_entry("Zephyr", "제퍼")])["added"] == 0
    assert store.load() == []
    store.record([_entry("Zephyr", "제퍼", session="s2")])
    assert set(_view(store)) == {"Zephyr"}


def test_two_sessions_of_the_same_human_fix_confirm_only_within_readable_layers(tmp_path):
    for layer, session in ((COMPANY, "s1"), (ALICE, "s2")):
        _store(tmp_path, write=layer).record(
            [_entry("Zephyr", "제퍼", session=session, status="tentative", origin="user_edit")])
    assert [e.status for e in _store(tmp_path, COMPANY).load()] == ["tentative"]
    assert [e.status for e in _store(tmp_path, COMPANY, ALICE).load()] == ["confirmed"]


def test_higher_layer_wins_a_contested_spelling_and_the_note(tmp_path):
    _store(tmp_path, write=COMPANY).record([_entry("Zephyr", "제퍼", note="company note")])
    _store(tmp_path, write=DEPT).record([_entry("Zipper", "제퍼", session="s2")])
    _store(tmp_path, write=ALICE).record(
        [_entry("Zephyr", "제피르", session="s3", note="my note")])
    merged = {e.canonical: e for e in _store(tmp_path, COMPANY, DEPT, ALICE).load()}
    assert "제퍼" not in merged["Zephyr"].misheard
    assert merged["Zipper"].misheard == ["제퍼"]
    assert merged["Zephyr"].misheard == ["제피르"]
    assert merged["Zephyr"].evidence["note"] == "my note"
    assert {e.status for e in merged.values()} == {"confirmed"}
    assert _view(_store(tmp_path, COMPANY)) == {"Zephyr": ["제퍼"]}


def test_old_unconfirmed_lines_still_retire_and_use_keeps_them(tmp_path):
    store = _store(tmp_path)
    store.record([_entry("Zephyr", "제퍼", status="tentative")])
    path = tmp_path / "learned.jsonl"
    line = json.loads(path.read_text(encoding="utf-8"))
    line["entry"]["updated_at"] = "2001-01-01T00:00:00+00:00"
    path.write_text(json.dumps(line, ensure_ascii=False) + "\n", encoding="utf-8")
    assert store.load() == []
    store.touch_used([line_entry.id for line_entry in store.load(include_retired=True)])
    assert set(_view(store)) == {"Zephyr"}


def test_edit_and_move_keep_every_earlier_value(tmp_path):
    store = _store(tmp_path, write=ALICE)
    store.record([_entry("Zephyr", "제퍼")])
    rid = _rid(store, "Zephyr")
    fixed = _entry("Zephyr2", "제퍼")
    assert store.change_record(rid, entry=fixed)
    assert store.change_record(rid, entry=fixed)
    assert store.change_record(rid, layer=COMPANY)
    (record,) = store.records(LAYERS)
    assert record["layer"] == COMPANY
    assert [(h["layer"], h["entry"]["canonical"]) for h in record["history"]] == [
        (ALICE, "Zephyr"), (ALICE, "Zephyr2")]
    assert set(_view(_store(tmp_path))) == {"Zephyr2"}
    assert store.change_record("missing", layer=COMPANY) is False


@pytest.mark.parametrize("layer", ("", "dept:", "user:", "team:x"))
def test_unknown_layer_is_refused(tmp_path, layer):
    store = _store(tmp_path)
    store.record([_entry("Zephyr")])
    with pytest.raises(ValueError):
        store.change_record(_rid(store, "Zephyr"), layer=layer)


def test_moving_a_base_entry_leaves_it_in_one_place_and_seeding_cannot_restore_it(tmp_path):
    store = _store(tmp_path)
    seed = GlossaryEntry(canonical="Harbor", kind="용어", aliases=["HB"], misheard=["하버"])
    store.upsert([seed, _entry("Orchid")], "seed")
    store.change_record(_rid(store, "Harbor"), layer=ALICE)
    store.upsert([seed], "seed")
    store.upsert([seed], "user")
    assert set(_view(store)) == {"Orchid"}
    assert _view(_store(tmp_path, ALICE)) == {"Harbor": ["HB", "하버"]}


def test_deleted_base_entry_stays_deleted_until_added_by_hand(tmp_path):
    store = _store(tmp_path)
    store.upsert([_entry("Harbor", "하버")], "seed")
    rid = _rid(store, "Harbor")
    store.delete_record(rid)
    store.delete_record(rid)
    for source in ("seed", "user", "learned"):
        store.upsert([_entry("Harbor", "하버")], source)
    store.write_seed_state("fp", "fake")
    store.write_user_glossary_state("fp", "path")
    store.upsert([_entry("Harbor", "하버")], "seed")
    assert store.load(include_retired=True) == []
    store.upsert([_entry("Harbor", "하버")], "manual")
    assert set(_view(store)) == {"Harbor"}


@pytest.mark.parametrize("act", (
    lambda store, rid: store.delete_record(rid),
    lambda store, rid: store.change_record(rid, layer=ALICE),
))
def test_recollecting_the_same_meeting_cannot_restore_a_base_entry(tmp_path, act):
    store = _store(tmp_path)
    store.upsert([_entry("Harbor", "하버", session="old")], "learned")
    act(store, _rid(store, "Harbor"))
    store.record([_entry("Harbor", "하버", session="old")])
    assert store.load() == []
    store.record([_entry("Harbor", "하버", session="new")])
    assert set(_view(store)) == {"Harbor"}


def test_a_learned_line_does_not_fold_separate_base_entries(tmp_path):
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="Harbor", kind="용어", misheard=["하버"])], "seed")
    store.upsert([GlossaryEntry(canonical="Bay", kind="용어")], "seed")
    path = tmp_path / "glossary.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace(
        '"aliases": []', '"aliases": ["Harbor"]', 1), encoding="utf-8")
    before = {e.canonical: e.to_dict() for e in store.load()}
    store.record([_entry("Zephyr", "제퍼")])
    after = {e.canonical: e.to_dict() for e in store.load()}
    assert {name: after[name] for name in before} == before


def test_broken_learned_lines_survive_every_write(tmp_path):
    path = tmp_path / "learned.jsonl"
    path.write_bytes(b'{"rid": 1}\n\xff not json\n')
    store = _store(tmp_path)
    store.record([_entry("Zephyr", "제퍼")])
    rid = _rid(store, "Zephyr")
    store.change_record(rid, layer=ALICE)
    store.rescope(lambda session: BOB)
    store.delete_record(rid)
    assert path.read_bytes() == b'{"rid": 1}\n\xff not json\n'


def test_concurrent_records_lose_nothing(tmp_path):
    threads = [threading.Thread(target=_store(tmp_path).record,
                                args=([_entry(f"Word{i}", session=f"s{i}")],))
               for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(_store(tmp_path).load()) == 12


def test_unreadable_log_blocks_writes_and_hides_nothing_from_the_base(tmp_path):
    store = _store(tmp_path)
    store.upsert([_entry("Harbor")], "seed")
    (tmp_path / "learned.jsonl").mkdir()
    assert set(_view(store)) == {"Harbor"}
    with pytest.raises(OSError):
        store.load_strict()
    for write in (lambda: store.record([_entry("Zephyr")]),
                  lambda: store.change_record(_rid(store, "Harbor"), layer=ALICE),
                  lambda: store.delete_record("x")):
        with pytest.raises(OSError):
            write()
    assert [e.canonical for e in store.load_base()] == ["Harbor"]


EVENTS = {
    "record": lambda s: s.record([_entry("Added", "에디드", session="s9")]),
    "edit_line": lambda s: s.change_record(_rid(s, "Zephyr"), entry=_entry("Zephyr", "제피르")),
    "move_line": lambda s: s.change_record(_rid(s, "Zephyr"), layer=ALICE),
    "edit_base": lambda s: [s.change_record(r["rid"], entry=_entry("Harbor", "하바"))
                            for r in s.records(LAYERS) if r["base"]],
    "move_base": lambda s: [s.change_record(r["rid"], layer=ALICE)
                            for r in s.records(LAYERS) if r["base"]],
    "delete_line": lambda s: [s.delete_record(r["rid"]) for r in s.records(LAYERS)
                              if r["entry"]["canonical"] == "Zephyr"],
    "delete_base": lambda s: [s.delete_record(r["rid"]) for r in s.records(LAYERS) if r["base"]],
    "rescope": lambda s: s.rescope(lambda session: ALICE),
}
DELETES = {"delete_line": "Zephyr", "delete_base": "Harbor"}


def _seeded(tmp_path):
    store = GlossaryStore(tmp_path, Scope(read=LAYERS))
    store.upsert([_entry("Harbor", "하버", session="s0")], "seed")
    store.record([_entry("Zephyr", "제퍼")])
    return store


def _state(store):
    return sorted((r["layer"], r["entry"]["canonical"], tuple(r["entry"]["misheard"]), r["base"])
                  for r in store.records(LAYERS))


@pytest.mark.parametrize("name,fail_at", itertools.product(EVENTS, (1, 2, 3)))
def test_interrupted_write_loses_nothing_and_rerun_finishes(tmp_path, monkeypatch, name, fail_at):
    clean = _seeded(tmp_path / "clean")
    EVENTS[name](clean)
    store = _seeded(tmp_path / "broken")
    real, calls = context.atomic_write_bytes, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == fail_at:
            raise OSError("disk full")
        real(*args, **kwargs)

    monkeypatch.setattr(context, "atomic_write_bytes", flaky)
    try:
        EVENTS[name](store)
    except OSError:
        pass
    monkeypatch.setattr(context, "atomic_write_bytes", real)
    left = {r["entry"]["canonical"] for r in store.records(LAYERS)}
    assert left >= {"Harbor", "Zephyr"} - {DELETES.get(name)}
    EVENTS[name](store)
    assert _state(store) == _state(clean)
    EVENTS[name](store)
    assert _state(store) == _state(clean)


@pytest.mark.parametrize("fail_at", (1, 2))
def test_interrupted_delete_of_a_line_cannot_be_recollected(tmp_path, monkeypatch, fail_at):
    store = _store(tmp_path)
    store.record([_entry("Zephyr", "제퍼")])
    rid = _rid(store, "Zephyr")
    real, calls = context.atomic_write_bytes, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == fail_at:
            raise OSError("disk full")
        real(*args, **kwargs)

    monkeypatch.setattr(context, "atomic_write_bytes", flaky)
    with pytest.raises(OSError):
        store.delete_record(rid)
    monkeypatch.setattr(context, "atomic_write_bytes", real)
    store.delete_record(rid)
    store.record([_entry("Zephyr", "제퍼")])
    assert store.load() == []


@pytest.mark.parametrize("first", ("_load_complete", "_read_learned"))
def test_a_read_during_a_move_never_misses_the_entry(tmp_path, monkeypatch, first):
    writer = _store(tmp_path, COMPANY, ALICE)
    writer.upsert([_entry("Harbor", "하버")], "seed")
    reader = _store(tmp_path, COMPANY, ALICE)
    real, moved = getattr(reader, first), []

    def then_move(*args, **kwargs):
        result = real(*args, **kwargs)
        if not moved:
            moved.append(True)
            writer.change_record(_rid(writer, "Harbor"), layer=ALICE)
        return result

    monkeypatch.setattr(reader, first, then_move)
    assert [e.canonical for e in reader.load()] == ["Harbor"]


def test_lines_learned_without_login_are_hidden_until_rescoped(tmp_path):
    store = GlossaryStore(tmp_path, Scope(read=LAYERS))
    store.record([_entry("Private", session="p"), _entry("Shared", session="s"),
                  _entry("Unknown", session="u")])
    store.record([_entry("Raised", session="r")])
    store.change_record(_rid(store, "Raised"), layer=COMPANY)
    (tmp_path / "scoped").touch()
    assert set(_view(store)) == {"Raised"}
    assert {r["entry"]["canonical"] for r in store.records(LAYERS)} == {"Raised"}

    layer_of = {"p": ALICE, "s": COMPANY, "u": None, "r": ALICE}.get
    assert store.rescope(layer_of) == 2
    assert store.rescope(layer_of) == 0
    assert set(_view(_store(tmp_path, COMPANY))) == {"Raised", "Shared"}
    assert set(_view(_store(tmp_path, ALICE))) == {"Private"}

    store.record([_entry("Later")])
    assert "unscoped" not in (tmp_path / "learned.jsonl").read_text(
        encoding="utf-8").splitlines()[-1]
    (tmp_path / "scoped").unlink()
    assert "Unknown" in _view(_store(tmp_path, COMPANY))


@pytest.mark.parametrize("private", (ALICE, DEPT))
def test_history_shows_only_values_from_the_requested_layers(tmp_path, private):
    store = _store(tmp_path, write=private)
    store.record([_entry("Zephyr", "제퍼", note="PRIVATE-NOTE")])
    rid = _rid(store, "Zephyr")
    store.change_record(rid, entry=_entry("Zephyr", "제퍼"))
    store.change_record(rid, layer=COMPANY)
    store.change_record(rid, entry=_entry("Zephyr", "제피르"))
    (record,) = store.records((COMPANY,))
    assert [h["layer"] for h in record["history"]] == [COMPANY]
    assert "PRIVATE-NOTE" not in json.dumps(record, ensure_ascii=False)
    (record,) = store.records((COMPANY, private))
    assert "PRIVATE-NOTE" in json.dumps(record, ensure_ascii=False)


def test_history_from_before_login_belongs_to_the_judged_layer(tmp_path):
    store = GlossaryStore(tmp_path, Scope(read=LAYERS))
    store.record([_entry("Zephyr", "제퍼", note="PRIVATE-NOTE")])
    rid = _rid(store, "Zephyr")
    store.change_record(rid, entry=_entry("Zephyr", "제퍼"))
    (tmp_path / "scoped").touch()
    store.rescope(lambda session: ALICE)
    store.change_record(rid, layer=COMPANY)
    (record,) = store.records((COMPANY,))
    assert "PRIVATE-NOTE" not in json.dumps(record, ensure_ascii=False)


def _load_seconds(folder, count):
    folder.mkdir()
    (folder / "learned.jsonl").write_text("".join(
        json.dumps({"rid": str(i), "layer": COMPANY,
                    "entry": _entry(f"Word{i}", f"heard{i}", session=f"s{i}").to_dict()}) + "\n"
        for i in range(count)), encoding="utf-8")
    store = _store(folder)
    best = float("inf")
    for _ in range(3):
        start = time.process_time()
        assert len(store.load()) == count
        best = min(best, time.process_time() - start)
    return best


def test_read_time_grows_with_the_number_of_lines_not_its_square(tmp_path):
    small = _load_seconds(tmp_path / "small", 500)
    large = _load_seconds(tmp_path / "large", 4000)
    assert large / small < 20, (small, large)


def test_an_alias_added_by_a_merge_is_matched_by_the_next_line(tmp_path):
    store = _store(tmp_path)
    store.record([_entry("Zephyr", session="s1")])
    store.record([_entry("Zephyr", session="s2", aliases=["ZF"])])
    store.record([_entry("ZF", "제프", session="s3")])
    assert len(store.load()) == 1
