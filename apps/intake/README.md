# realminute-intake

An optional Cloudflare Worker that accepts recordings when the meeting server cannot be reached: the server's machine is off, asleep or on a poor connection. The device sends the file in small parts, resends only the parts that did not arrive, and seals the item with what the server should do next. When the server is back, `python3 -m realminute.intake pull` downloads sealed items, checks the size and SHA-256, puts them through the normal upload path and marks them handed over here; the audio parts stay in the bucket (see Audio backup and restore).

## Recordings through the cloud

When the host turns it on (`record: true` in the intake key response), the app records into the intake instead of the server. It does not ask the server to start, so a device can record while the server is off. It stores the start details (`PUT …/start`), sends each one-second part, and seals the item when the recording ends. The seal says what the server should do next: request the minutes, only stop (short or interrupted recordings), move it to the trash (cancelled), or `client` (stop only; the device then attaches its reference files and requests the minutes itself).

The puller does not wait for the seal. It lists open recordings, opens a server session from the start details, and passes new parts to `/api/meetings/chunk` in sequence order. Parts can arrive out of order, so it keeps a contiguous watermark plus the numbers above it. It writes the session id back to the intake so the device can follow the meeting (memo autosave and progress then work as usual). On the server the result is the same session a direct recording makes, at most one pull round late. Only the puller calls start, chunk, stop and discard for these sessions.

Nothing in this Worker reads or transcribes audio. It stores bytes in an R2 bucket and keeps them after the server takes them (see Audio backup and restore).

## Audio backup and restore

The parts stay in R2 after the server has them, so the bucket is the audio backup. A finished item only leaves the `sealed/` and `open/` lists and gets a `done` marker. Parts of a handed-over item are erased only when the server permanently deletes the meeting after its trash retention (30 days) expires; the puller then does this through `DELETE /intake/v1/pull/by-session/<session>`.

To get a recording back, set `MINUTES_INTAKE_URL` and `MINUTES_INTAKE_PULL_TOKEN` and run:

```bash
python3 -m realminute.intake restore <session-or-item-id> --out audio.webm
```

The command joins the parts in order, checks the sealed size and SHA-256, and writes the file only when they match. A meeting with more than one intake item prints the item ids so you can choose one.

## Serving the app while the server is down

With the `[assets]` block (the `apps/web` build) and routes on the app's page paths (`/`, `/meetings*`, `/login*`, `/static/app/*`) plus `/intake/*`, the Worker passes every request to the meeting server and returns its answer unchanged: sign-in and pages stay the server's job. Only when the server does not answer (Cloudflare 502/503/504/52x/530, a network error, or no page within 8 s) does it serve the same app itself, marked `data-offline="1"`. The app then shows a notice and sends files to the intake with the key it kept from its last visit. A device that never signed in has no key and is told so. API paths are not routed, so they keep going straight to the server. If the Worker is routed to the whole hostname, it passes other paths to the server and answers 503 (retry) rather than 404 (reject) while the server is down.

## API

Device requests carry `Authorization: Intake <key>`. The key is signed by the host for the signed-in person (`realminute.intake.mint_intake_key`) with the shared secret `INTAKE_KEY_SECRET`. Only the person who sent the first part can continue or seal an item. When the host keeps its own accounts, `intake pull` sends the suspended and deleted ones to the Worker every round, and the Worker refuses their keys until the account is reactivated; stored audio is not deleted. This takes effect only once this Worker version is deployed.

| Request | Purpose |
|---|---|
| `PUT /intake/v1/items/<id>/parts/<seq>` | Store one part (`seq` from 0). Sending the same part again replaces it |
| `GET /intake/v1/items/<id>` | Parts received so far, total bytes, sealed or not; a resuming device sends what is missing |
| `POST /intake/v1/items/<id>/seal` | `{parts, bytes, sha256?, meta}`; refused with the missing part numbers until every part is there |
| `PUT /intake/v1/items/<id>/start` | Recording start details `{kind: "recording", start}`; the same body again is accepted, a different one is refused |
| `PUT /intake/v1/items/<id>/pause` | Recording pause mark `{paused: boolean}`; idempotent, refused once sealed. The server's puller reads it so a paused device is not judged disconnected |

