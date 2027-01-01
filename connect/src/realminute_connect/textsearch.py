"""Small dependency-free BM25 index that works for Korean and English text.

Korean words carry particles ("회의록을", "회의록에서"), so Hangul runs are indexed as
character bigrams; other words are indexed whole, lowercased.

A one-character query ("회", "B") still finds something: documents also index every
Hangul syllable on its own and single letters as words. Those short terms are used only
when the query has nothing longer, so they never reorder results for ordinary queries.
"""
from __future__ import annotations

import math
import re
import threading
from collections import Counter

_WORD = re.compile(r"[0-9A-Za-zÀ-ɏ]+|[가-힣]+")
_HANGUL = re.compile(r"[가-힣]")


_SYLLABLE = "1:"  # prefix for a lone Hangul syllable, kept apart from whole words


def _words(text: str):
    for m in _WORD.finditer(text.lower()):
        yield m.group(0)


def index_tokens(text: str) -> list[str]:
    """Terms a document is indexed under: Hangul bigrams plus each syllable alone,
    other words whole (single letters included)."""
    tokens: list[str] = []
    for word in _words(text):
        if _HANGUL.match(word):
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
            tokens.extend(_SYLLABLE + ch for ch in word)
        else:
            tokens.append(word)
    return tokens


def tokenize(text: str) -> list[str]:
    """Terms a query searches for. One-character terms (digits included) count only
    when the query has no longer term, so "회" finds 회의 while "회 회의록" ranks
    as it always did."""
    long: list[str] = []
    short: list[str] = []
    for word in _words(text):
        if _HANGUL.match(word):
            if len(word) == 1:
                short.append(_SYLLABLE + word)
            else:
                long.extend(word[i:i + 2] for i in range(len(word) - 1))
        elif len(word) > 1:
            long.append(word)
        else:
            short.append(word)
    return long or short


def _length(text: str) -> int:
    """Document length as counted before short terms were indexed (bigrams, a lone
    syllable as one, words of two or more characters, digits), so ordinary queries
    score exactly as they did."""
    n = 0
    for word in _words(text):
        if _HANGUL.match(word):
            n += max(len(word) - 1, 1)
        elif len(word) > 1 or word.isdigit():
            n += 1
    return n


class Bm25Index:
    def __init__(self, k1: float = 1.4, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.docs: dict[str, Counter[str]] = {}
        self.lengths: dict[str, int] = {}
        self.df: Counter[str] = Counter()
        # ponytail: coarse lock; per-shard locks if indexing ever becomes hot
        self._lock = threading.Lock()

    def add(self, doc_id: str, text: str, boost_text: str = "") -> None:
        """Index a document. `boost_text` (e.g. the title) is counted three times."""
        with self._lock:
            if doc_id in self.docs:
                self._remove_locked(doc_id)
            counts = Counter(index_tokens(text))
            for token in index_tokens(boost_text):
                counts[token] += 3
            self.docs[doc_id] = counts
            self.lengths[doc_id] = _length(text) + 3 * _length(boost_text)
            self.df.update(counts.keys())

    def remove(self, doc_id: str) -> None:
        with self._lock:
            self._remove_locked(doc_id)

    def _remove_locked(self, doc_id: str) -> None:
        counts = self.docs.pop(doc_id, None)
        if counts is None:
            return
        self.lengths.pop(doc_id, None)
        self.df.subtract(counts.keys())

    def search(self, query: str, limit: int) -> list[tuple[str, float]]:
        terms = set(tokenize(query))
        with self._lock:
            if not terms or not self.docs:
                return []
            # Snapshot under the lock so a concurrent add/remove cannot
            # change dict sizes mid-iteration; scoring runs lock-free.
            docs = list(self.docs.items())
            lengths = dict(self.lengths)
            df = dict(self.df)
            n = len(docs)
        avg = (sum(lengths.values()) / n) or 1.0
        scores: dict[str, float] = {}
        for term in terms:
            term_df = df.get(term, 0)
            if term_df <= 0:
                continue
            idf = math.log(1 + (n - term_df + 0.5) / (term_df + 0.5))
            for doc_id, counts in docs:
                tf = counts.get(term, 0)
                if not tf:
                    continue
                norm = tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * lengths[doc_id] / avg))
                scores[doc_id] = scores.get(doc_id, 0.0) + idf * norm
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return [(doc_id, round(score, 6)) for doc_id, score in ranked[:limit]]
