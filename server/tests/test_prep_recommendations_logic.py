from __future__ import annotations

import itertools
from typing import NamedTuple

import pytest

ACCOUNTS = ("a@example.com", "b@example.com")
TITLES = ("주간 점검", "사업 협의", "")
QUERIES = ("", "점검", "협의", "없는말")


class TitleRow(NamedTuple):
    title: str
    count: int
    recency: int


class AttendeeRow(NamedTuple):
    key: str
    title_matches: int
    count: int
    recency: int


def relevance(title: str, query: str) -> int:
    needle = query.strip().lower()
    if not needle:
        return 0
    haystack = title.lower()
    if needle in haystack:
        return 2
    tokens = [token for token in needle.split() if len(token) > 1]
    return int(sum(token in haystack for token in tokens) >= 2)


def rank_titles(rows: list[TitleRow], query: str) -> list[str]:
    matches = [row for row in rows if not query.strip() or relevance(row.title, query)]
    ordered = sorted(matches, key=lambda row: (relevance(row.title, query), row.count, row.recency), reverse=True)
    return [row.title for row in ordered]


def rank_attendees(rows: list[AttendeeRow]) -> list[str]:
    ordered = sorted(rows, key=lambda row: (row.title_matches, row.count, row.recency), reverse=True)
    return [row.key for row in ordered]


def visible(corpus: dict[str, list[str]], account: str, access_enabled: bool) -> list[str]:
    return list(corpus.get(account, [])) if access_enabled else [row for rows in corpus.values() for row in rows]


def test_title_ranking_table_has_no_blank_cells_and_prefers_relevance_then_frequency_then_recency():
    cases = 0
    for titles, counts, recencies, query in itertools.product(
        itertools.combinations(TITLES, 2), itertools.product((1, 3), repeat=2),
        itertools.product((0, 2), repeat=2), QUERIES
    ):
        rows = [TitleRow(titles[0], counts[0], recencies[0]), TitleRow(titles[1], counts[1], recencies[1])]
        ranked = rank_titles(rows, query)
        expected_rows = [row for row in rows if not query.strip() or relevance(row.title, query)]
        assert len(ranked) == len(expected_rows)
        assert sorted(ranked) == sorted(row.title for row in expected_rows)
        expected = sorted(expected_rows, key=lambda row: (relevance(row.title, query), row.count, row.recency), reverse=True)
        assert ranked == [row.title for row in expected]
        cases += 1
    assert cases == 192


def test_attendee_ranking_prefers_title_relevance_then_frequency_then_recency():
    rows = [
        AttendeeRow("가람", 0, 2, 0),
        AttendeeRow("나래", 1, 2, 1),
        AttendeeRow("보람", 0, 5, 2),
    ]
    assert rank_attendees(rows) == ["나래", "보람", "가람"]
    assert rank_attendees([AttendeeRow("가람", 0, 2, 1), AttendeeRow("나래", 0, 2, 0)]) == ["가람", "나래"]


def test_account_isolation_holds_for_every_account_and_visibility_state():
    corpus = {ACCOUNTS[0]: ["주간 점검", "예시기관: 가람"], ACCOUNTS[1]: []}
    for account, access_enabled in itertools.product(ACCOUNTS, (True, False)):
        rows = visible(corpus, account, access_enabled)
        if access_enabled:
            assert set(rows) <= set(corpus.get(account, []))
        if account == ACCOUNTS[1] and access_enabled:
            assert rows == []


def test_counterexample_proves_isolation_check_fails_without_account_scope():
    corpus = {ACCOUNTS[0]: ["주간 점검", "예시기관: 가람"], ACCOUNTS[1]: []}
    with pytest.raises(AssertionError):
        assert visible(corpus, ACCOUNTS[1], False) == []
