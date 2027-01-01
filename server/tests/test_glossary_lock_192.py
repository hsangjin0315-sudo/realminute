"""#192: 단어집 파일 쓰기는 직렬화된다 — 동시에 써도 항목이 사라지지 않는다."""
from __future__ import annotations

import threading


def _store_at(root, name="gloss"):
    from realminute.context import GlossaryStore
    from pathlib import Path

    store_dir = Path(root) / name
    store_dir.mkdir(parents=True, exist_ok=True)
    return GlossaryStore(store_dir)


def test_concurrent_upserts_keep_all_entries(tmp_path):
    from realminute.context import GlossaryEntry

    _store_at(tmp_path).upsert(
        [GlossaryEntry(canonical="Base", kind="용어")], "seed")
    count = 12
    barrier = threading.Barrier(count)
    errors = []

    def writer(i):
        try:
            store = _store_at(tmp_path)
            barrier.wait(timeout=30)
            store.upsert(
                [GlossaryEntry(canonical=f"Writer{i:02d}", kind="용어")],
                "learned")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors
    names = {e.canonical for e in _store_at(tmp_path).load(include_retired=True)}
    assert "Base" in names
    for i in range(count):
        assert f"Writer{i:02d}" in names
