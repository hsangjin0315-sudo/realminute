"""Meaning search for a folder adapter: a llama-server client and a rebuildable vector index.

The index holds document ids, content hashes, chunk offsets and vectors, never document text. A vector
counts only while its hash matches the current document, so changed or deleted text cannot be ranked.
The caller owns llama-server (start, stop, key) and decides when `update` runs.

Until one `update` pass has finished, `rank` answers nothing. After that, documents without a current
vector (new, changed, rejected by the model) are placed where the word search ranks them.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from array import array
from collections.abc import Callable
from contextlib import closing
from operator import mul
from pathlib import Path

WINDOW, OVERLAP = 400, 64  # tokens of body per chunk
INDEX_NAME = "index.sqlite"
ENDPOINT_NAME = "endpoint.json"
QUERY_PROMPT = "Instruct: Retrieve relevant documents for the given query\nQuery: {}"
_TITLE_CHARS, _QUERY_CHARS, _BATCH = 200, 1000, 8
_RUN = re.compile(r"[A-Za-z0-9]+(?:[-_.,][A-Za-z0-9]+)*")
_dot = getattr(math, "sumprod", None) or (lambda a, b: sum(map(mul, a, b)))  # sumprod: 3.12+


class Unavailable(Exception):
    """Meaning search cannot answer now. The message never carries query or document text."""


class Rejected(Unavailable):
    """The server is up and refused this input."""

    def __init__(self, message: str, *, for_good: bool) -> None:
        super().__init__(message)
        self.for_good = for_good  # the same input will be refused again


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_endpoint(folder: str | Path) -> tuple[str, str]:
    """(url, key) the app wrote for the llama-server it runs."""
    saved = json.loads((Path(folder) / ENDPOINT_NAME).read_text(encoding="utf-8"))
    return saved["url"], saved["key"]


class LlamaServer:
    """A llama-server already running on this computer. Nothing is sent anywhere else."""

    def __init__(self, endpoint: Callable[[], tuple[str, str]], *, model: str = "Qwen3-Embedding-0.6B-Q8_0",
                 query_timeout: float = 2, index_timeout: float = 600) -> None:
        """`endpoint()` returns (url, key) and is asked before every request, so a restarted server is found."""
        self.endpoint = endpoint
        self.model = model
        self._query_timeout, self._index_timeout = query_timeout, index_timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def _address(self) -> tuple[str, str]:
        try:
            url, key = self.endpoint()
            parts = urllib.parse.urlsplit(url)
            port = parts.port
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise Unavailable("llama-server address is not known") from None
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.username is not None or not port or not key:
            raise Unavailable("llama-server needs an http://127.0.0.1:<port> address and a key")
        return f"http://127.0.0.1:{port}", key

    def _post(self, route: str, body: dict, timeout: float) -> dict:
        url, key = self._address()
        request = urllib.request.Request(
            url + route, json.dumps(body).encode("utf-8"),
            {"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            message = f"llama-server {route} failed: HTTP {exc.code}"
            if exc.code in (400, 413, 422, 500):
                raise Rejected(message, for_good=exc.code != 500) from None
            raise Unavailable(message) from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise Unavailable(f"llama-server {route} failed: {type(exc).__name__}") from None

    def pieces(self, text: str) -> list[bytes]:
        reply = self._post("/tokenize", {"content": text, "add_special": False, "parse_special": False,
                                         "with_pieces": True}, self._index_timeout)
        try:
            return [p.encode("utf-8") if isinstance(p, str) else bytes(p)
                    for p in (token["piece"] for token in reply["tokens"])]
        except (KeyError, TypeError, ValueError):
            raise Unavailable("llama-server /tokenize reply is not understood") from None

    def embed(self, texts: list[str], *, query: bool = False) -> list[array]:
        reply = self._post("/v1/embeddings", {"input": texts},
                           self._query_timeout if query else self._index_timeout)
        try:
            rows = sorted(reply["data"], key=lambda row: row["index"])
            vectors = []
            for row in rows:
                norm = math.sqrt(sum(x * x for x in row["embedding"]))
                vectors.append(array("f", (x / norm for x in row["embedding"])))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            raise Unavailable("llama-server embedding reply is not understood") from None
        if len(vectors) != len(texts):
            raise Unavailable("llama-server returned the wrong number of embeddings")
        return vectors


def chunk_spans(text: str, pieces: list[bytes]) -> list[tuple[int, int]]:
    """Character ranges of overlapping token windows. A cut inside a character moves back to its start."""
    data = text.encode("utf-8")
    ends = None  # stays None when the tokenizer rewrote the text: windows then count characters
    if b"".join(pieces) == data:
        ends = [0]
        for piece in pieces:
            ends.append(ends[-1] + len(piece))
    count = len(text) if ends is None else len(ends) - 1

    def at(index: int) -> int:
        if ends is None:
            return index
        cut = ends[index]
        while cut < len(data) and data[cut] & 0xC0 == 0x80:
            cut -= 1
        return len(data[:cut].decode("utf-8"))

    spans = []
    for start in range(0, max(count, 1), WINDOW - OVERLAP):
        stop = min(start + WINDOW, count)
        spans.append((at(start), at(stop)))
        if stop >= count:
            break
    return spans


def codes(query: str) -> list[str]:
    """Codes and numbers typed in the query: letters with digits, joined by - or _, or 3+ digits."""
    found = []
    for run in _RUN.findall(query):
        digits = run.replace(",", "").replace(".", "")
        if ((re.search("[A-Za-z]", run) and re.search(r"\d", run)) or "-" in run or "_" in run
                or (digits.isdigit() and len(digits) >= 3)):
            found.append(run)
    return found


def _contains(text: str, code: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(code)}(?![A-Za-z0-9])", text, re.I) is not None


class SemanticIndex:
    """Vectors of one folder, kept in `directory`. `texts` arguments map document id to (title, text)."""

    def __init__(self, directory: str | Path, server: LlamaServer) -> None:
        self.directory = Path(directory).absolute()
        self.server = server

    @property
    def path(self) -> Path:
        return self.directory / INDEX_NAME

    def _digest(self, title: str, text: str) -> str:
        parts = (self.server.model, str(WINDOW), str(OVERLAP), title, text)
        return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()

    def _layout(self) -> str:
        return f"{self.server.model}|{WINDOW}|{OVERLAP}"

    def _check_location(self) -> None:
        if _is_redirected(self.directory) or self.path.is_symlink():
            raise Unavailable("the index location is a link")

    def query_vector(self, query: str) -> array:
        return self.server.embed([QUERY_PROMPT.format(query[:_QUERY_CHARS])], query=True)[0]

    def rank(self, vector: array, query: str, texts: dict[str, tuple[str, str]],
             words: list[str]) -> tuple[list[tuple[str, float, tuple[int, int] | None]], bool] | None:
        """(documents as (id, score, best chunk), whether some still wait to be indexed), or None before
        the first pass has finished. `words` is the word search's ranking. Documents holding a code from
        the query come first."""
        self._check_location()
        current = {doc_id: self._digest(*value) for doc_id, value in texts.items()}
        best: dict[str, tuple[float, tuple[int, int]]] = {}
        try:
            # shortcut: reads every vector per query; keep them in memory past some tens of thousands of chunks
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                if db.execute("SELECT value FROM meta WHERE key = 'built'").fetchone() != (self._layout(),):
                    return None
                stored = dict(db.execute("SELECT id, sha FROM docs"))
                for doc_id, start, stop, blob in db.execute("SELECT id, start, stop, vec FROM chunks"):
                    if doc_id not in current or current[doc_id] != stored.get(doc_id):
                        continue
                    other = array("f", blob)
                    if len(other) != len(vector):
                        continue
                    score = _dot(vector, other)
                    if doc_id not in best or score > best[doc_id][0]:
                        best[doc_id] = (score, (start, stop))
        except (sqlite3.Error, ValueError, TypeError) as exc:
            if not os.path.lexists(self.path):
                return None
            raise Unavailable(f"the index cannot be read: {type(exc).__name__}") from None
        order = sorted(best, key=lambda doc_id: (-best[doc_id][0], doc_id))
        for place, doc_id in enumerate(words):
            if doc_id in current and doc_id not in best:
                order.insert(min(place, len(order)), doc_id)
        wanted = codes(query)
        literal = {doc_id for doc_id in order
                   if any(_contains("\n".join(texts[doc_id]), code) for code in wanted)}
        order.sort(key=lambda doc_id: doc_id not in literal)
        ranked = [(doc_id, float(len(order) - place),
                   best[doc_id][1] if doc_id in best and doc_id not in literal else None)
                  for place, doc_id in enumerate(order)]
        return ranked, any(stored.get(doc_id) != digest for doc_id, digest in current.items())

    def _open(self) -> sqlite3.Connection:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._check_location()
        for retry in (False, True):
            db = sqlite3.connect(self.path, timeout=30)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS docs (id TEXT PRIMARY KEY, sha TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS chunks "
                           "(id TEXT NOT NULL, start INTEGER, stop INTEGER, vec BLOB NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS chunks_id ON chunks (id)")
                db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                return db
            except sqlite3.OperationalError:  # busy or unwritable, not damaged
                db.close()
                raise
            except sqlite3.DatabaseError:
                db.close()
                if retry:
                    raise
                self.path.unlink()

    def update(self, texts: dict[str, tuple[str, str]], removable: Callable[[str], bool],
               should_stop: Callable[[], bool] = lambda: False) -> dict:
        """Embed new and changed documents, one transaction each. `removable(id)` says an indexed id
        that is not in `texts` is really gone. `should_stop` is asked before each batch. A refused
        document is counted in `failed` and the pass goes on; a server that fails raises `Unavailable`."""
        done = {"indexed": 0, "removed": 0, "failed": 0, "stopped": False}
        try:
            with closing(self._open()) as db:
                stored = dict(db.execute("SELECT id, sha FROM docs"))
                for doc_id in sorted(set(stored) - set(texts)):
                    if removable(doc_id):
                        with db:
                            _forget(db, doc_id)
                        done["removed"] += 1
                for doc_id, (title, text) in texts.items():
                    digest = self._digest(title, text)
                    if stored.get(doc_id) == digest:
                        continue
                    try:
                        rows = self._chunks(title, text, should_stop)
                    except Rejected as exc:
                        done["failed"] += 1
                        if not exc.for_good:
                            continue
                        rows = []  # remembered without vectors: word search finds it until it changes
                    else:
                        if rows is None:
                            done["stopped"] = True
                            return done
                        done["indexed"] += 1
                    with db:
                        _forget(db, doc_id)
                        db.execute("INSERT INTO docs VALUES (?, ?)", (doc_id, digest))
                        db.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?)", [(doc_id, *row) for row in rows])
                # a pass in which nothing could be embedded has not built an index
                if not texts or db.execute("SELECT 1 FROM chunks LIMIT 1").fetchone():
                    with db:
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('built', ?)", (self._layout(),))
        except (sqlite3.Error, OSError) as exc:
            raise Unavailable(f"the index cannot be written: {type(exc).__name__}") from None
        return done

    def _chunks(self, title: str, text: str,
                should_stop: Callable[[], bool]) -> list[tuple[int, int, bytes]] | None:
        if should_stop():
            return None
        spans = chunk_spans(text, self.server.pieces(text))
        rows = []
        for at in range(0, len(spans), _BATCH):
            if should_stop():
                return None
            batch = spans[at:at + _BATCH]
            vectors = self.server.embed([f"{title[:_TITLE_CHARS]}\n{text[start:stop]}" for start, stop in batch])
            rows += [(start, stop, v.tobytes()) for (start, stop), v in zip(batch, vectors)]
        return rows

    def delete(self) -> None:
        """Remove the index files."""
        if _is_redirected(self.directory):
            raise Unavailable("the index location is a link")
        for name in (INDEX_NAME, f"{INDEX_NAME}-journal"):
            (self.directory / name).unlink(missing_ok=True)
        try:
            self.directory.rmdir()
        except OSError:
            pass


def _is_redirected(directory: Path) -> bool:
    """True when the directory itself is a symlink or a Windows junction."""
    if not os.path.lexists(directory):
        return False
    expected = os.path.join(os.path.realpath(directory.parent), directory.name)
    return os.path.normcase(os.path.realpath(directory)) != os.path.normcase(expected)


def _forget(db: sqlite3.Connection, doc_id: str) -> None:
    db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
    db.execute("DELETE FROM chunks WHERE id = ?", (doc_id,))
