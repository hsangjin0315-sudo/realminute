from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import DictRow, dict_row

from typing import Any

from ..adapter import InvalidInput, NotFound
from ..spec import (
    MAX_DOCUMENT_CHARS,
    MAX_PAST_MINUTES,
    MAX_REFERENCE_DOCUMENTS,
    MAX_SEARCH_LIMIT,
    MAX_SNIPPET_CHARS,
    Document,
    Project,
    ProjectList,
    SearchResult,
)
from ..textsearch import tokenize


_READ_ONLY_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "powerful_role",
        """SELECT EXISTS (
               SELECT 1 FROM pg_roles
               WHERE rolname = current_user
                 AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
           ) AS bad""",
    ),
    (
        "member",
        """SELECT EXISTS (
               SELECT 1 FROM pg_auth_members AS m
               JOIN pg_roles AS r ON r.oid = m.member
               WHERE r.rolname = current_user
           ) AS bad""",
    ),
    (
        "can_write",
        """SELECT EXISTS (
               SELECT 1 FROM pg_class AS c
               JOIN pg_namespace AS n ON n.oid = c.relnamespace
               WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                 AND n.nspname NOT LIKE 'pg_toast%'
                 AND (
                     (c.relkind IN ('r', 'p', 'v', 'm', 'f') AND (
                         has_table_privilege(current_user, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
                         OR has_any_column_privilege(current_user, c.oid, 'INSERT,UPDATE')
                     ))
                     OR (c.relkind = 'S' AND has_sequence_privilege(current_user, c.oid, 'USAGE,UPDATE'))
                 )
           ) AS bad""",
    ),
    (
        "can_create",
        """SELECT (
               has_database_privilege(current_user, current_database(), 'CREATE')
               OR EXISTS (
                   SELECT 1 FROM pg_namespace
                   WHERE nspname NOT IN ('pg_catalog', 'information_schema')
                     AND nspname NOT LIKE 'pg_toast%'
                     AND has_schema_privilege(current_user, oid, 'CREATE')
               )
           ) AS bad""",
    ),
    (
        "owner",
        """SELECT (
               EXISTS (
                   SELECT 1 FROM pg_class AS c
                   JOIN pg_namespace AS n ON n.oid = c.relnamespace
                   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                     AND n.nspname NOT LIKE 'pg_toast%'
                     AND pg_get_userbyid(c.relowner) = current_user
               )
               OR EXISTS (
                   SELECT 1 FROM pg_namespace
                   WHERE nspname NOT IN ('pg_catalog', 'information_schema')
                     AND nspname NOT LIKE 'pg_toast%'
                     AND pg_get_userbyid(nspowner) = current_user
               )
               OR EXISTS (
                   SELECT 1 FROM pg_database
                   WHERE datname = current_database()
                     AND pg_get_userbyid(datdba) = current_user
               )
               OR EXISTS (
                   SELECT 1 FROM pg_proc AS p
                   JOIN pg_namespace AS n ON n.oid = p.pronamespace
                   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                     AND n.nspname NOT LIKE 'pg_toast%'
                     AND pg_get_userbyid(p.proowner) = current_user
               )
           ) AS bad""",
    ),
    (
        "schema_missing",
        """SELECT NOT (
               to_regclass('realminute_connect.projects') IS NOT NULL
               AND COALESCE(has_table_privilege(current_user, to_regclass('realminute_connect.projects'), 'SELECT'), false)
               AND to_regclass('realminute_connect.documents') IS NOT NULL
               AND COALESCE(has_table_privilege(current_user, to_regclass('realminute_connect.documents'), 'SELECT'), false)
           ) AS bad""",
    ),
)


