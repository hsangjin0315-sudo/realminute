# RealMinute에 고객 자료 연결하기

고객 환경에서 실행할 읽기 전용 어댑터를 만듭니다. 합성 자료로 먼저 연결을 확인한 뒤, 고객 담당자가 승인한 원천에서 같은 MCP 적합성 검사를 실행합니다. 검사기는 stdio로 어댑터에 연결해 프로젝트 목록, 검색 결과, 문서 본문을 확인합니다.

## PC 앱의 자료 폴더 연결하기

첫 설정의 「자료 연결」에서 MD·HWP·HWPX 문서가 있는 폴더를 고릅니다. 앱은 MD 원본을 직접 검색합니다. HWP·HWPX 문서는 이 기기에서 변환하고 `source_search/converted`에 변환 결과만 저장합니다. 뜻 검색을 준비하는 동안에는 단어로 찾습니다.

Windows 설치본에는 [kordoc](https://github.com/chrisryugj/kordoc) `4.26.26`과 `node.exe`가 `resources\app\bin`에 들어 있습니다. 변환할 수 없는 문서 수는 자료 폴더 설정에서 확인하세요. 앱은 다음 갱신 때 다시 시도합니다.

검색하거나 본문을 열 때 앱은 폴더 식별자와 원본을 다시 확인합니다. 원본이 바뀌거나 읽기 권한을 잃으면 이전 변환본을 제외하고 지웁니다. 폴더를 같은 이름으로 새로 만들었거나 이전 설정에 식별자가 없으면 다시 골라 주세요. 연결을 끊으면 변환을 중지하고 변환본과 검색 색인을 삭제합니다. 원본과 예전 `copy` 폴더는 그대로 둡니다.

## 팀 서버에서 HWP·HWPX·PDF·DOCX·MD 연결하기

**연결한 폴더의 문서는 전체 열람 공통 자료가 됩니다.** 모두에게 보여도 되는 폴더만 연결합니다.

[kordoc](https://github.com/chrisryugj/kordoc)(Node.js 20 이상, PDF 는 `pdfjs-dist` 필요)을 따로 설치해야 합니다. `convert` 명령은 원본 폴더를 읽기만 하고 앱 저장 폴더 안의 사본 폴더에 Markdown 사본을 만듭니다. `.md` 문서는 그대로 복사합니다.

```bash
realminute-connect convert /원본/폴더 /앱/저장/폴더/사본 \
  --app-data /앱/저장/폴더 --kordoc /kordoc/dist/cli.js
realminute-connect markdown /앱/저장/폴더/사본 --read-only
```

- `--app-data` 에는 앱 저장 폴더를 모두 적습니다. 녹음 폴더(`MINUTES_RECORDINGS_DIR`)가 데이터 폴더(`REALMINUTE_DATA_DIR`)와 따로 있으면 `--app-data` 를 한 번 더 붙입니다. `metadata.json` 이 있는 폴더는 회의 폴더로 보고 넣지 않습니다.
- 다시 실행하면 바뀐 원본만 다시 변환하고, 지운 원본의 사본은 지웁니다. 자동 감시는 없습니다.
- 원본 폴더의 일부라도 읽지 못하면 사본을 지우지 않습니다. 실패한 파일은 목록으로 보여 주고 종료 코드 1로 끝납니다. 원본을 읽었는데 변환이 실패하거나 글자가 없으면 그 문서의 옛 사본은 지웁니다. 원본을 읽지 못하면 옛 사본을 그대로 둡니다.
- 숨은 파일, 링크, 녹음, 그 밖의 형식은 넣지 않습니다. 글자가 없는 스캔 문서는 실패로 표시합니다(OCR 을 켜지 않습니다).
- 변환 중에는 `KORDOC_OFFLINE=1`, `KORDOC_NO_HANCOM=1` 로 실행합니다.
- 검색 결과는 최상위 폴더별로 나옵니다(`projects/` 아래는 사업 폴더별). 작성 AI 는 점수가 높은 폴더 6개에서 2건씩, 최대 12건을 받습니다. 맞는 폴더가 하나뿐이면 4건까지 받습니다.

### 뜻 검색 (선택)

앱이 색인과 llama-server 를 맡는 경우 `realminute-connect markdown <폴더> --read-only --index <앱의 source_search 폴더>` 로 켭니다. 이 명령은 색인과 접속 정보를 읽기만 합니다. 직접 쓰는 코드에서는 `MarkdownFolderAdapter(..., semantic=SemanticIndex(색인 폴더, LlamaServer(접속 정보 함수)))` 로 켭니다. 접속 정보 함수는 `("http://127.0.0.1:<포트>", 접속 키)` 를 돌려주며 요청할 때마다 부릅니다. 질문의 벡터는 2초까지만 기다립니다. 넘기지 않으면 검색 결과는 단어 검색 그대로입니다.

- llama-server 를 켜고 끄고 키를 만드는 일, `update_index(should_stop)` 를 질의와 따로 부르는 일은 호출하는 쪽이 맡습니다. `should_stop` 은 문서 조각 8개 묶음마다 확인합니다.
- 색인 폴더는 원본 폴더와 사본 폴더 밖에 둡니다. 문서 ID(상대 경로), 내용 해시, 조각 위치, 벡터만 저장하고 본문은 저장하지 않습니다. 없어지거나 깨지면 다시 만듭니다. 폴더 연결을 끊을 때는 `SemanticIndex.delete()` 를 부릅니다.
- 지우거나 바꾼 문서의 옛 글은 사본이 갱신된 뒤 첫 검색부터 나오지 않습니다. 원본의 삭제·변경은 `convert` 를 다시 실행해야 사본에 반영됩니다.
- 처음 색인이 끝나기 전이거나 서버가 응답하지 않으면 단어 검색으로 답합니다. 처음 색인 뒤에 새로 생기거나 바뀐 문서, 모델이 거절한 문서만 단어 검색 순위로 끼워 넣습니다. 결과의 `warning` 에 `indexing` 또는 `semantic_unavailable` 을 담습니다.
- 순서는 뜻이 가까운 순이며, 질문의 코드·번호가 글자 그대로 든 문서가 앞에 옵니다.

## 고객 AI에게 맡기기

1. 고객이 승인한 개발 환경에서 이 저장소를 엽니다. AI에게 전달할 자료는 원천의 필드명·자료형·관계와 합성 예시로 한정합니다.
2. [고객 AI용 연결 프롬프트](CUSTOMER-AI.md)의 코드 블록을 복사해 AI에게 전달합니다. 원천 스키마가 준비됐다면 블록 아래에 덧붙입니다. 준비 전이라도 프롬프트에 포함된 SQLite 실습으로 시작할 수 있습니다.
3. AI가 직접 만든 어댑터의 실행 명령, 적합성 검사 결과와 소요 시간을 받습니다. 첫 독립 실행의 목표는 이 문서를 연 시점부터 승인된 실제 원천의 적합성 검사까지 60분입니다. 실제 원천 승인이 없으면 합성 검증까지만 기록합니다.

도구의 입력·출력, 한도, 오류와 선택 기능은 [커넥터 규격 v1](SPEC.md)을 따릅니다. Python 어댑터의 메서드 선언은 [adapter.py](src/realminute_connect/adapter.py)에 있습니다.

## 합성 Markdown으로 검사 환경 확인하기

Bash와 Python 3.11 이상이 필요합니다. 저장소 루트에서 다음 명령을 순서대로 실행합니다. 패키지 설치가 실패하면 설치 오류부터 해결합니다.

```bash
scratch_dir=$(mktemp -d)
python3 -m venv "$scratch_dir/venv"
"$scratch_dir/venv/bin/python" -m pip install ./connect
cp -R demo/brain "$scratch_dir/wiki"
mkdir "$scratch_dir/glossary"
"$scratch_dir/venv/bin/python" -m realminute_connect.conformance -- \
  "$scratch_dir/venv/bin/realminute-connect" markdown "$scratch_dir/wiki" \
  --glossary-dir "$scratch_dir/glossary" --read-only
echo "검사 종료 코드 $?"
```

출력에서 프로젝트 상세의 문서 ID가 실제로 조회되는지, 검색 결과가 한 건 이상인지 확인합니다. 읽기 전용이면 두 쓰기 검사에 각각 `SKIP ... tool not offered`가 표시됩니다. `needs --allow-write`는 쓰기 도구가 등록돼 있다는 뜻입니다. 마지막 줄의 `passed or skipped` 합계에는 건너뛴 검사도 들어갑니다.

## 고객 어댑터 검사하기

AI가 만든 Python 실행 파일의 절대경로를 아래 `adapter_path`에 넣습니다. 이 예시는 합성 원천을 기본값으로 여는 어댑터용입니다. 합성 원천 경로 인자가 필요하면 파일명 뒤에 붙입니다. 검사기가 stdio 서버를 시작하고 종료합니다.

```bash
adapter_path=/absolute/path/to/customer_adapter.py
"$scratch_dir/venv/bin/python" -m realminute_connect.conformance -- \
  "$scratch_dir/venv/bin/python" "$adapter_path"
echo "검사 종료 코드 $?"
```

두 실행 결과를 구별해 기록합니다. 고객 어댑터의 필수 조회 검사가 모두 통과하고 쓰기 도구 두 개가 미등록인지 확인합니다. 이 결과로 확인한 범위는 합성 원천과 MCP 사이의 연결입니다. 실제 회의록 작성과 운영 계정 연결은 별도 검증 항목입니다.

## 승인된 고객 원천에 연결하기

1. 고객 담당자가 조회를 허용한 프로젝트와 문서 범위를 확인합니다. 원천에 해당 범위만 읽을 수 있는 계정을 사용합니다. PostgreSQL이면 [읽기 전용 참조 어댑터](POSTGRES.md)의 테이블 계약, 조회 권한과 서비스 파일 예시를 따라 연결합니다.
2. 실제 원천과 같은 종류의 어댑터를 사용합니다. SQLite 실습 뒤 다른 유형에 연결한다면 실제 필드 대응을 반영한 어댑터부터 준비해 그 유형의 합성 원천으로 검사합니다. 적용할 어댑터가 합성 검사에 통과하면 승인된 서비스 파일이나 고객이 관리하는 읽기 전용 설정으로 바꿉니다. 어댑터와 검사기를 같은 승인 경계 안에서 실행합니다.
3. 위 고객 어댑터 검사의 `--` 뒤에 승인된 원천을 여는 서버 실행 명령을 넣습니다. 어댑터에 필요한 설정 파일 환경변수도 그 명령에 `env`로 지정합니다. 첫 프로젝트 이름으로 검색되는 문서와 조회할 수 있는 문서 ID를 확인합니다. 한글 두 글자 이상이 연속된 프로젝트명이 있으면 그 이름들에서 가장 긴 한글 문자열에 `에서`를 붙인 검색도 승인 범위에서 결과가 있어야 합니다. 해당 이름이 없으면 한글 검사에 표시된 `SKIP` 사유를 기록합니다.
4. 고객 환경에서 승인된 실행자가 `--allow-write` 없이 검사를 시작합니다. 표준 출력과 표준 오류를 고객 환경의 비공개 파일에 저장합니다. 외부 AI에는 익명화한 집계만 전달합니다. 종료 코드 0과 `get_project lists resolvable documents`, `search returns resolvable, sorted hits`의 `PASS`를 확인합니다. 참조 문서 해석과 검색 결과가 각각 한 건 이상이어야 합니다. `vocabulary_learn`과 `publish_minutes`의 검사에는 `tool not offered`가 표시돼야 합니다. 별도로 고객 담당자가 승인 범위 밖 문서의 ID와 해당 문서에 맞는 검색어를 고릅니다. 같은 읽기 전용 연결로 검색했을 때 해당 ID가 결과에 없어야 하며, `get_document`로 그 ID를 직접 조회하면 도구 오류가 나야 합니다.
5. 실제 원천의 검사 종료 코드, `PASS`·`FAIL`·`SKIP` 건수와 사유, 문서 조회 건수, 범위 확인 결과, 최초 문서 열람 시점부터의 경과 분을 기록합니다. 팀 밖으로 공유할 때는 실제 이름·ID·본문과 원천 접속 정보를 제외합니다.

PostgreSQL의 별도 서비스 파일을 사용할 때는 승인된 파일의 절대경로를 `service_file`에 넣고 다음 명령을 실행합니다. 서비스 파일에는 접속 비밀번호를 적지 않습니다.

```bash
service_file=/absolute/path/to/pg_service.conf
"$scratch_dir/venv/bin/python" -m pip install './connect[postgres]'
result_dir=$(mktemp -d)
if "$scratch_dir/venv/bin/python" -m realminute_connect.conformance -- \
  env PGSERVICEFILE="$service_file" \
  "$scratch_dir/venv/bin/realminute-connect" postgres --service rm-connect \
  >"$result_dir/conformance.log" 2>&1; then
  exit_code=0
else
  exit_code=$?
fi
printf '검사 종료 코드 %s\n' "$exit_code"
```

## 선택한 경우에만 쓰기 검사하기

쓰기 기능을 개발할 때는 새 임시 위키와 새 임시 용어집을 사용합니다. 아래 명령은 내장 Markdown 어댑터로 용어를 학습하고 회의록을 발행합니다. Markdown 어댑터는 쓰기가 켜지면 용어 조회 중에도 용어집을 마이그레이션할 수 있습니다.

```bash
cp -R demo/brain "$scratch_dir/write-wiki"
mkdir "$scratch_dir/write-glossary"
"$scratch_dir/venv/bin/python" -m realminute_connect.conformance --allow-write -- \
  "$scratch_dir/venv/bin/realminute-connect" markdown "$scratch_dir/write-wiki" \
  --glossary-dir "$scratch_dir/write-glossary"
echo "검사 종료 코드 $?"
```

결과와 고객 어댑터 소스를 보존한 뒤, 이번 실습에서 만든 임시 폴더를 정리합니다.

```bash
rm -rf -- "${scratch_dir:?}"
```
