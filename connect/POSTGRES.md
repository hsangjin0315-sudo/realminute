# PostgreSQL 읽기 전용 연결

PostgreSQL 참조 어댑터는 필수 도구 `search`, `get_document`, `list_projects`, `get_project`를 제공합니다. 날짜별 문맥 조회, 용어 조회·학습, 회의록 발행은 지원 범위 밖입니다.

Windows 개인용 앱의 「데이터베이스 연결」도 아래 스키마와 조회 계정을 씁니다. 앱에서는 서비스 파일 없이 주소·포트·데이터베이스 이름·계정·비밀번호를 직접 입력하고, 비밀번호는 Windows 자격 증명 관리자에 보관합니다. 루프백이 아니면 `sslmode=verify-full`이 자동으로 적용되며 사설 인증 기관은 Windows 신뢰 저장소에 먼저 등록해야 합니다. 앱은 관리 권한, 다른 역할의 구성원, 쓰기·생성·소유 권한이 있는 계정을 거절합니다. 아래 서비스 파일과 `realminute-connect` 명령은 MCP 연결용입니다.

저장소 루트에서 `python -m pip install './connect[postgres]'`를 실행합니다. 전용 데이터베이스 `rm_connect`를 만든 다음, 데이터베이스 소유자로 접속해 다음 스키마와 조회 계정을 만듭니다. 어댑터에 공개할 자료만 이 스키마에 넣습니다.

```sql
CREATE SCHEMA realminute_connect;
CREATE TABLE realminute_connect.projects (
	id text PRIMARY KEY CHECK (id ~ '[^[:space:]]'),
	name text NOT NULL CHECK (name ~ '[^[:space:]]')
);
CREATE TABLE realminute_connect.documents (
	id text PRIMARY KEY CHECK (id ~ '[^[:space:]]'),
	project_id text REFERENCES realminute_connect.projects (id),
	title text NOT NULL CHECK (title ~ '[^[:space:]]'),
	content text NOT NULL,
	kind text NOT NULL CHECK (kind IN ('document', 'minutes')),
	document_date date CHECK (document_date BETWEEN DATE '0001-01-01' AND DATE '9999-12-31'),
	reference_priority integer NOT NULL DEFAULT 0
);

CREATE ROLE rm_connect_reader LOGIN;
REVOKE CONNECT, TEMPORARY ON DATABASE rm_connect FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE rm_connect TO rm_connect_reader;
GRANT USAGE ON SCHEMA realminute_connect TO rm_connect_reader;
GRANT SELECT ON realminute_connect.projects, realminute_connect.documents TO rm_connect_reader;
ALTER ROLE rm_connect_reader IN DATABASE rm_connect SET default_transaction_read_only = on;
```

조회 계정에는 객체 소유권이나 쓰기 역할을 부여하지 않습니다. 어댑터도 각 조회를 읽기 전용 트랜잭션으로 실행합니다. 비밀번호 인증을 사용하면 관리자가 조회 계정의 비밀번호를 설정하고, 클라이언트는 [libpq 비밀번호 파일](https://www.postgresql.org/docs/16/libpq-pgpass.html)을 사용합니다. 아래 예시의 호스트·포트·데이터베이스를 실제 접속 값으로 바꿔 [libpq 서비스 파일](https://www.postgresql.org/docs/16/libpq-pgservice.html)에 등록합니다. 원격 연결에는 서버 인증서를 검증하도록 `sslmode=verify-full`을 설정합니다.

```ini
[rm-connect]
host=localhost
port=5432
dbname=rm_connect
user=rm_connect_reader
```

MCP 클라이언트가 다음 명령을 stdio 서버로 실행하도록 설정합니다. 기본 서비스 파일은 `~/.pg_service.conf`입니다. 별도 파일을 쓸 때는 서버 프로세스 환경에 `PGSERVICEFILE`을 지정합니다.

```bash
realminute-connect postgres --service rm-connect
```

검색은 제목과 Markdown 본문에서 대소문자를 무시하고 검색어를 찾습니다. 한글은 두 글자 단위로 검색하며 제목에 일치하면 더 높은 점수를 줍니다. 비교는 조회할 행을 대상으로 수행하므로 작은 참조 데이터베이스에 적합합니다. 프로젝트 상세에서 `document`는 `reference_priority` 내림차순, `minutes`는 `document_date` 내림차순으로 반환합니다. 날짜가 없는 회의록은 뒤에 둡니다.

적합성 검사는 격리된 데이터베이스에서 실행합니다. 소유자 계정으로 합성 프로젝트를 넣고, 프로젝트 이름을 제목이나 본문에 포함한 합성 문서를 연결합니다. 아래 명령은 자식 서버에 검사 전용 서비스 파일을 전달합니다.

```bash
python -m realminute_connect.conformance -- \
	env PGSERVICEFILE=/path/to/test-pg-service.conf \
	realminute-connect postgres --service rm-connect
```
