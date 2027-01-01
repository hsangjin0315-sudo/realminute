# RealMinute server changelog (host-facing)

Short notes for hosts embedding `realminute.web` or `realminute.recording`.
Only changes to the host contract are listed here.

## Unreleased

- `offline-worker.js` asks `GET /api/meetings/device-profile` after each page and
  sign-out navigation, with `Accept: application/json`. Answer it with 401 or a
  redirect when nobody is signed in, so the next page clears the account record kept for offline starts.
- Meeting folders and the files in them are now created for the owner only (0700
  and 0600), whatever the umask, and rewriting a file drops the group and other
  permissions it had. A host whose web server or backup reads recordings as a
  different account must run as the owner. Existing folders keep their mode.
- `python3 -m realminute.intake pull` takes `--header-file <path>`, so the header
  that authenticates it no longer has to be on the command line. `--header` works
  as before. The same name in both stops the command with exit code 2.
- `MINUTES_REQUIRE_PRESS` is gone. A `RecordingServer` sends audio or text to an
  outside AI only after a request that carries what the pressed button showed:
  `record_choice` on `start`, `author_choice` on `transcribe`, `revise`, `answer`
  and `review/resume`, and on `stop` for guests. Without it the recording is kept
  and nothing is sent. Guests can now read a reduced
  `GET /api/meetings/authoring-choices`.
- With access on, admins and the accounts they allow make projects and put
  people in and out of them (`GET /api/meetings/projects/manage`,
  `POST /api/meetings/projects`, `projects/members`, `projects/creators`).
  `GET /api/meetings/projects` then lists only the projects the account is in.
  Pass `people=` to `web.configure_access` with your account list so members can
  be chosen by name; without it only admins add members, by id.
- Developer tools, off by default. `web.configure_developer(enabled=True)`
  (`REALMINUTE_DEVELOPER=1` for `teamserver` and the personal PC server) adds
  `GET /api/meetings/developer?session_id=`, which returns a meeting's server
  paths, transcribe commands, chunk counts and latest job to administrators (to
  everyone when access is off). `python3 -m realminute.teamserver --no-login
  --data <folder>` serves a recordings folder without accounts, on loopback only.
- The meeting routes gain `POST /api/meetings/trim/suggest` and
  `POST /api/meetings/trim` (both need edit access), which cut the end off a
  finished recording into a copy and keep the original.
- The standalone recording server is removed: `python3 -m realminute.recording`,
  `realminute.recording.main` and `run_server`, its HTTP routes
  (`/api/recording/*`, `/api/health`) and its single-page screen. Serve meetings
  with `realminute.teamserver` or your own `realminute.web` host.
  `RecordingServer(host, port, dir, bind=False)` still works, `bind` now defaults
  to `False`, and `bind=True` raises. `add_server_start_hook` is still accepted
  but the hook is no longer called.
- `realminute.teamserver` in `local` mode (and `build_server` with such
  settings) refuses a non-loopback bind unless `REALMINUTE_ALLOW_PLAIN_HTTP=1`.
  `proxy` mode is unchanged.
- `web.configure_access(enabled=True, admin_groups=(), approver_groups=())`
  limits each meeting to its recorder, the person who prepared it, and granted
  accounts or groups, over HTTP and the live socket. It is off by default. While
  on, new session ids carry no title, `extra_paths` is refused and only admins
  handle the cloud-erase list. A host
  that turns it on returns a stable `id` and optional `groups` from `identity`.
  It adds `/api/meetings/access`, `/api/meetings/access/audit` and
  `/api/meetings/approval`, served only while it is on.
- With access on, the members of a project listed in
  `<recordings>/_access/projects.json` also edit its meetings, and manage them
  while the person who managed one is removed or inactive.
  `configure_access(inactive=...)` takes a callable returning the ids of
  suspended and deleted accounts other than guests; without it no account counts
  as inactive. Changing which project a meeting belongs to needs manage access.
- An account removed from a project keeps sending what it recorded: `start`,
  `chunk`, `pause`, `stop`, `upload`, `relay-seen`, `attachment` and `photo`
  accept it, and reply without the title or content. `attachment` and `photo`
  stop once the recording ends. A `stop` sent after that completes the audio but
  leaves the title, details and memo as they are; the first one after an
  automatic stop still adds its new memo lines. A finished recording is reported
  with `notice`. A recording
  that starts after the removal, and a cloud backup of a meeting in that project
  sent after it, is saved as private; `start` says so in `notice`. Its
  other writes on that meeting get 403 (`project-removed`), and 503
  (`access-unknown`, `retryable`) when the access files cannot be read. A
  refused project change carries `reason: "forbidden"` in `info_results`.
- With access on, `discard` of a meeting needs manage access; recording it
  with edit access is no longer enough (a backup recorder still cancels their
  own backup). `start` carries `can_discard: false` when the account that
  begins recording cannot discard the meeting, and so does the
  `finish_check=1` session reply. A refused `discard` of a meeting the account
  can still see is a 404 with `block: "discard-forbidden"`; a client must not
  read it as a deleted meeting.
- `python3 -m realminute.teamserver` is a reference host. It signs users in
  through an authentication proxy (default) or, with
  `REALMINUTE_AUTH_MODE=local`, with built-in invite-only accounts. See
  `docs/self-hosting.md`.

## 0.2.0

- HWPX templates are now read from `<repo_root>/templates/hwpx/` when that folder
  exists; otherwise from the skill folder as before. Rendering needs the `hwpx`
  extra.
- `web.configure()` accepts the previous `ingest=` keyword as a deprecated
  alias of `publisher=` for one release. Passing `ingest=` emits a
  `DeprecationWarning` and works as `publisher=` when `publisher=` is not
  given. Hosts still passing `ingest=` should switch to `publisher=` before
  the alias is removed.
- Host contract pinned by `server/tests/test_host_contract_193.py`:
  `configure` signature, `MeetingsHandlerMixin` routes, and the
  `set_host_paths` / `set_trace_exporter` / `add_server_start_hook` hooks.
