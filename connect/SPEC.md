# RealMinute 커넥터 규격 v1.0

RealMinute은 MCP 도구로 프로젝트, 참고 문서, 과거 회의록과 용어를 조회합니다. 커넥터는 지원하는 경우 용어와 완성된 회의록을 원본 시스템에 저장할 수 있습니다. 이 규격은 기존 커넥터의 도구 이름, 인자와 응답 키를 사용합니다.

## MCP 연결

- stdio MCP 서버를 실행하고 `initialize` 이후 `tools/list`로 기능을 확인합니다. 아래 필수 도구 4개를 모두 노출합니다. 선택 도구는 지원하는 항목만 노출합니다.
- 성공한 `tools/call`의 결과는 JSON 객체입니다. MCP `structuredContent`를 사용합니다. 기존 형식인 단일 `result` 키에 감싼 객체와 텍스트 블록으로 반환한 JSON 객체도 적합성 검사가 읽을 수 있습니다.
- 문서와 프로젝트 ID는 어댑터가 정하는 비어 있지 않은 문자열입니다. 클라이언트는 ID를 그대로 전달합니다. 검색, 날짜 조회, 프로젝트 상세, 발행이 반환하는 문서 ID는 `get_document`에 전달할 수 있어야 합니다. `list_projects`의 프로젝트 ID는 `get_project`에 전달할 수 있어야 합니다.
- 아래 명시한 필드 중 `?`가 붙은 필드는 생략할 수 있습니다. 클라이언트는 모르는 응답 필드를 무시합니다. 선택 입력에 기본값이 `null`인 경우 인자를 생략하거나 `null`을 보낼 수 있습니다.
- 날짜는 실제 달력의 `YYYY-MM-DD` 문자열입니다. 문자열 길이 한도는 유니코드 코드 포인트 기준입니다. `limit`은 0 이상의 JSON 정수입니다.

## 필수 도구

| 도구와 입력 | 성공 응답 | 동작 |
| --- | --- | --- |
| `search(query, limit=8, project_id=null, per_group=null)` | `{hits: SearchHit[], warning?: string}` | 공백이 아닌 검색어를 받습니다. 프로젝트 ID를 지정하면 해당 프로젝트의 문서로 제한합니다. 결과 수는 `min(limit, 50)` 이하입니다. 일치하는 문서가 없거나 `limit=0`이면 빈 배열을 반환합니다. `per_group`은 선택 기능입니다. 지원하는 서버만 입력 스키마에 알리며, 1 이상의 정수를 받으면 같은 `group`(없는 결과끼리는 한 묶음)에서 최대 그 수만 점수순으로 반환합니다. 전체 상한은 그대로입니다. `warning`은 전부 또는 일부를 더 낮은 방식의 검색으로 답했을 때의 부호이며 `indexing`(색인 중)과 `semantic_unavailable`(뜻 검색을 쓸 수 없음) 둘뿐입니다. 사람에게 보일 문장은 받는 쪽이 정합니다. |
| `get_document(id)` | `Document` | 지정한 ID의 문서입니다. 본문은 Markdown 문자열이며 최대 200,000자입니다. |
| `list_projects()` | `{projects: ProjectRef[]}` | 접근 가능한 프로젝트를 조회합니다. 프로젝트가 없으면 빈 배열을 반환합니다. |
| `get_project(id)` | `Project` | 지정한 ID의 프로젝트입니다. 참고 문서는 중요도순으로 최대 21개, 과거 회의록은 최신순으로 최대 10개를 반환합니다. 해당 문서가 없으면 배열을 비워 둡니다. |

| 응답 객체 | 필드 |
| --- | --- |
| `SearchHit` | `id: string`, `title: string`, `snippet: string`, `score: number`, `source?: string`, `project_id?: string`, `group?: string` |
| `Document` | `id: string`, `title: string`, `content: string`, `source?: string`, `date?: string`, `metadata?: object` |
| `ProjectRef` | `id: string`, `name: string`, `status?: string` |
| `Project` | `id: string`, `name: string`, `summary?: string`, `reference_documents: string[]`, `past_minutes: string[]`, `reference_documents_total?: integer`, `past_minutes_total?: integer`, `truncated?: boolean` |

- 검색 제목, 문서 제목과 프로젝트 이름은 비어 있지 않아야 합니다. 검색 스니펫은 최대 500자입니다. 점수는 유한한 숫자이며 내림차순으로 반환합니다. 원본이 그대로라면 같은 요청의 결과 순서를 유지합니다. 점수 척도는 어댑터가 정합니다.
- 프로젝트 목록 안에서 프로젝트 ID는 중복되지 않습니다. 프로젝트 상세의 ID와 이름은 목록의 같은 프로젝트와 일치합니다. 알려진 날짜를 기준으로 과거 회의록을 최신순으로 정렬합니다.
- 프로젝트 상세의 `*_total`을 제공할 때는 한도를 적용하기 전의 개수를 반환합니다. `truncated`를 제공할 때는 어느 한 목록이라도 한도 때문에 잘렸으면 `true`입니다.