`GET /intake/v1/items/<id>` also returns `session_id` once the server has opened a session, and `done` after the server has taken everything. The audio parts stay in the bucket until the meeting is permanently deleted; the session id and owner let the device find the meeting.

Server requests carry `Authorization: Bearer <PULL_TOKEN>`.

| Request | Purpose |
|---|---|
| `GET /intake/v1/pull` | Sealed item ids |
| `GET /intake/v1/pull/<id>` | The seal: owner, parts, bytes, sha256, meta |
| `GET /intake/v1/pull/<id>/parts/<seq>` | One part |
| `GET /intake/v1/pull/open` | Recordings that have started but are not sealed |
| `GET /intake/v1/pull/<id>/start` | A recording's start details and owner |
| `GET /intake/v1/pull/<id>/parts?after=<seq>` | Parts after a sequence number, in order; also `paused` (the device's pause mark, absent on older Workers) |
| `PUT /intake/v1/pull/<id>/session` | Record the session the server opened |
| `DELETE /intake/v1/pull/<id>` | Mark the item handed over after the server has it: it leaves the `sealed/` and `open/` lists and gets `done`; parts are kept |

`<id>` is 8–64 characters of letters, digits and `-` (a random UUID from the device). Parts are capped by `PART_MAX_BYTES` (2 MiB by default). Small parts get through slow links that drop every few minutes.

## Run and deploy

```bash
npm ci
npm test                      # unit tests with an in-memory bucket
npx wrangler dev --var INTAKE_KEY_SECRET:dev --var PULL_TOKEN:dev   # local Worker with a local R2
(cd ../web && npm run build) && node tests/cloud-recording.e2e.cjs   # real Chromium + local Worker + puller + test server
```

To deploy, use your own copy of `wrangler.toml` with your bucket name and allowed origins. The template sets `workers_dev = false` and `preview_urls = false`, so give the Worker a route or custom domain (`routes` in your copy, or the dashboard), or set `workers_dev = true`. Without one of these the intake has no address.

```bash
npx wrangler login
npx wrangler r2 bucket create <bucket>
npx wrangler secret put INTAKE_KEY_SECRET
npx wrangler secret put PULL_TOKEN
npx wrangler deploy --config <your wrangler.toml>
```

서버가 인계를 확인할 때까지 기기는 원본 파일과 녹음 조각을 보관합니다. 봉인 성공은 서버 인계와 다르며, 봉인만으로 기기 원본을 삭제하지 않습니다. 서버가 접수를 가져간 뒤에도 Worker는 음성 데이터를 R2에 보관하며, 기기가 인계를 확인할 수 있도록 `done` 상태를 남깁니다. 이 음성 데이터는 휴지통 보관 30일이 지나 서버가 회의를 영구 삭제하면 puller를 통해 지워집니다.

`INTAKE_RETAIN_DAYS`를 비우거나 `0`으로 두면 봉인된 미인계 접수는 자동 만료하지 않습니다. 양수를 지정하면 봉인 후 그 일수가 지난 접수를 다음 인증된 기기 상태 조회나 puller 조회에서 만료시키고 음성 데이터를 삭제합니다. 이 설정은 약 30일인 기기 키의 인증 유효기간과 별개입니다.

R2 수명주기 규칙은 봉인 여부와 관계없이 객체를 삭제할 수 있습니다. 운영에서 규칙을 사용한다면 서버가 부재할 수 있는 기간과 원본 보존 상태를 고려하고, puller 결과가 `done`이 아닐 때 알림을 확인합니다.

공개 운영에서는 `INTAKE_RETAIN_DAYS`(예: `30`)를 지정해 미인계 봉인 항목이 무기한 쌓이지 않도록 하고, Worker 앞에 Cloudflare 요청 속도 제한(Rate Limiting)과 R2 저장 용량 알림을 설정합니다.