class PostgresAdapter:
    def __init__(self, service: str | None = None, **conninfo: Any) -> None:
        self.service = service
        self._conninfo = dict(conninfo)
        self._active_conn: psycopg.Connection[DictRow] | None = None

    def cancel(self) -> None:
        conn = self._active_conn
        if conn is not None:
            try:
                conn.cancel_safe()
            except Exception:
                pass

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[DictRow]]:
        kwargs: dict[str, Any] = dict(self._conninfo)
        kwargs.setdefault("connect_timeout", 5)
        kwargs["row_factory"] = dict_row
        if self.service is not None:
            kwargs["service"] = self.service
        try:
            with psycopg.connect(**kwargs) as conn:
                conn.read_only = True
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                self._active_conn = conn
                try:
                    yield conn
                finally:
                    if self._active_conn is conn:
                        self._active_conn = None
        except psycopg.Error:
            raise RuntimeError("PostgreSQL read failed; check the connection service and reference schema") from None

    @staticmethod
    def _check_read_only_conn(conn: psycopg.Connection[DictRow]) -> str:
        for kind, sql in _READ_ONLY_CHECKS:
            row = conn.execute(sql).fetchone()
            if row is None or row["bad"] is not False:
                return kind
        return ""

    def check_read_only(self) -> str:
        with self._transaction() as conn:
            return self._check_read_only_conn(conn)

    def _search_conn(
        self, conn: psycopg.Connection[DictRow], query: str, limit: int, project_id: str | None,
    ) -> SearchResult:
        terms = sorted({term.removeprefix("1:") for term in tokenize(query)})
        if project_id is not None:
            self._project(conn, project_id)
        if not terms or limit == 0:
            return {"hits": []}
        rows = conn.execute(
            """SELECT d.id, d.title, left(d.content, %(snippet)s) AS snippet, d.project_id, hits.score
               FROM realminute_connect.documents AS d
               CROSS JOIN LATERAL (
                   SELECT sum(CASE
                       WHEN strpos(lower(d.title), term) > 0 THEN 3
                       WHEN strpos(lower(d.content), term) > 0 THEN 1
                       ELSE 0 END) AS score
                   FROM unnest(%(terms)s::text[]) AS terms(term)
               ) AS hits
               WHERE (%(project_id)s::text IS NULL OR d.project_id = %(project_id)s)
                 AND hits.score > 0
               ORDER BY hits.score DESC, d.id
               LIMIT %(limit)s""",
            {"snippet": MAX_SNIPPET_CHARS, "terms": terms, "project_id": project_id,
             "limit": min(limit, MAX_SEARCH_LIMIT)},
        ).fetchall()
        return {"hits": [{key: value for key, value in row.items() if value is not None} for row in rows]}

    def search_if_read_only(
        self, query: str, limit: int = 8, project_id: str | None = None,
    ) -> tuple[str, SearchResult]:
        if not query.strip() or limit < 0:
            raise InvalidInput("search requires a nonblank query and a nonnegative limit")
        with self._transaction() as conn:
            violation = self._check_read_only_conn(conn)
            if violation:
                return violation, {"hits": []}
            return "", self._search_conn(conn, query, limit, project_id)

    def search(self, query: str, limit: int = 8, project_id: str | None = None) -> SearchResult:
        if not query.strip() or limit < 0:
            raise InvalidInput("search requires a nonblank query and a nonnegative limit")
        with self._transaction() as conn:
            return self._search_conn(conn, query, limit, project_id)

    def get_document(self, id: str) -> Document:
        with self._transaction() as conn:
            row = conn.execute(
                """SELECT id, title, left(content, %s) AS content, document_date
                   FROM realminute_connect.documents WHERE id = %s""",
                (MAX_DOCUMENT_CHARS, id),
            ).fetchone()
        if row is None:
            raise NotFound("unknown document id")
        document: Document = {"id": row["id"], "title": row["title"], "content": row["content"]}
        if row["document_date"] is not None:
            document["date"] = row["document_date"].isoformat()
        return document

    def list_projects(self) -> ProjectList:
        with self._transaction() as conn:
            rows = conn.execute("SELECT id, name FROM realminute_connect.projects ORDER BY id").fetchall()
        return {"projects": [{"id": row["id"], "name": row["name"]} for row in rows]}

    def get_project(self, id: str) -> Project:
        with self._transaction() as conn:
            project = self._project(conn, id)
            references, reference_total = self._project_documents(conn, id, "document", MAX_REFERENCE_DOCUMENTS)
            minutes, minutes_total = self._project_documents(conn, id, "minutes", MAX_PAST_MINUTES)
        return {
            "id": project["id"], "name": project["name"],
            "reference_documents": references, "past_minutes": minutes,
            "reference_documents_total": reference_total, "past_minutes_total": minutes_total,
            "truncated": reference_total > len(references) or minutes_total > len(minutes),
        }

    @staticmethod
    def _project(conn: psycopg.Connection[DictRow], id: str) -> DictRow:
        row = conn.execute("SELECT id, name FROM realminute_connect.projects WHERE id = %s", (id,)).fetchone()
        if row is None:
            raise NotFound("unknown project id")
        return row

    @staticmethod
    def _project_documents(conn: psycopg.Connection[DictRow], project_id: str, kind: str,
                           limit: int) -> tuple[list[str], int]:
        rows = conn.execute(
            """SELECT id, count(*) OVER () AS total
               FROM realminute_connect.documents
               WHERE project_id = %s AND kind = %s
               ORDER BY CASE WHEN kind = 'document' THEN reference_priority END DESC NULLS LAST,
                        CASE WHEN kind = 'minutes' THEN document_date END DESC NULLS LAST, id
               LIMIT %s""",
            (project_id, kind, limit),
        ).fetchall()
        return [row["id"] for row in rows], rows[0]["total"] if rows else 0