## 선택 도구

| 도구와 입력 | 성공 응답 | 동작 |
| --- | --- | --- |
| `find_context_by_date(date, kind=null)` | `{documents: ContextDocument[]}` | 날짜가 속한 월요일부터 일요일까지의 문서를 조회합니다. `kind`를 지정하면 해당 종류만 조회합니다. `document`, `minutes`, `weekly-plan`을 공통 값으로 사용합니다. 어댑터가 종류를 더 제공할 수 있습니다. |
| `vocabulary(project_id=null, limit=500, include_misheard=false)` | `{entries: VocabularyEntry[]}` | 결과 수는 `limit` 이하입니다. 프로젝트를 지정하면 해당 프로젝트 용어와 프로젝트에 속하지 않는 공통 용어를 조회합니다. `include_misheard=false`이면 `misheard`를 생략하거나 빈 배열로 반환합니다. |
| `vocabulary_learn(entries, source="learned")` | `{accepted: integer, rejected: {canonical: string, reason: string}[]}` | 유효한 항목을 추가하거나 갱신합니다. `accepted`는 처리된 항목 수입니다. 알 수 없는 `kind`나 빈 표준 표기 같은 항목별 오류는 `rejected`에 담습니다. 같은 요청의 유효한 항목은 계속 처리합니다. 기본 출처 값은 `learned`입니다. |
| `publish_minutes(title, content, date, project_id=null, metadata=null)` | `{id: string}` | 비어 있지 않은 제목과 Markdown 본문을 받아 회의록을 발행합니다. 성공 직후 반환한 ID로 본문을 읽을 수 있고, 문서가 검색에 포함됩니다. 프로젝트 ID를 지정하면 해당 프로젝트에 연결합니다. |

| 응답 객체 | 필드 |
| --- | --- |
| `ContextDocument` | `id: string`, `title: string`, `date: string`, `kind?: string` |
| `VocabularyEntry` | `canonical: string`, `kind: string`, `aliases?: string[]`, `misheard?: string[]`, `project_ids?: string[]` |

- `canonical`은 비어 있지 않은 표준 표기입니다. `aliases`는 다른 올바른 표기, `misheard`는 알려진 전사 오류입니다. `kind`의 공통 값은 `person`, `organization`, `project`, `place`, `term`입니다. 학습 도구는 입력에서 각각 `인물`, `기관`, `사업`, `국가·지역`, `용어`도 받을 수 있습니다. 조회 응답은 공통 영문 값을 사용합니다.
- 선택 도구의 조회 결과가 없으면 해당 배열을 비워 둡니다. 선택 도구는 개별적으로 제공할 수 있습니다. 읽기 전용 연결에서는 `vocabulary_learn`과 `publish_minutes`가 도구 목록에 나타나지 않습니다.
- 발행의 `metadata`는 JSON 객체입니다. 어댑터가 해석하는 추가 메타데이터나 중복 발행 처리 방식은 어댑터별로 정합니다.

## 오류

잘못된 인자 또는 존재하지 않는 ID로 실패하면 MCP 도구 결과에 `isError: true`를 반환합니다. 클라이언트는 오류 문구에 의존하지 않습니다. 예를 들어 공백 검색어, 음수 한도, 존재하지 않는 달력 날짜, 알 수 없는 문서·프로젝트 ID에 오류를 반환합니다. 파이썬의 `build_server`를 사용하는 어댑터는 `InvalidInput`과 `NotFound`를 MCP 도구 오류로 전달할 수 있습니다.

## 적합성 판정

`python -m realminute_connect.conformance -- <server command>`는 실제 stdio MCP 서버를 실행합니다. 필수 도구와 등록된 선택 조회 도구를 검사합니다. 조회 검사에서 성공 경로를 확인하려면 첫 프로젝트의 이름으로 검색되는 합성 문서를 준비합니다. 프로젝트가 없는 저장소도 유효합니다. 이 경우 프로젝트 상세와 일치 문서 검사는 자료가 없으면 건너뜁니다. 한글 프로젝트명이 있는 시험 자료에서는 이름 뒤에 조사를 붙인 검색도 검사합니다.

쓰기는 `--allow-write`를 추가했을 때만 호출합니다. 이 옵션을 사용할 때는 데이터와 용어집 경로를 모두 임시 복사본으로 지정합니다. 학습 도구만 제공하면 유효·무효 항목이 섞인 요청의 수락·거절 응답을 검사합니다. 조회 도구도 제공하면 저장한 용어를 다시 읽습니다. 발행 도구를 제공하면 발행한 회의록을 ID로 조회하고 검색합니다.

검사 실패는 종료 코드 1입니다. 종료 코드 0은 실행된 검사가 통과했음을 뜻합니다. `SKIP` 행은 해당 동작에 대한 검증 근거가 없음을 나타냅니다.
