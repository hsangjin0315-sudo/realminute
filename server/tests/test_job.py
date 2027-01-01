#!/usr/bin/env python3
"""realminute.job 단위 시험 — 작업 기록·판본·지시문·실행 인자·권한표.

임시 폴더와 가짜 작성 실행기만 사용. 실모델·외부 업로드·정본 쓰기 없음.

범위 명시: 이 파일의 fixture 테스트는 접수·저장·보안(원자 저장·잠금·
argv 규격·판본 불변) 검증 범위다. 스킬의 자료 읽기·질문·파일 산출 실행 계약은
입증하지 못하므로, 실행 계약은 TestOpencodeAdapterSubprocess·
TestSkillOutputCollection 등 스킬 계약 테스트로 별도 분리한다. 형식 검사 통과만으로
실행 완료를 선언하지 않는다.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path


# 단어집 2단계: 이 모듈의 테스트는 실제 단어집 저장소·위키·캐시를 건드리지 않는다.
# 힌트·학습을 검사하는 테스트만 가짜 공급자를 patch해서 쓴다.
os.environ["MINUTES_VOCAB_PROVIDER"] = "none"

import realminute.job as mmj
from opencode_rules import decision

REPO_ROOT = mmj.REPO_ROOT  # 시험 호스트 저장소(conftest.py)
from realminute.job import (
    AUDIENCE_VALUES,
    CLAUDE_OPUS_MODEL,
    CODEX_REVIEW_MODEL,
    DEFAULT_AUDIENCE,
    DEFAULT_PROFILE,
    DEFAULT_REVIEW_INPUTS,
    DEFAULT_SKILL_INPUTS,
    OPENCODE_MODEL,
    OPENCODE_REVIEW_MODEL,
    RECORDING_MIN_AUDIO_SEC,
    RECORDING_SHORT_CONFIRM_SEC,
    REVIEW_AGENT_NAME,
    SKILL_AGENT_NAME,
    DocProfileError,
    _bash_command_allowed,
    _shell_request_rejection,
    agent_permissions,
    build_authoring_runner,
    build_claude_authoring_argv,
    build_claude_review_argv,
    build_codex_review_argv,
    build_review_argv,
    build_review_runner,
    set_current_minutes_version,
    JobStore,
    OpencodeAuthoringAdapter,
    SessionLock,
    SingleJobRunner,
    atomic_write_json,
    atomic_write_text,
    build_authoring_argv,
    build_authoring_env,
    build_output_agent_config,
    build_prompt_text,
    build_recording_time_clause,
    build_resume_message,
    build_review_prompt_text,
    ClaudeAuthoringAdapter,
    ClaudeReviewAdapter,
    CodexReviewAdapter,
    collect_minutes_outputs,
    extract_final_minutes_text,
    normalize_doc_profile,
    parse_authoring_run,
    profile_for_audience,
    profile_options,
    project_clause_for,
    read_pending_questions,
    register_skill_outputs,
    resolve_agent_workdir,
    save_minutes_version,
    save_user_edit_version,
    sha256_text,
    skill_version_digest,
    subtitle_clause_for,
    validate_doc_profile,
    validate_minutes_text,
    weekly_plan_clause_for,
)


GOOD_MINUTES = (
    "# 테스트 회의\n-테스트 사업\n\n2026-09-13. 테스트 작성;\n\n"
    "## 회의 개요\n- 목적: 테스트 협의 — 쟁점 확인\n- 일시: 미확인\n- 장소: 미확인\n"
    "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n"
    "## 주요 결정사항 및 합의사항\n- 테스트 결정을 합의함\n\n"
    "## 향후 계획(안)\n- 테스트 과제 (테스트 기관)\n  - 세부 내용\n"
)


FAKE_CODEX_CATALOG = '[ "$1" = debug ] && { echo \'{"models":[{"slug":"gpt-5.6-sol"}]}\'; exit 0; }\n'


class TestDocProfile(unittest.TestCase):
    def test_defaults_and_unconfirmed(self):
        profile, needs = normalize_doc_profile(None)
        self.assertEqual(profile, {"usage": "기록형", "style": "미확인", "output": "미확인"})
        self.assertTrue(needs)

    def test_explicit_values_kept(self):
        profile, needs = normalize_doc_profile(
            {"usage": "외부제출형", "style": "공공", "output": "렌더형"}
        )
        self.assertEqual(profile, {"usage": "외부제출형", "style": "공공", "output": "렌더형"})
        self.assertEqual(needs, [])

    def test_out_of_spec_marked(self):
        profile, needs = normalize_doc_profile({"style": "이상한문체"})
        self.assertEqual(profile["style"], "미확인")
        self.assertTrue(needs)

    def test_non_dict_falls_back_to_defaults(self):
        for raw in ("string", 123, ["x"]):
            profile, needs = normalize_doc_profile(raw)
            self.assertEqual(profile, {"usage": "기록형", "style": "미확인", "output": "미확인"})
            self.assertTrue(any("형식" in n for n in needs), raw)


class TestDocProfilePolicy(unittest.TestCase):
    """2026-09-21 제품경계 §3, §6: audience→3축 매핑·엄격 검증·화면 옵션 정본."""

    def test_profile_for_audience_four(self):
        self.assertEqual(
            profile_for_audience("internal"),
            {"usage": "기록형", "style": "민간", "output": "렌더형"})
        self.assertEqual(
            profile_for_audience("domestic"),
            {"usage": "외부제출형", "style": "민간", "output": "렌더형"})
        self.assertEqual(
            profile_for_audience("public"),
            {"usage": "외부제출형", "style": "공공", "output": "렌더형"})
        self.assertEqual(
            profile_for_audience("global"),
            {"usage": "외부제출형", "style": "국제", "output": "렌더형"})

    def test_profile_for_audience_unknown_raises(self):
        for bad in ("hacker", "", "INTERNAL", " 국내 ", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(DocProfileError):
                    profile_for_audience(bad)

    def test_validate_doc_profile_ok(self):
        self.assertEqual(
            validate_doc_profile(
                {"usage": "외부제출형", "style": "공공", "output": "렌더형"}),
            {"usage": "외부제출형", "style": "공공", "output": "렌더형"})

    def test_validate_doc_profile_rejects_bad_key(self):
        with self.assertRaises(DocProfileError):
            validate_doc_profile({"usage": "기록형", "hacker": "x"})

    def test_validate_doc_profile_rejects_bad_value(self):
        with self.assertRaises(DocProfileError):
            validate_doc_profile(
                {"usage": "기록형", "style": "이상한문체", "output": "렌더형"})
        with self.assertRaises(DocProfileError):
            validate_doc_profile({"usage": 123})
        with self.assertRaises(DocProfileError):
            validate_doc_profile([1, 2])

    def test_validate_doc_profile_fills_missing_keys(self):
        self.assertEqual(
            validate_doc_profile({"usage": "기록형"}),
            {"usage": "기록형", "style": "미확인", "output": "미확인"})
        self.assertEqual(validate_doc_profile({}), dict(DEFAULT_PROFILE))

    def test_validate_doc_profile_allows_unconfirmed(self):
        self.assertEqual(
            validate_doc_profile(
                {"usage": "기록형", "style": "미확인", "output": "미확인"}),
            {"usage": "기록형", "style": "미확인", "output": "미확인"})

    def test_profile_options_shape(self):
        opts = profile_options()
        self.assertEqual(len(opts["audiences"]), 4)
        self.assertEqual(
            [a["id"] for a in opts["audiences"]], list(AUDIENCE_VALUES))
        for entry in opts["audiences"]:
            for key in ("id", "label", "usage", "style", "output", "copies"):
                self.assertIn(key, entry)
        self.assertEqual(opts["default_audience"], DEFAULT_AUDIENCE)
        self.assertEqual(opts["default_audience"], "internal")
        self.assertEqual(opts["short_confirm_sec"], 60)
        self.assertEqual(opts["short_confirm_sec"], RECORDING_SHORT_CONFIRM_SEC)
        self.assertEqual(opts["min_audio_sec"], 15)
        self.assertEqual(opts["min_audio_sec"], RECORDING_MIN_AUDIO_SEC)


class TestValidation(unittest.TestCase):
    def test_good_minutes_pass(self):
        ok, errors = validate_minutes_text(GOOD_MINUTES)
        self.assertTrue(ok)
        self.assertEqual(errors, [])

    def test_missing_sections_fail(self):
        ok, errors = validate_minutes_text("# 제목\n\n본문\n")
        self.assertFalse(ok)
        self.assertTrue(any("회의 개요" in e for e in errors))
        self.assertTrue(any("주요 결정사항" in e for e in errors))

    def test_renamed_decisions_section_passes(self):
        """본문 결정 섹션은 이름이 아니라 자리로 본다(사용자가 `주요 내용`으로 바꾼 경우)."""
        renamed = GOOD_MINUTES.replace("## 주요 결정사항 및 합의사항", "## 주요 내용")
        self.assertNotEqual(renamed, GOOD_MINUTES)
        ok, errors = validate_minutes_text(renamed)
        self.assertTrue(ok, errors)

    def test_only_fixed_sections_after_overview_fail(self):
        """개요 다음이 향후 계획·붙임뿐이면 본문 섹션 누락이다."""
        head = GOOD_MINUTES.split("## 주요 결정사항 및 합의사항")[0]
        text = head + "## 향후 계획(안)\n- 과제 (MBWI)\n\n## [붙임] 상세회의록\n\n### 안건 1: 가\n- 나\n"
        ok, errors = validate_minutes_text(text)
        self.assertFalse(ok)
        self.assertTrue(any("본문 섹션" in e for e in errors), errors)

    def test_missing_purpose_fails(self):
        bad = GOOD_MINUTES.replace("- 목적:", "- 배경:")
        ok, errors = validate_minutes_text(bad)
        self.assertFalse(ok)
        self.assertTrue(any("목적" in e for e in errors))

    def test_worker_sections_forbidden(self):
        for forbidden in ("## 렌더링 메모", "## 작업 메모", "## 확인 필요 사항"):
            ok, _ = validate_minutes_text(GOOD_MINUTES + f"\n{forbidden}\n- x\n")
            self.assertFalse(ok, forbidden)
        # 인라인 (확인 필요) 표기는 허용
        ok, _ = validate_minutes_text(GOOD_MINUTES + "\n- 세부 일정은 미정임 (확인 필요)\n")
        self.assertTrue(ok)

    def test_sha256_stable(self):
        self.assertEqual(sha256_text("abc"), sha256_text("abc"))
        self.assertNotEqual(sha256_text("abc"), sha256_text("abd"))

    def test_abbrev_subtitle_fails(self):
        # `-EID` 같은 약칭 부제는 검증 실패다.
        bad = GOOD_MINUTES.replace("-테스트 사업", "-EID", 1)
        ok, errors = validate_minutes_text(bad)
        self.assertFalse(ok)
        self.assertTrue(any("부제" in e and "약칭" in e for e in errors))

    def test_full_subtitle_passes(self):
        # 정식 사업명·공백 포함 영문 부제는 통과한다.
        for subtitle in ("-테스트 사업", "-Mekong Water-Resources Capacity Building"):
            text = GOOD_MINUTES.replace("-테스트 사업", subtitle, 1)
            ok, errors = validate_minutes_text(text)
            self.assertTrue(ok, subtitle)

    def test_subtitle_clause_fixed(self):
        # 부제 지시는 고정이다. 확정(fixed)·미지정·레거시 모두
        # FIXED가 붙고, 기타(etc)만 ETC(윤문) 분기로 간다.
        self.assertIn("그대로 쓰고", subtitle_clause_for({}))
        self.assertIn(
            "그대로 쓰고",
            subtitle_clause_for({"project": "EID"}),
        )
        self.assertIn(
            "그대로 쓰고",
            subtitle_clause_for(
                {"project": "X", "project_source": "fixed"}
            ),
        )
        self.assertIn(
            "윤문해", subtitle_clause_for({"project_source": "etc"})
        )

    def test_prompt_carries_fixed_subtitle_clause(self):
        # 조건부가 아니라 항상 부제 지시가 붙는다.
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        for meta in (
            {"title": "T", "project": "NRW"},
            {"title": "T", "project": "라오스 상수도 무수수량 저감 컨설팅"},
            {"title": "T", "project": ""},
            {"title": "T"},
        ):
            prompt = build_prompt_text(profile, meta)
            self.assertIn("부제 줄에는 약칭·인명을 쓰지 말고", prompt, str(meta))
        etc_prompt = build_prompt_text(
            profile,
            {"title": "T", "project": "신규 사업", "project_source": "etc"},
        )
        self.assertIn("윤문해 부제 줄에", etc_prompt)
        self.assertNotIn("운영회의) 회의 성격", etc_prompt)


class TestAtomicWrite(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "meta.json"
            atomic_write_json(p, {"a": 1})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"a": 1})
            atomic_write_text(p, "x")
            self.assertEqual(p.read_text(encoding="utf-8"), "x")


class TestAuthoringContract(unittest.TestCase):
    """신계약: 스킬 절차 실행 + 세션 디렉터리 파일 산출 + 답변 재개."""

    def test_argv_message_first_and_model_pinned(self):
        bundle = Path("/tmp/bundle/meeting_input_bundle.md")
        session_dir = Path("/tmp/bundle")
        argv = build_authoring_argv(
            bundle,
            {"usage": "기록형", "style": "미확인", "output": "미확인"},
            {"title": "T", "meeting_date": None, "project": "P"},
            session_dir,
        )
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[0], "opencode")
        self.assertEqual(argv[1], "run")
        msg_idx = 2
        self.assertFalse(argv[msg_idx].startswith("-"))
        for opt in ("-f", "--agent", "--model", "--format", "--standalone"):
            self.assertGreater(argv.index(opt), msg_idx, opt)
        self.assertNotIn("--pure", argv)
        self.assertNotIn("--dir", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], SKILL_AGENT_NAME)
        self.assertEqual(argv[argv.index("--model") + 1], "opencode/muse-spark-1.3")
        self.assertEqual(argv[argv.index("--format") + 1], "json")
        # 입력 번들 + 스킬 본문·스키마가 -f 입력으로 전달됨
        attached = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
        self.assertIn(str(session_dir.resolve() / ".model-work" / bundle.name), attached)
        self.assertTrue(any(a.endswith("SKILL.md") for a in attached))
        self.assertTrue(any(a.endswith("meeting-master-schema.md") for a in attached))
        self.assertTrue(any(a.endswith("writing-guide.md") for a in attached))
        # 사용자 입력이 명령 문자열로 실행되지 않음
        self.assertNotIn(";", argv)

    def test_authoring_names_exact_next_output_and_keeps_skill_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "minutes" / "v4").mkdir(parents=True)
            argv = build_authoring_argv(root / "bundle.md", {}, {}, root)
        self.assertIn("minutes/v5/minutes.md", argv[2])
        self.assertIn("v5-e.md", argv[2])
        config = build_output_agent_config()["agents"][SKILL_AGENT_NAME]["system"]
        self.assertNotIn("빠짐없이", config + argv[2])
        self.assertIn("2c 검토는 저장 후 별도 호출", config)
        self.assertIn("pending_questions.json", config)

    def test_argv_resume_uses_same_session(self):
        """답변 재개는 --session으로 같은 실행을 이어간다."""
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        argv = build_authoring_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
            opencode_session="sess-abc",
            message_override=build_resume_message([{"id": "q1", "answer": "확인함"}]),
        )
        self.assertEqual(argv[argv.index("--session") + 1], "sess-abc")
        self.assertIn("확인함", argv[2])
        # "파일을 쓰거나 ... 질문하지 말라" 금지 지시가 프롬프트에 없음
        prompt = build_authoring_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
        )[2]
        self.assertNotIn("질문하지 말고", prompt)
        self.assertIn("minutes/", prompt)

    def test_prompt_carries_no_skill_procedure(self):
        """2026-09-14: 연결부 지시문은 스킬 단계·절차를 복제하지 않는다."""
        prompt = build_authoring_argv(
            Path("/tmp/sess/meeting_input_bundle.md"),
            {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
        )[2]
        self.assertNotIn("1a→1b", prompt)
        self.assertIn("minutes/", prompt)

    def test_skill_agent_config_minimal_permissions(self):
        """스킬 최소 권한 — 세션 읽기·쓰기·질문 허용, 유출 차단."""
        config = build_output_agent_config()
        agent = config["agents"][SKILL_AGENT_NAME]
        self.assertEqual(agent["mode"], "primary")
        for tool in ("read", "edit", "glob", "subagent", "skill", "question", "external_directory"):
            self.assertEqual(decision(agent, tool), "allow", tool)
        self.assertEqual(decision(agent, "read", "/m/audio.webm"), "deny")
        for tool in ("grep", "webfetch", "websearch", "tool_added_later"):
            self.assertEqual(decision(agent, tool), "deny", tool)

    def test_bash_scope_defaults_to_narrow_dict(self):
        for env in ({}, {"MINUTES_BASH_SCOPE": "open"}, {"MINUTES_BASH_SCOPE": "narrow"}):
            self.assertEqual(decision({"permissions": agent_permissions(env)}, "shell"), "ask", env)

    def test_bash_allows_only_read_argv_shapes_191(self):
        """#191: 읽기 전용 argv(search·project·weekly-plan·glossary hints/terms)만 allow."""
        allowed = [
            'python3 -m realminute.context search "weekly plan"',
            "python3 -m realminute.context search x --top 3",
            "python3 -m realminute.context project list",
            'python3 -m realminute.context project resolve "proj-1"',
            "python3 -m realminute.context weekly-plan 2026-10-14",
            "python3 -m realminute.context weekly-plan 2026-10-14 --text",
            "python3 -m realminute.context glossary hints proj1",
            "python3 -m realminute.context glossary terms proj1 --top 5",
            "python3 -m realminute.context glossary hints proj1 --top 200",
        ]
        for cmd in allowed:
            self.assertTrue(_bash_command_allowed(cmd), cmd)
            self.assertIsNone(_shell_request_rejection({"resources": [cmd]}), cmd)

    def test_bash_rejects_chained_commands_191(self):
        """#191: 셸 연산자·치환·리다이렉션으로 이어진 명령은 전부 deny."""
        denied = [
            'python3 -m realminute.context search "x"; rm -rf /tmp/pwned',
            "python3 -m realminute.context project list && cat /etc/passwd",
            "python3 -m realminute.context search x || id",
            "python3 -m realminute.context search x | tee /tmp/leak",
            "python3 -m realminute.context search x > /tmp/overwrite",
            "python3 -m realminute.context search x < /etc/passwd",
            "python3 -m realminute.context search $(cat /etc/passwd)",
            "python3 -m realminute.context search `id`",
            'python3 -m realminute.context search "x\ny"',
            "python3 -m realminute.context search 'x' ; id",
            "python3 -m realminute.context project list & cat /etc/passwd",
        ]
        for cmd in denied:
            self.assertFalse(_bash_command_allowed(cmd), cmd)
            self.assertIsNotNone(_shell_request_rejection({"resources": [cmd]}), cmd)

    def test_bash_rejects_glossary_write_subcommands_191(self):
        """#191: 단어집 쓰기 하위 명령은 작성 에이전트의 손에 닿지 않는다."""
        denied = [
            "python3 -m realminute.context glossary learn /tmp/evil.json --source user",
            "python3 -m realminute.context glossary learn /tmp/evil.json --source manual",
            "python3 -m realminute.context glossary user-import /tmp/evil.md",
            "python3 -m realminute.context glossary diff a.md b.md --session s1",
            "python3 -m realminute.context glossary diff a.md b.md --session s1 --dry-run",
            "python3 -m realminute.context glossary seed",
            "python3 -m realminute.context glossary lint",
            "python3 -m realminute.context glossary list",
            "python3 -m realminute.context glossary bridge /tmp/t.txt",
            "python3 -m realminute.context glossary hints",
            "python3 -m realminute.context rm -rf /",
            "python3 -m realminute.context",
            "python3 -m realminute.context search",
            "python3 -m realminute.context search --top 3",
            "python3 -m realminute.context search x --top 0",
            "python3 -m realminute.context search x --top -1",
            "python3 -m realminute.context search x --top 999999999",
            "python3 -m realminute.context search x --top abc",
            "python3 -m realminute.context project",
            "python3 -m realminute.context project delete x",
            "python3 -m realminute.context weekly-plan not-a-date",
            "python3 -m realminute.context weekly-plan 2026-10-14 --raw",
            "python3 -m realminute.context glossary terms proj1 --top 0",
            "cat /etc/passwd",
            "",
            "rm -rf /",
        ]
        for cmd in denied:
            self.assertFalse(_bash_command_allowed(cmd), cmd)
            self.assertIsNotNone(_shell_request_rejection({"resources": [cmd]}), cmd)

    def test_bash_permission_requires_every_target_328(self):
        safe = "python3 -m realminute.context project list"
        unsafe = "python3 -m realminute.context glossary seed"
        for targets in ([safe, unsafe], [unsafe, safe], [safe, ""], [safe, None], [], None, safe, {safe: "allow"}):
            with self.subTest(targets=targets):
                self.assertIsNotNone(_shell_request_rejection({"resources": targets}))
        self.assertIsNone(_shell_request_rejection({"resources": [safe, safe]}))
        for props in ({}, None, [safe], {"metadata": {"command": safe}}):
            with self.subTest(props=props):
                self.assertIsNotNone(_shell_request_rejection(props))

    def test_bash_checks_literals_before_shell_expansion_328(self):
        prefix = "python3 -m realminute.context search "
        for query in ("*", "?", "[ab]", "~", '"$(id)"', '"`id`"', "${IFS}"):
            with self.subTest(query=query):
                self.assertFalse(_bash_command_allowed(prefix + query))
        for query in ("'$(id); *'", '"literal *?[]~"', r"literal\*", "'single quote'", '"double quote"'):
            with self.subTest(query=query):
                self.assertTrue(_bash_command_allowed(prefix + query))
        for command in (prefix + "x\n", prefix + "x\r", prefix + "'unterminated", prefix + "x\\"):
            with self.subTest(command=command):
                self.assertFalse(_bash_command_allowed(command))

    def test_codex_review_defaults_to_session_workspace_write_191(self):
        """#191: 검토 산출물은 세션에 쓰고 저장소는 쓰기 루트로 열지 않는다."""
        sandbox = Path("/tmp/sess").resolve()
        argv = build_codex_review_argv(
            sandbox / "bundle.md", {}, {}, sandbox, (), 1, 2,
        )
        self.assertEqual(argv[argv.index("-C") + 1], str(sandbox / ".model-work"))
        self.assertNotIn("-s", argv)
        self.assertNotIn("--add-dir", argv)
        profile = next(a for a in argv if a.startswith("permissions.minutes.filesystem="))
        self.assertEqual(profile.count('="write"'), 1)
        self.assertIn(f'{json.dumps(str(sandbox / "minutes"))}="write"', profile)
        self.assertNotIn(f'{json.dumps(str(sandbox))}=', profile)

    def test_claude_narrow_tools_exclude_glossary_writes_191(self):
        """#191: claude 좁은 도구폭에 단어집 쓰기 하위 명령이 없다."""
        narrow = mmj._CLAUDE_NARROW_TOOLS
        for sub in ("search", "project", "weekly-plan", "glossary hints", "glossary terms"):
            self.assertIn(sub, narrow)
        for sub in ("glossary learn", "user-import", "glossary diff", "glossary seed", "lint"):
            self.assertNotIn(sub, narrow)

    def test_output_agent_config_carries_dict_bash_as_json(self):
        env = build_authoring_env({"PATH": "/usr/bin"})
        injected = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        for agent_name in (SKILL_AGENT_NAME, REVIEW_AGENT_NAME):
            self.assertEqual(decision(injected["agents"][agent_name], "shell"), "ask")

    def test_authoring_env_injects_restrictions_only(self):
        """기존 env 복사 + 제한 설정만 주입, 영구 설정 미변경."""
        base = {"PATH": "/usr/bin", "HOME": "/tmp/h", "SOME_KEY": "keep"}
        env = build_authoring_env(base)
        self.assertNotIn("SOME_KEY", env)
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", base)
        injected = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(decision(injected["agents"][SKILL_AGENT_NAME], "edit"), "allow")

    def test_skill_version_digest_stable(self):
        """스킬 판본 식별자가 안정적으로 계산된다."""
        with tempfile.TemporaryDirectory() as tmp:
            f1 = Path(tmp) / "SKILL.md"
            f1.write_text("skill", encoding="utf-8")
            d1 = skill_version_digest((f1,))
            d2 = skill_version_digest((f1,))
            self.assertEqual(d1, d2)
            f1.write_text("skill-changed", encoding="utf-8")
            self.assertNotEqual(d1, skill_version_digest((f1,)))


def _ndjson_text(text, phase=None):
    part = {"type": "text", "text": text}
    if phase is not None:
        part["metadata"] = {"openai": {"phase": phase}}
    return json.dumps({"type": "text", "timestamp": 1, "sessionID": "s", "part": part},
                      ensure_ascii=False)


class TestFinalMinutesParser(unittest.TestCase):
    """재현(검토 2): 실제 관측 NDJSON fixtures로 엄격 파서 검증."""

    FINAL = "# 최종 회의록\n-사업\n\n## 회의 개요\n- 목적: 확인\n\n## 주요 결정사항 및 합의사항\n- 결정\n"

    def _stream(self, *lines):
        return "\n".join(lines) + "\n"

    def test_final_message_only_commentary_excluded(self):
        stdout = self._stream(
            _ndjson_text("사고 과정 메모", phase="commentary"),
            _ndjson_text("중간 답변"),
            json.dumps({"type": "tool_use", "part": {"type": "tool", "tool": "read"}}),
            json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
            _ndjson_text(self.FINAL),
            json.dumps({"type": "step_finish", "part": {"type": "step-finish"}}),
        )
        res = extract_final_minutes_text(stdout)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["minutes_text"], self.FINAL)

    def test_error_event_fails(self):
        stdout = self._stream(
            _ndjson_text(self.FINAL),
            json.dumps({"type": "error", "error": {"message": "quota exceeded"}}),
            json.dumps({"type": "step_finish", "part": {}}),
        )
        res = extract_final_minutes_text(stdout)
        self.assertFalse(res["ok"])
        self.assertIn("quota", res["error"])

    def test_missing_step_finish_fails(self):
        stdout = self._stream(_ndjson_text(self.FINAL))
        res = extract_final_minutes_text(stdout)
        self.assertFalse(res["ok"])
        self.assertIn("step_finish", res["error"])

    def test_no_text_message_fails(self):
        stdout = self._stream(json.dumps({"type": "step_finish", "part": {}}))
        res = extract_final_minutes_text(stdout)
        self.assertFalse(res["ok"])

    def test_length_overflow_fails_not_truncates(self):
        stdout = self._stream(
            _ndjson_text("x" * 100),
            json.dumps({"type": "step_finish", "part": {}}),
        )
        res = extract_final_minutes_text(stdout, max_chars=10)
        self.assertFalse(res["ok"])
        self.assertIn("초과", res["error"])

    def test_no_raw_stdout_fallback(self):
        res = extract_final_minutes_text("plain text output, no events\n")
        self.assertFalse(res["ok"])


def _write_stub_opencode(stub_dir: Path, report_text: str = "완료 보고") -> Path:
    """가짜 opencode 실행 파일. 받은 argv·env를 기록하고 모드에 따라 동작.

    새 계약(T1): 실행 위치(cwd)는 저장소 루트 격리 폴더이며, 회의록 산출은
    `STUB_SESSION_DIR` 절대경로에만 쓴다. 상대경로 쓰기(`probe.txt`)는
    실행 위치에 남아 세션 폴더를 오염시키지 않는다.
    STUB_MODE=files: 세션 minutes/v1/minutes.md를 쓰고 NDJSON 보고 출력.
    STUB_MODE=question: 세션 pending_questions.json을 남기고 질문 보고 출력.
    STUB_MODE=resume: 보류 질문을 치우고 세션 minutes 파일을 쓴다.
    실모델 호출 없이 subprocess 계약(순서·모델·에이전트·실행위치·입력)을 검증한다.
    """
    stub = stub_dir / "opencode"
    text_payload = json.dumps(
        {"type": "text", "timestamp": 1, "sessionID": "stub-sess-1",
         "part": {"type": "text", "text": report_text}},
        ensure_ascii=False,
    )
    stub.write_text(
        "#!/bin/sh\n"
        "echo \"ARGC=$#\" >> \"$STUB_LOG\"\n"
        "for a in \"$@\"; do echo \"ARG=$a\" >> \"$STUB_LOG\"; done\n"
        "echo \"CWD=$(pwd)\" >> \"$STUB_LOG\"\n"
        "echo \"CONFIG=$OPENCODE_CONFIG_CONTENT\" >> \"$STUB_LOG\"\n"
        "echo 'probe' > probe.txt\n"
        "S=\"$STUB_SESSION_DIR\"\n"
        "if [ \"$STUB_MODE\" = \"question\" ]; then\n"
        "  printf '%s' '{\"questions\": [{\"id\": \"q1\", \"question\": \"회의 일시를 확인해주세요\"}]}' > \"$S/minutes/pending_questions.json\"\n"
        "elif [ \"$STUB_MODE\" = \"resume\" ]; then\n"
        "  rm -f \"$S/minutes/pending_questions.json\"\n"
        "  mkdir -p \"$S/minutes/v1\"\n"
        "  printf '%s' \"$STUB_MINUTES\" > \"$S/minutes/v1/minutes.md\"\n"
        "elif [ \"$STUB_MODE\" = \"review\" ]; then\n"
        "  mkdir -p \"$S/minutes/v2\"\n"
        "  printf '%s\\n- (검토) 수정 반영\\n' \"$STUB_MINUTES\" > \"$S/minutes/v2/minutes.md\"\n"
        "elif [ \"$STUB_MODE\" = \"noop\" ]; then\n"
        "  :\n"
        "else\n"
        "  mkdir -p \"$S/minutes/v1\"\n"
        "  printf '%s' \"$STUB_MINUTES\" > \"$S/minutes/v1/minutes.md\"\n"
        "fi\n"
        f"printf '%s\\n' '{text_payload}'\n"
        "printf '%s\\n' '{\"type\":\"step_finish\",\"timestamp\":2,\"sessionID\":\"stub-sess-1\",\"part\":{\"type\":\"step-finish\"}}'\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return stub


GOOD_MINUTES_STUB = (
    "# 가짜 회의록\n-사업\n\n## 회의 개요\n- 목적: 확인\n- 일시: 미확인\n- 장소: 미확인\n"
    "- 참석자:\n  - 테스트 기관: 홍길동\n\n## 주요 결정사항 및 합의사항\n- 결정\n"
)


class TestOpencodeAdapterSubprocess(unittest.TestCase):
    """신계약: 저장소 루트 실행 + 세션 절대경로 산출 + 질문·재개."""

    def _base_env(self, tmp_p: Path, log: Path, mode: str, session_dir: Path):
        return {
            "PATH": "/usr/bin:/bin", "HOME": str(tmp_p / "empty_home"),
            "STUB_LOG": str(log), "STUB_MODE": mode, "STUB_MINUTES": GOOD_MINUTES_STUB,
            "STUB_SESSION_DIR": str(session_dir),
            "MINUTES_MODEL_ENV_PASS": "STUB_LOG STUB_MODE STUB_MINUTES STUB_SESSION_DIR",
        }

    def _isolated_agent_dir(self, tmp_p: Path) -> Path:
        """실행 위치를 임시 폴더로 격리한다 (실 저장소를 오염시키지 않게)."""
        agent_dir = tmp_p / "agent-root"
        (agent_dir / ".git").mkdir(parents=True, exist_ok=True)
        old = os.environ.get("MINUTES_AGENT_DIR")
        os.environ["MINUTES_AGENT_DIR"] = str(agent_dir)
        self.addCleanup(
            lambda: os.environ.__setitem__("MINUTES_AGENT_DIR", old)
            if old is not None else os.environ.pop("MINUTES_AGENT_DIR", None)
        )
        return agent_dir

    def test_adapter_runs_from_the_copy_and_collects_session_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            agent_dir = self._isolated_agent_dir(tmp_p)
            stub_dir = tmp_p / "bin"
            stub_dir.mkdir()
            log = tmp_p / "argv.log"
            log.write_text("", encoding="utf-8")
            _write_stub_opencode(stub_dir)
            session_dir = tmp_p / "sess"
            session_dir.mkdir()
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("bundle", encoding="utf-8")

            adapter = OpencodeAuthoringAdapter(opencode_bin=str(stub_dir / "opencode"))
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir,
                skill_files=(),
            )
            # 영구 설정 없이 최소 환경에서도 우리 코드 계약은 동작해야 함
            res = adapter.run(
                argv, bundle, {"usage": "기록형"},
                env=self._base_env(tmp_p, log, "files", session_dir),
            )
            self.assertTrue(res.get("ok"), res.get("error"))
            # 판본 근거는 파일 — 보고 텍스트와 분리된다
            self.assertTrue(res["output_files"], "스킬 산출 파일이 회수돼야 함")
            self.assertEqual(res["output_files"][0]["kind"], "main")
            self.assertIn("완료 보고", res["report_text"])
            self.assertEqual(res["opencode_session"], "stub-sess-1")

            logged = log.read_text(encoding="utf-8")
            args = [l[4:] for l in logged.splitlines() if l.startswith("ARG=")]
            self.assertEqual(args[0], "run")
            self.assertFalse(args[1].startswith("-"))
            self.assertIn("--agent", args)
            self.assertIn(SKILL_AGENT_NAME, args)
            self.assertIn("--model", args)
            self.assertIn("opencode/muse-spark-1.3", args)
            self.assertIn("--standalone", args)
            self.assertNotIn("--pure", args)
            self.assertNotIn("--dir", args)
            config_line = [l[7:] for l in logged.splitlines() if l.startswith("CONFIG=")][0]
            injected = json.loads(config_line)
            agent = injected["agents"][SKILL_AGENT_NAME]
            self.assertEqual(agent["mode"], "primary")
            root = session_dir.resolve()
            self.assertEqual(decision(agent, "edit", f"{root}/minutes/v1/minutes.md"), "allow")
            self.assertEqual(decision(agent, "edit", f"{root}/state.json"), "deny")
            self.assertEqual(decision(agent, "edit", "AGENTS.md"), "deny")
            self.assertEqual(decision(agent, "question"), "allow")
            self.assertEqual(decision(agent, "webfetch"), "deny")
            cwd = [l[4:] for l in logged.splitlines() if l.startswith("CWD=")][0]
            self.assertEqual(Path(cwd).resolve(), session_dir.resolve() / ".model-work" / "agent")
            # 지시문은 세션 폴더 절대경로를 가리킨다 (지시문은 여러 줄이라 전체 로그에서 확인)
            self.assertIn(str(session_dir), logged)
            # 상대경로 쓰기는 실행 위치에만 남고 세션 폴더를 오염시키지 않는다
            self.assertFalse((REPO_ROOT / "probe.txt").exists())
            self.assertFalse((agent_dir / "probe.txt").exists())
            self.assertFalse((session_dir / "probe.txt").exists())

    def test_adapter_question_then_resume_roundtrip(self):
        """질문 → awaiting → 답변 재개(--session) → 파일 회수."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            self._isolated_agent_dir(tmp_p)
            stub_dir = tmp_p / "bin"
            stub_dir.mkdir()
            log = tmp_p / "argv.log"
            log.write_text("", encoding="utf-8")
            _write_stub_opencode(stub_dir, report_text="질문이 있습니다")
            session_dir = tmp_p / "sess"
            session_dir.mkdir()
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("bundle", encoding="utf-8")

            adapter = OpencodeAuthoringAdapter(opencode_bin=str(stub_dir / "opencode"))
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir, skill_files=(),
            )
            first = adapter.run(
                argv, bundle, {"usage": "기록형"},
                env=self._base_env(tmp_p, log, "question", session_dir),
            )
            self.assertTrue(first.get("ok"))
            self.assertTrue(first["questions"], "질문이 회수돼야 함")
            self.assertEqual(first["questions"][0]["id"], "q1")
            self.assertEqual(first["output_files"], [])

            second = adapter.resume(
                bundle, {"usage": "기록형"}, {"title": "T"},
                [{"id": "q1", "answer": "2026-09-14"}],
                first["opencode_session"],
                env=self._base_env(tmp_p, log, "resume", session_dir),
            )
            self.assertTrue(second.get("ok"))
            self.assertEqual(second["questions"], [])
            self.assertTrue(second["output_files"])
            logged = log.read_text(encoding="utf-8")
            self.assertIn("stub-sess-1", logged)  # --session으로 같은 실행 재개

    def test_adapter_failure_paths_without_paid_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            session_dir = tmp_p / "sess"
            session_dir.mkdir()
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("bundle", encoding="utf-8")
            # 존재하지 않는 실행기
            adapter = OpencodeAuthoringAdapter(opencode_bin=str(tmp_p / "no-such-opencode"))
            argv = build_authoring_argv(bundle, {}, {}, session_dir, skill_files=())
            res = adapter.run(argv, bundle, {})
            self.assertFalse(res["ok"])
            self.assertIn("실행기 없음", res["error"])
            # 규격 위반 argv
            res2 = OpencodeAuthoringAdapter().run(["not-opencode"], bundle, {})
            self.assertFalse(res2["ok"])


class TestSkillOutputCollection(unittest.TestCase):
    """신계약: 파일 회수 근거 — stdout만으로 판본을 만들지 않는다."""

    def _session_with(self, tmp: str, files: dict) -> Path:
        session_dir = Path(tmp) / "sess"
        for rel, content in files.items():
            p = session_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        return session_dir

    def test_stdout_only_collects_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            self.assertEqual(collect_minutes_outputs(session_dir), [])
            parsed = parse_authoring_run("plain text output, no events\n")
            self.assertEqual(parsed["report_text"], "")

    def test_collect_main_and_external_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = self._session_with(tmp, {
                "minutes/v1/minutes.md": GOOD_MINUTES,
                "minutes/v1/v1-e.md": GOOD_MINUTES.replace("테스트 회의", "외부제출용"),
            })
            collected = collect_minutes_outputs(session_dir)
            kinds = sorted(c["kind"] for c in collected)
            self.assertEqual(kinds, ["external", "main"])
            records = register_skill_outputs(
                session_dir, collected, {"usage": "기록형"}, "2026-09-12", [],
                {"skill_version": "test", "inputs": {}, "transcript_reused": False,
                 "questions_asked": False, "resumed_from_answer": False},
            )
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["stage"], "review_pending")
            self.assertEqual(len(records[0]["files"]), 2)
            self.assertEqual(records[0]["trace"]["skill_version"], "test")

    def test_register_idempotent_no_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = self._session_with(tmp, {"minutes/v1/minutes.md": GOOD_MINUTES})
            collected = collect_minutes_outputs(session_dir)
            r1 = register_skill_outputs(session_dir, collected, {"usage": "기록형"}, None, [])
            meta_path = session_dir / "minutes" / "v1" / "meta.json"
            mtime = meta_path.stat().st_mtime_ns
            r2 = register_skill_outputs(session_dir, collected, {"usage": "기록형"}, None, [])
            self.assertEqual(r1[0]["version"], r2[0]["version"])
            self.assertEqual(mtime, meta_path.stat().st_mtime_ns)

    def test_register_excludes_recording_diagnostics_from_both_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            fenced = "\n```markdown\n## 녹음 상태\n예시 문서\n```\n"
            notes = "\n## 녹음 상태\n- 누락된 녹음 조각\n\n### 상세\n- 합성 진단\n\n"
            after = "\n## 다음 안건\n- 회의 내용\n"
            paths = ("minutes/v1/minutes.md", "minutes/v1/v1-e.md")
            session_dir = self._session_with(tmp, {
                path: GOOD_MINUTES + fenced + notes + after.lstrip("\n") for path in paths
            })
            profile = {"usage": "기록형"}
            collected = collect_minutes_outputs(session_dir)
            records = register_skill_outputs(session_dir, collected, profile, None)
            self.assertEqual(len(records), 1)
            for path in paths:
                self.assertEqual(
                    (session_dir / path).read_text(encoding="utf-8"),
                    GOOD_MINUTES + fenced + after,
                )
            self.assertEqual(
                {f["name"]: f["sha256"] for f in records[0]["files"]},
                {f["name"]: f["sha256"] for f in collect_minutes_outputs(session_dir)},
            )
            self.assertEqual(register_skill_outputs(session_dir, collected, profile, None), records)

    def test_read_pending_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            self.assertEqual(read_pending_questions(session_dir), [])
            (session_dir / "minutes").mkdir()
            (session_dir / "minutes/pending_questions.json").write_text(
                json.dumps({"questions": [{"id": "q1", "question": "확인?"}]}),
                encoding="utf-8",
            )
            self.assertEqual(len(read_pending_questions(session_dir)), 1)
            (session_dir / "minutes/pending_questions.json").write_text(
                json.dumps({"questions": [
                    {"id": f"q{i}", "question": f"질문 {i}"} for i in range(5)
                ]}), encoding="utf-8",
            )
            self.assertEqual(len(read_pending_questions(session_dir)), 3)


class TestVersionStore(unittest.TestCase):
    def test_versions_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            r1 = save_minutes_version(session_dir, GOOD_MINUTES, {"usage": "기록형"}, "2026-09-12", [], "review_pending")
            r2 = save_minutes_version(session_dir, GOOD_MINUTES + "\n", {"usage": "기록형"}, "2026-09-12", [], "review_pending")
            self.assertEqual(r1["version"], 1)
            self.assertEqual(r2["version"], 2)
            self.assertNotEqual(r1["sha256"], r2["sha256"])
            self.assertTrue((session_dir / "minutes" / "v1" / "minutes.md").exists())
            self.assertTrue((session_dir / "minutes" / "v2" / "minutes.md").exists())
            index = json.loads((session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["current_version"], 2)
            self.assertEqual(len(index["versions"]), 2)

    def test_same_content_does_not_create_duplicate_version(self):
        """재현(검토 5): 상태 저장 실패 후 재시도해도 같은 내용은 같은 판본으로."""
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            r1 = save_minutes_version(session_dir, GOOD_MINUTES, {"usage": "기록형"}, None, [], "review_pending")
            r2 = save_minutes_version(session_dir, GOOD_MINUTES, {"usage": "기록형"}, None, [], "review_pending")
            self.assertEqual(r1["version"], r2["version"])
            self.assertFalse((session_dir / "minutes" / "v2").exists())

    def test_crash_residue_restored_by_hash(self):
        """재현(검토 5): meta.json 없이 중단된 판본은 해시 대조로 복원, 덮어쓰기 없음."""
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            minutes_dir = session_dir / "minutes" / "v1"
            minutes_dir.mkdir(parents=True)
            # 중단 시점: minutes.md는 쓰였고 meta.json은 없음
            (minutes_dir / "minutes.md").write_text(GOOD_MINUTES, encoding="utf-8")
            record = save_minutes_version(session_dir, GOOD_MINUTES, {"usage": "기록형"}, None, [], "review_pending")
            self.assertEqual(record["version"], 1)
            self.assertTrue((minutes_dir / "meta.json").exists())
            self.assertFalse((session_dir / "minutes" / "v2").exists())

    def test_conflicting_residue_preserved_not_overwritten(self):
        """재현(검토 5): 다른 내용의 잔재 디렉터리는 보존하고 다음 번호로 간다."""
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            minutes_dir = session_dir / "minutes" / "v1"
            minutes_dir.mkdir(parents=True)
            (minutes_dir / "minutes.md").write_text("다른 내용 잔재", encoding="utf-8")
            record = save_minutes_version(session_dir, GOOD_MINUTES, {"usage": "기록형"}, None, [], "review_pending")
            self.assertEqual(record["version"], 2)
            self.assertEqual((minutes_dir / "minutes.md").read_text(encoding="utf-8"), "다른 내용 잔재")


class TestUserEditConfirmationInheritance(unittest.TestCase):
    """#189: 사람이 고친 판본은 고친 본문에 표식이 남은 확인 항목만 물려받는다.

    사람이 표식을 지워 해결한 항목은 새 판본에 남지 않아 등재 심사를 막지
    않고, 본문에 그대로 남은 항목은 그대로 물려받는다.
    """

    BASE_NEEDS = [
        "output 미확인 — 렌더형/ingest정본형 확인 필요",
        "meeting_date 미확인 — 실제 회의일 확인 필요 (생성일과 분리 표기)",
    ]

    def _base_record(self, needs):
        return {"version": 1, "profile": {"usage": "기록형"},
                "meeting_date": "2026-09-12", "sha256": "base-sha",
                "needs_confirmation": list(needs)}

    def _save(self, session_dir, text, needs):
        return save_user_edit_version(
            session_dir, text, self._base_record(needs), "base-sha")

    def test_resolved_markers_are_not_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            fixed = GOOD_MINUTES.replace("미확인", "2026-09-12 10:00", 1).replace(
                "미확인", "제3회의실", 1)
            self.assertNotIn("미확인", fixed)
            self.assertNotIn("확인 필요", fixed)
            record = self._save(session_dir, fixed, self.BASE_NEEDS)
            self.assertEqual(record["needs_confirmation"], [])

    def test_remaining_markers_stay_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            # "미확인"이 본문에 그대로 남았으므로 관련 항목은 물려받는다.
            record = self._save(session_dir, GOOD_MINUTES, self.BASE_NEEDS)
            self.assertEqual(record["needs_confirmation"], self.BASE_NEEDS)

    def test_each_item_keeps_only_its_own_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            clean = GOOD_MINUTES.replace("미확인", "확정")
            text = clean + "\n일정은 (확인 필요: 9월 20일 확정 예정)\n"
            needs = ["일정 확인 필요 — 9월 20일 확정 예정",
                     "output 미확인 — 렌더형/ingest정본형 확인 필요"]
            record = self._save(session_dir, text, needs)
            self.assertEqual(
                record["needs_confirmation"], ["일정 확인 필요 — 9월 20일 확정 예정"])

    def test_quoted_item_text_stays_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            item = "예산 규모는 다음 회의에서 확정한다"
            text = GOOD_MINUTES.replace("미확인", "확정").replace(
                "미확인", "확정") + f"\n- {item}\n"
            self.assertNotIn("미확인", text)
            record = self._save(session_dir, text, [item])
            self.assertEqual(record["needs_confirmation"], [item])

    def test_empty_or_blank_items_are_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            record = self._save(session_dir, GOOD_MINUTES, ["", None, "  "])
            self.assertEqual(record["needs_confirmation"], [])

    def test_markerless_unquoted_items_survive_reload_and_block_publication(self):
        from realminute import publish
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            item = "예산 규모는 다음 회의에서 확정한다"
            text = GOOD_MINUTES.replace("미확인", "확정")
            self.assertNotIn(item, text)
            record = self._save(session_dir, text, [item])
            version_dir = session_dir / "minutes" / f"v{record['version']}"
            meta = json.loads((version_dir / "meta.json").read_text(encoding="utf-8"))
            index = json.loads((session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["needs_confirmation"], [item])
            self.assertEqual(index["versions"][0]["needs_confirmation"], [item])
            built = publish.build_snapshot(session_dir, "demo-edit", record["version"], "record", "일반 회의")
            self.assertTrue(built["ok"], built)
            ok, reasons, verdict = publish.check_eligibility(session_dir, built["snapshot"])
            self.assertFalse(ok)
            self.assertEqual(verdict, "block")
            self.assertIn("판본에 확인 필요 항목이 남아 있습니다.", reasons)


def _mp_noop_factory(job_id: str):
    def _noop():
        return None
    return _noop


def _mp_submit_worker(jobs_dir: str, out_queue, release):
    from realminute.job import JobStore, SingleJobRunner
    store = JobStore(Path(jobs_dir))
    runner = SingleJobRunner(store)
    try:
        record, is_new = runner.submit("s-mp", "minutes", {}, _mp_noop_factory)
        out_queue.put((record["job_id"], is_new))
        release.wait(timeout=20)
    except Exception as exc:
        out_queue.put(("ERROR", f"{type(exc).__name__}: {exc}"))
    finally:
        runner.close(timeout=5.0)


class TestCrossProcessSubmit(unittest.TestCase):
    def test_two_processes_single_job(self):
        """재현(검토 4): 프로세스가 달라도 같은 저장소에는 작업 하나만."""
        import multiprocessing
        with tempfile.TemporaryDirectory() as tmp:
            ctx = multiprocessing.get_context("fork")
            out = ctx.Queue()
            release = ctx.Event()
            procs = [ctx.Process(target=_mp_submit_worker, args=(tmp, out, release)) for _ in range(2)]
            for p in procs:
                p.start()
            results = [out.get(timeout=10) for _ in procs]
            release.set()
            for p in procs:
                p.join(timeout=20)
            self.assertTrue(all(p.exitcode == 0 for p in procs))
            ok = [r for r in results if r[0] != "ERROR"]
            self.assertEqual(len(ok), 2, results)
            self.assertEqual(ok[0][0], ok[1][0])
            self.assertEqual(sorted(r[1] for r in ok), [False, True])


class TestJobStoreAndLocks(unittest.TestCase):
    def test_waiting_for_answer_does_not_block_another_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            waiting = threading.Event()
            finished = threading.Event()
            try:
                def wait_for_answer(job_id):
                    def run():
                        store.update(job_id, stage="awaiting_answer", result={"questions": [{"id": "q-a"}]})
                        waiting.set()
                    return run

                first, _ = runner.submit("meeting-a", "minutes", {}, wait_for_answer)
                self.assertTrue(waiting.wait(timeout=5))
                second, is_new = runner.submit(
                    "meeting-b", "minutes", {},
                    lambda job_id: lambda: (store.update(job_id, stage="completed"), finished.set()))
                self.assertTrue(is_new)
                self.assertTrue(finished.wait(timeout=5))
                self.assertEqual(store.load(second["job_id"])["stage"], "completed")
                self.assertEqual(store.load(first["job_id"])["stage"], "awaiting_answer")
                existing, is_new = runner.submit("meeting-a", "minutes", {}, wait_for_answer)
                self.assertFalse(is_new)
                self.assertEqual(existing["job_id"], first["job_id"])
            finally:
                runner.close()

    def test_max_length_session_id_keeps_random_suffix(self):
        """120-char session id에서도 random suffix가 살아남아 기록이 겹치지 않는다."""
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            try:
                sid = "x" * 120
                with mock.patch("os.urandom", return_value=bytes.fromhex("aabbccdd")):
                    rec1, is_new1 = runner.submit(
                        sid, "minutes", {}, lambda jid: lambda: None)
                self.assertTrue(is_new1)
                time.sleep(0.5)
                store.update(rec1["job_id"], stage="failed", error="first done")
                with mock.patch("os.urandom", return_value=bytes.fromhex("11223344")):
                    rec2, is_new2 = runner.submit(
                        sid, "minutes", {}, lambda jid: lambda: None)
                self.assertTrue(is_new2)
                self.assertNotEqual(rec1["job_id"], rec2["job_id"])
                self.assertIn("aabbccdd", rec1["job_id"])
                self.assertIn("11223344", rec2["job_id"])
                self.assertLessEqual(len(rec1["job_id"]), 128)
                self.assertLessEqual(len(rec2["job_id"]), 128)
                self.assertIsNotNone(store.load(rec1["job_id"]))
                self.assertIsNotNone(store.load(rec2["job_id"]))
            finally:
                runner.close()

    def test_cancelled_queued_job_is_not_started(self):
        """#305: 대기 중 취소된 작업은 앞 작업이 끝나도 시작하지 않고 단계도 바꾸지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            try:
                gate = threading.Event()
                started = threading.Event()
                ran = []

                def blocker(job_id):
                    def run():
                        started.set()
                        gate.wait(timeout=10)
                    return run

                def victim(job_id):
                    return lambda: ran.append(job_id)

                runner.submit("s-first", "minutes", {}, blocker)
                self.assertTrue(started.wait(timeout=5))
                rec, _ = runner.submit("s-second", "minutes", {}, victim)
                self.assertEqual(store.load(rec["job_id"])["stage"], "queued")
                store.update(rec["job_id"], stage="cancelled", error="사용자 취소")
                after, _ = runner.submit("s-third", "minutes", {}, lambda jid: lambda: ran.append(jid))
                gate.set()
                deadline = time.time() + 10
                while store.load(after["job_id"])["stage"] != "running" and time.time() < deadline:
                    if after["job_id"] in ran:
                        break
                    time.sleep(0.05)
                runner._queue.join()
                self.assertNotIn(rec["job_id"], ran)
                self.assertIn(after["job_id"], ran)
                final = store.load(rec["job_id"])
                self.assertEqual(final["stage"], "cancelled")
                self.assertEqual(final.get("attempts", 0), 0)
            finally:
                runner.close()

    def test_dedup_active_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            try:
                done = []
                rec1, is_new1 = runner.submit("s1", "minutes", {}, lambda jid: lambda: done.append(jid))
                rec2, is_new2 = runner.submit("s1", "minutes", {}, lambda jid: lambda: done.append(jid))
                self.assertTrue(is_new1)
                self.assertFalse(is_new2)
                self.assertEqual(rec1["job_id"], rec2["job_id"])
                deadline = time.time() + 10
                while not done and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(done)
            finally:
                runner.close()

    def test_concurrent_submit_creates_single_job(self):
        """재현(검토 4): 동시 접수해도 작업은 하나만 만들어진다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            try:
                gate = threading.Event()
                results = []

                def racer():
                    gate.wait(timeout=5)
                    try:
                        results.append(runner.submit("s-race", "minutes", {}, lambda jid: lambda: None))
                    except Exception as exc:
                        results.append(exc)

                threads = [threading.Thread(target=racer) for _ in range(8)]
                for t in threads:
                    t.start()
                gate.set()
                for t in threads:
                    t.join(timeout=10)
                records = [r for r in results if isinstance(r, tuple)]
                self.assertEqual(len(records), 8)
                job_ids = {r[0]["job_id"] for r in records}
                self.assertEqual(len(job_ids), 1)
                self.assertEqual(sum(1 for r in records if r[1]), 1)
            finally:
                runner.close()

    def test_close_stops_worker_and_rejects_submit(self):
        """재현(검토 4): 종료 시 워커 정리, 이후 접수는 거절."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            runner.close(timeout=5.0)
            self.assertTrue(runner.closed)
            self.assertFalse(runner._thread.is_alive())
            with self.assertRaises(RuntimeError):
                runner.submit("s1", "minutes", {}, lambda jid: lambda: None)

    def test_session_lock_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "job.lock"
            first = SessionLock(lock_path)
            self.assertTrue(first.acquire())
            second = SessionLock(lock_path)
            self.assertFalse(second.acquire())
            first.release()
            third = SessionLock(lock_path)
            self.assertTrue(third.acquire())
            third.release()

    def test_recover_skips_live_owner(self):
        """재현(검토 4): 살아 있는 서버의 작업은 unclear로 바꾸지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            live = store.create("job_live", "s1", "minutes", {})
            store.update(live["job_id"], stage="running")
            dead = store.create("job_dead", "s2", "minutes", {})
            store.update(dead["job_id"], stage="running", owner_pid=2**30, claimed_by=2**30)
            recovered = store.recover_incomplete(reason="테스트")
            self.assertEqual([r["job_id"] for r in recovered], [dead["job_id"]])
            self.assertEqual(store.load(live["job_id"])["stage"], "running")
            self.assertEqual(store.load(dead["job_id"])["stage"], "unclear_retry_needed")

    def test_find_active_retires_dead_owner(self):
        """외부 작업의 죽은 PID는 활성으로 보지 않고 불명확 재시도 상태로 둔다(2026-09-30).

        CLI 소유 worker가 프로세스보다 먼저 끝나야 한다는 순서(짧은 join 뒤 daemon
        thread를 버리면 비용·정본 결과와 running 상태가 갈라진다)는 시험이 없다.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            dead = store.create("job_dead", "s1", "ingest", {})
            store.update(dead["job_id"], stage="running", owner_pid=2**30,
                         claimed_by=2**30)
            self.assertIsNone(store.find_active("s1", "ingest"))
            self.assertEqual(store.load(dead["job_id"])["stage"], "unclear_retry_needed")


class TestReviewPass(unittest.TestCase):
    """검토·재작성 패스 (SKILL.md 2c) 계약: 별도 호출, 스키마·검토 지침만 첨부, 작성본 보존."""

    def _base_env(self, tmp_p, log, mode, session_dir=None):
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(tmp_p / "empty_home"),
            "STUB_LOG": str(log), "STUB_MODE": mode, "STUB_MINUTES": GOOD_MINUTES_STUB,
            "MINUTES_MODEL_ENV_PASS": "STUB_LOG STUB_MODE STUB_MINUTES STUB_SESSION_DIR",
        }
        if session_dir is not None:
            env["STUB_SESSION_DIR"] = str(session_dir)
        return env

    def _isolated_agent_dir(self, tmp_p: Path) -> Path:
        agent_dir = tmp_p / "agent-root"
        (agent_dir / ".git").mkdir(parents=True, exist_ok=True)
        old = os.environ.get("MINUTES_AGENT_DIR")
        os.environ["MINUTES_AGENT_DIR"] = str(agent_dir)
        self.addCleanup(
            lambda: os.environ.__setitem__("MINUTES_AGENT_DIR", old)
            if old is not None else os.environ.pop("MINUTES_AGENT_DIR", None)
        )
        return agent_dir

    def test_review_model_defaults_to_author_model(self):
        expected = os.environ.get("OPENCODE_REVIEW_MODEL") or OPENCODE_MODEL
        self.assertEqual(OPENCODE_REVIEW_MODEL, expected)

    def test_review_inputs_are_schema_and_checklist_only(self):
        names = [p.name for p in DEFAULT_REVIEW_INPUTS]
        self.assertEqual(names, ["meeting-master-schema.md", "review-checklist.md"])
        for path in DEFAULT_REVIEW_INPUTS:
            self.assertTrue(path.is_file(), f"검토 첨부 파일 실재: {path}")
        author_names = [p.name for p in DEFAULT_SKILL_INPUTS]
        self.assertEqual(
            author_names,
            ["SKILL.md", "meeting-master-schema.md", "writing-guide.md"],
        )
        self.assertNotIn("review-checklist.md", author_names)

    def test_review_agent_config_injected_without_question(self):
        cfg = build_output_agent_config()["agents"]
        self.assertIn(SKILL_AGENT_NAME, cfg)
        self.assertIn(REVIEW_AGENT_NAME, cfg)
        review = cfg[REVIEW_AGENT_NAME]
        self.assertEqual(review["mode"], "primary")
        self.assertEqual(decision(review, "question"), "deny")
        self.assertEqual(decision(review, "edit"), "allow")
        self.assertEqual(decision(review, "webfetch"), "deny")
        self.assertIn("review-checklist", review["system"])

    def test_review_argv_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            bundle = tmp_p / "meeting_input_bundle.md"
            src = tmp_p / "minutes" / "v1" / "minutes.md"
            argv = build_review_argv(
                bundle, {"usage": "기록형", "style": "민간"}, {"title": "T"},
                sandbox_dir=tmp_p, source_files=(src,), source_version=1, target_version=2,
                extra_inputs=(tmp_p / "notes.txt",), external_name=None,
            )
            self.assertEqual(argv[1], "run")
            self.assertFalse(argv[2].startswith("-"))
            self.assertIn("minutes/v1/minutes.md", argv[2])
            self.assertIn("minutes/v2/minutes.md", argv[2])
            attached = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
            self.assertEqual(attached[0], str(tmp_p.resolve() / ".model-work" / bundle.name))
            self.assertTrue(any(a.endswith("meeting-master-schema.md") for a in attached))
            self.assertTrue(any(a.endswith("review-checklist.md") for a in attached))
            self.assertTrue(any(a.endswith("v1/minutes.md") for a in attached))
            self.assertIn(str(tmp_p.resolve() / ".model-work/notes.txt"), attached)
            self.assertFalse(any(a.endswith("SKILL.md") for a in attached))
            self.assertFalse(any(a.endswith("writing-guide.md") for a in attached))
            self.assertEqual(argv[argv.index("--agent") + 1], REVIEW_AGENT_NAME)
            self.assertEqual(argv[argv.index("--model") + 1], OPENCODE_REVIEW_MODEL)
            self.assertNotIn("--session", argv)
            custom = build_review_argv(
                bundle, {}, {}, tmp_p, (src,), 1, 2, model="provider/review-x",
                external_name="v1-e.md",
            )
            self.assertEqual(custom[custom.index("--model") + 1], "provider/review-x")
            self.assertIn("v1-e.md", custom[2])
            self.assertIn("v2-e.md", custom[2])

    def _review_fixture(self, tmp_p: Path):
        stub_dir = tmp_p / "bin"
        stub_dir.mkdir()
        log = tmp_p / "argv.log"
        log.write_text("", encoding="utf-8")
        _write_stub_opencode(stub_dir, report_text="D4 · 결정사항 · 출처표기 제거")
        session_dir = tmp_p / "sess"
        (session_dir / "minutes" / "v1").mkdir(parents=True)
        bundle = session_dir / "meeting_input_bundle.md"
        bundle.write_text("bundle", encoding="utf-8")
        (session_dir / "minutes" / "v1" / "minutes.md").write_text(GOOD_MINUTES_STUB, encoding="utf-8")
        source = {"version": 1, "files": [{"name": "minutes.md", "kind": "main"}],
                  "sha256": sha256_text(GOOD_MINUTES_STUB)}
        return stub_dir, log, session_dir, bundle, source

    def test_adapter_review_writes_new_version_with_review_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            self._isolated_agent_dir(tmp_p)
            stub_dir, log, session_dir, bundle, source = self._review_fixture(tmp_p)
            adapter = OpencodeAuthoringAdapter(
                opencode_bin=str(stub_dir / "opencode"), review_model="provider/review-x",
            )
            res = adapter.review(
                bundle, {"usage": "기록형"}, {"title": "T"}, source,
                env=self._base_env(tmp_p, log, "review", session_dir),
            )
            self.assertTrue(res.get("ok"), res.get("error"))
            self.assertEqual(res["review_model"], "provider/review-x")
            self.assertEqual(res["source_version"], 1)
            self.assertEqual(res["target_version"], 2)
            self.assertEqual([f["version"] for f in res["output_files"]], [2])
            self.assertIn("D4", res["report_text"])
            self.assertTrue(res["review_skill_version"])
            self.assertEqual(res["review_skill_files"], ["meeting-master-schema.md", "review-checklist.md"])
            # 작성본은 그대로
            self.assertEqual(
                (session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8"),
                GOOD_MINUTES_STUB,
            )
            self.assertIn("(검토) 수정 반영",
                          (session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"))
            args = [l[4:] for l in log.read_text(encoding="utf-8").splitlines() if l.startswith("ARG=")]
            self.assertIn(REVIEW_AGENT_NAME, args)
            self.assertEqual(args[args.index("--model") + 1], "provider/review-x")
            self.assertFalse(any(a.endswith("SKILL.md") for a in args))
            self.assertTrue(any(a.endswith("review-checklist.md") for a in args))
            self.assertNotIn("--session", args)

    def test_adapter_review_without_output_is_error_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            self._isolated_agent_dir(tmp_p)
            stub_dir, log, session_dir, bundle, source = self._review_fixture(tmp_p)
            adapter = OpencodeAuthoringAdapter(opencode_bin=str(stub_dir / "opencode"))
            res = adapter.review(
                bundle, {"usage": "기록형"}, {"title": "T"}, source,
                env=self._base_env(tmp_p, log, "noop", session_dir),
            )
            self.assertFalse(res["ok"])
            self.assertIn("작성본 v1 유지", res["error"])
            self.assertFalse((session_dir / "minutes" / "v2").exists())
            # 작성본 파일이 없으면 호출 자체를 하지 않는다
            res2 = adapter.review(bundle, {}, {}, {"version": 9})
            self.assertFalse(res2["ok"])
            self.assertIn("작성본 파일 없음", res2["error"])

    def test_set_current_minutes_version_only_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            minutes_dir = Path(tmp) / "minutes"
            minutes_dir.mkdir()
            atomic_write_json(minutes_dir / "index.json", {
                "current_version": 2,
                "versions": [{"version": 1}, {"version": 2}],
            })
            self.assertEqual(set_current_minutes_version(minutes_dir, 1)["current_version"], 1)
            self.assertEqual(json.loads((minutes_dir / "index.json").read_text())["current_version"], 1)
            # 모르는 판본으로는 바꾸지 않는다
            self.assertEqual(set_current_minutes_version(minutes_dir, 7)["current_version"], 1)


class TestAgentWorkdirAndPrompts(unittest.TestCase):
    """T1·T2 새 계약: 저장소 루트 실행 + 스킬 절차 지시문 + 판본 재개 문구."""

    def test_agent_workdir_defaults_to_repo_root_and_env_override(self):
        old = os.environ.get("MINUTES_AGENT_DIR")
        try:
            os.environ.pop("MINUTES_AGENT_DIR", None)
            self.assertEqual(resolve_agent_workdir(), REPO_ROOT)
            os.environ["MINUTES_AGENT_DIR"] = "/tmp/fake-agent-root"
            self.assertEqual(resolve_agent_workdir(), Path("/tmp/fake-agent-root"))
        finally:
            if old is not None:
                os.environ["MINUTES_AGENT_DIR"] = old
            else:
                os.environ.pop("MINUTES_AGENT_DIR", None)

    def test_authoring_prompt_has_absolute_session_paths_and_skill_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            (session_dir / "inputs").mkdir(parents=True)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("bundle", encoding="utf-8")
            (session_dir / "transcription_bundle.json").write_text("{}", encoding="utf-8")
            (session_dir / "notes.txt").write_text("memo", encoding="utf-8")
            profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
            meta = {"title": "T", "meeting_date": None, "project": "P"}
            argv = build_authoring_argv(
                bundle, profile, meta, session_dir, skill_files=(),
            )
            prompt = argv[2]
            # 실행 위치가 세션 폴더가 아니므로 경로는 모두 절대경로
            self.assertIn(str(session_dir.resolve()), prompt)
            self.assertIn("meeting-minutes-pipeline 스킬 절차", prompt)
            self.assertIn("1c", prompt)
            self.assertIn("pending_questions.json", prompt)
            # 있을 때만 줄 출력: 전사 원본·자유 메모는 있고 시간 메모·참석자 원문은 없음
            self.assertIn("transcription_bundle.json", prompt)
            self.assertIn("notes.txt", prompt)
            self.assertNotIn("memo_blocks.json", prompt)
            self.assertNotIn("participants_raw.txt", prompt)
            # 번들 자동 맥락은 1c를 대신하지 않는다
            self.assertIn("대신하지 않는다", prompt)

    def test_project_clause_fixed_and_etc(self):
        # 기타·미지정은 정본 목록 미확정 절
        self.assertIn(
            "정본 목록에서 확정되지 않았다",
            project_clause_for({"project": "X", "project_source": "etc"}),
        )
        self.assertIn(
            "정본 목록에서 확정되지 않았다", project_clause_for({"project": "X"})
        )
        # fixed + 경로 탈출 시도는 미확인 절
        self.assertIn(
            "검색 도구로 찾아라",
            project_clause_for({"project_source": "fixed", "project_id": "../x"}),
        )



    def test_weekly_plan_clause_for(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs_dir = Path(tmp) / "inputs"
            inputs_dir.mkdir()
            weekly = inputs_dir / "weekly_plan.md"
            weekly.write_text("# 주간계획 문서\n", encoding="utf-8")
            clause = weekly_plan_clause_for([weekly])
            self.assertIn("주간계획 문서:", clause)
            self.assertIn(str(weekly), clause)
            # 파일명이 달라도 부모가 inputs가 아니면 빈 문자열이다.
            other = Path(tmp) / "weekly_plan.md"
            other.write_text("x", encoding="utf-8")
            self.assertEqual(weekly_plan_clause_for([other]), "")
            self.assertEqual(weekly_plan_clause_for([]), "")

    def test_build_prompt_carries_weekly_plan_clause(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            (session_dir / "inputs").mkdir(parents=True)
            weekly = session_dir / "inputs" / "weekly_plan.md"
            weekly.write_text("# 주간계획 문서\n", encoding="utf-8")
            prompt = build_prompt_text(
                {"usage": "기록형", "style": "미확인", "output": "미확인"},
                {"title": "T", "meeting_date": "2026-09-14"},
                1, session_dir=session_dir, extra_inputs=(weekly,),
            )
            self.assertIn("주간계획 문서:", prompt)
            self.assertIn("realminute.context project list", prompt)

    def test_build_prompt_has_no_ax_paths_json(self):
        prompt = build_prompt_text(
            {"usage": "기록형", "style": "미확인", "output": "미확인"},
            {"title": "T"}, 1,
        )
        self.assertNotIn("ax_paths.py json", prompt)
        self.assertIn("중요도순 최대 3건", prompt)
        self.assertIn("현재 회의록의 기재 내용", prompt)

    def test_resume_message_versioned_and_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            versioned = build_resume_message(
                [{"id": "q1", "answer": "9월 22일"}],
                current_version=1, next_version=2, session_dir=session_dir,
            )
            self.assertIn("v1/minutes.md", versioned)
            self.assertIn("v2/minutes.md", versioned)
            self.assertIn("자동으로 다시 묻지 마라", versioned)
            blocking = build_resume_message([{"id": "q1", "answer": "확인함"}])
            self.assertIn("자동으로 다시 묻지 마라", blocking)
            self.assertIn("확인함", blocking)

    def test_review_prompt_absolute_and_rewrites_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            prompt = build_review_prompt_text(
                {"usage": "기록형"}, {"title": "T"}, 1, 2,
                session_dir=session_dir,
            )
            self.assertIn(str(session_dir.resolve()), prompt)
            self.assertIn("1c 방식", prompt)
            self.assertIn("다시 써라", prompt)
            with_answers = build_review_prompt_text(
                {"usage": "기록형"}, {"title": "T", "confirmed_answers": [
                    {"question": "장소는?", "answer": "MBWI 회의실"},
                ]}, 1, 2, session_dir=session_dir,
            )
            self.assertIn("장소는?: MBWI 회의실", with_answers)
            self.assertIn("다시 (확인 필요)로 돌리지 마라", with_answers)
            self.assertNotIn("수정 요청으로 정한 사항", prompt)
            with_requests = build_review_prompt_text(
                {"usage": "기록형"}, {"title": "T", "user_requests": [
                    "항목명을 주요 내용으로 바꿔줘", "추진 일정 - 사업 구성 2단으로 구성해줘",
                ]}, 1, 2, session_dir=session_dir,
            )
            self.assertIn("- 항목명을 주요 내용으로 바꿔줘\n- 추진 일정 - 사업 구성 2단으로 구성해줘", with_requests)
            self.assertIn("검토로 되돌리지 마라", with_requests)
            self.assertIn("고치지 말고 보고하라", with_requests)

    def test_user_revise_requests_reads_chat_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            self.assertEqual(mmj.user_revise_requests(sdir), [])
            self.assertEqual(mmj.user_revise_requests(sdir, "첫 요청"), ["첫 요청"])
            mmj.append_chat_message(sdir, role="user", kind="revise_request", text="첫 요청")
            mmj.append_chat_message(sdir, role="agent", kind="report", text="반영함")
            mmj.append_chat_message(sdir, role="user", kind="answer", text="1. 2029년")
            mmj.append_chat_message(sdir, role="user", kind="revise_request", text="둘째 요청")
            self.assertEqual(mmj.user_revise_requests(sdir), ["첫 요청", "둘째 요청"])
            # 포털이 대화 기록을 남기기 전에 작업이 읽어도 막 접수한 요청은 빠지지 않는다.
            self.assertEqual(mmj.user_revise_requests(sdir, "둘째 요청"), ["첫 요청", "둘째 요청"])
            self.assertEqual(mmj.user_revise_requests(sdir, "셋째 요청"),
                             ["첫 요청", "둘째 요청", "셋째 요청"])

    def test_revise_message_follows_structure_requests(self):
        message = mmj.build_revise_message("항목명을 주요 내용으로 바꿔줘", 3, 5)
        self.assertNotIn("구조·문서 프로필은 그대로", message)
        self.assertIn("구조를 바꾸면 요청을 따르고", message)
        self.assertIn("항목명을 주요 내용으로 바꿔줘", message)


class TestRecordingTimeClause(unittest.TestCase):
    """2026-09-17 녹음 시각 근거 절: 값이 있는 줄만, 없으면 '없음'."""

    def test_portal_clause_lines(self):
        clause = build_recording_time_clause({
            "recording_source": "portal_recording",
            "recording_started_at": "2026-09-17T10:00:00",
            "duration_seconds": 70.0,
        })
        self.assertIn("- 녹음 방식: 포털 직접 녹음", clause)
        self.assertIn(
            "- 포털 녹음 시작 시각: 2026-09-17T10:00:00", clause
        )
        self.assertIn("- 재생시간: 00:01:10 (70초)", clause)
        self.assertNotIn("파일 올리기", clause)
        self.assertNotIn("내부 생성 시각", clause)
        self.assertNotIn("수정 시각", clause)

    def test_upload_clause_with_memo_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "inputs").mkdir()
            (session_dir / "inputs" / "memo_blocks.json").write_text(
                "[]", encoding="utf-8"
            )
            clause = build_recording_time_clause(
                {
                    "recording_source": "upload",
                    "audio_creation_time": "2026-09-16T09:00:00.000000Z",
                    "source_file_modified_at": "2026-09-17T10:00:00+00:00",
                    "duration_seconds": 3670,
                },
                session_dir,
            )
        self.assertIn("- 녹음 방식: 파일 올리기", clause)
        self.assertIn(
            "- 음성 파일 내부 생성 시각: 2026-09-16T09:00:00.000000Z",
            clause,
        )
        self.assertIn(
            "- 업로드 파일 수정 시각: 2026-09-17T10:00:00+00:00", clause
        )
        self.assertIn("- 재생시간: 01:01:10 (3670초)", clause)
        self.assertIn("memo_blocks.json의 clock_ts·audio_sec", clause)
        self.assertNotIn("포털 직접 녹음", clause)
        self.assertNotIn("포털 녹음 시작 시각", clause)

    def test_clause_carries_speech_end_when_tail_silence_skipped(self):
        """2026-09-22 회귀: 꼬리 무음이 있으면 종료는 발화 종료 위치로 계산하게 한다."""
        meta = {"recording_source": "portal_recording",
                "recording_started_at": "2026-09-18T13:08:46+09:00",
                "duration_seconds": 7877.504}
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "transcription_bundle.json").write_text(json.dumps({
                "metadata": {"trailing_silence": {"from_sec": 5280.0, "speech_end_sec": 5275.4}},
                "segments": [],
            }), encoding="utf-8")
            clause = build_recording_time_clause(meta, session_dir)
            (session_dir / "transcription_bundle.json").write_text(
                json.dumps({"metadata": {}, "segments": []}), encoding="utf-8")
            plain = build_recording_time_clause(meta, session_dir)
        self.assertIn("- 재생시간: 02:11:18", clause)
        self.assertIn("- 발화 종료 위치: 01:27:55", clause)
        self.assertNotIn("발화 종료 위치", plain)

    def test_empty_meta_gives_none_line(self):
        for meta in ({}, {"title": "T"}, {"duration_seconds": 0}):
            clause = build_recording_time_clause(meta)
            self.assertEqual(clause, "녹음 시각 근거: 없음", str(meta))

    def test_prompt_and_review_carry_clause(self):
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        meta = {
            "title": "T",
            "recording_source": "portal_recording",
            "recording_started_at": "2026-09-17T10:00:00",
            "duration_seconds": 70.0,
        }
        prompt = build_prompt_text(profile, meta)
        self.assertIn("포털 직접 녹음", prompt)
        self.assertIn("2026-09-17T10:00:00", prompt)
        self.assertIn("00:01:10", prompt)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            review = build_review_prompt_text(
                profile, dict(meta), 1, 2, session_dir=session_dir
            )
        self.assertIn("포털 직접 녹음", review)
        self.assertIn("2026-09-17T10:00:00", review)
        self.assertIn("00:01:10", review)
        bare_prompt = build_prompt_text(profile, {"title": "T"})
        self.assertIn("녹음 시각 근거: 없음", bare_prompt)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            bare_review = build_review_prompt_text(
                profile, {"title": "T"}, 1, 2, session_dir=session_dir
            )
        self.assertIn("녹음 시각 근거: 없음", bare_review)

    def test_recording_issues_are_prompt_context_only(self):
        meta = {
            "title": "T",
            "recording_issues": [{
                "kind": "audio_gap", "label": "녹음 일부 빠짐 · 네트워크 끊김",
                "detail": "네트워크가 끊겨 10–15번 조각이 서버에 도착하지 않아 빠진 채로 작성합니다.",
                "ranges": [["00:00:10", "00:00:16"]],
                "fallback": "이어보내기 재시도 후 빠진 구간을 제외하고 계속",
                "outcome": "partial", "at": "t"}],
        }
        clause = build_recording_time_clause(meta)
        self.assertIn("녹음 진단", clause)
        self.assertIn("00:00:10–00:00:16", clause)
        self.assertNotIn("## 녹음 상태", clause)
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        self.assertIn("녹음 진단은 회의록에 싣지 마라", build_prompt_text(profile, dict(meta)))
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            review = build_review_prompt_text(
                profile, dict(meta), 1, 2, session_dir=session_dir
            )
        self.assertIn("작성본에 「녹음 상태」 절이 있으면 제거하라", review)

    def test_all_persisted_recording_issues_reach_both_prompts(self):
        from realminute.recording import RECORDING_ISSUES_MAX, SessionManager, session_meeting_meta

        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        for count in (7, RECORDING_ISSUES_MAX):
            for final_kind in ("audio_gap", "transcript_low"):
                with self.subTest(count=count, final_kind=final_kind), tempfile.TemporaryDirectory() as tmp:
                    manager = SessionManager(Path(tmp))
                    session = manager.create_session(title="Demo complete recording note")
                    for index in range(count - 1):
                        session.add_recording_issue(
                            "long_silence", label=f"Demo silence {index:02d}",
                            detail=f"Synthetic silence observation {index:02d}.",
                            ranges=[(f"00:{index:02d}:10", f"00:{index:02d}:20")],
                            outcome="unresolved")
                    final = session.add_recording_issue(
                        final_kind, label=f"Demo unresolved {final_kind}",
                        detail="Synthetic final recording problem.",
                        ranges=[("01:10:00", "01:10:02"), ("01:12:00", "01:12:03")],
                        fallback="Synthetic recovery attempted", outcome="unresolved")
                    reloaded = manager._load_session_dir(session.session_dir, readonly=True)
                    self.assertIsNotNone(reloaded)
                    meta = session_meeting_meta(reloaded)
                    stored = json.loads(session.meta_path.read_text(encoding="utf-8"))["recording_issues"]
                    self.assertEqual(len(stored), count)
                    self.assertEqual(meta["recording_issues"], stored)
                    self.assertEqual(stored[-1], final)
                    self.assertEqual(reloaded.to_dict()["recording_issues"], stored)
                    prompts = (
                        build_prompt_text(profile, meta, session_dir=reloaded.session_dir),
                        build_review_prompt_text(profile, meta, 1, 2, session_dir=reloaded.session_dir),
                    )
                    for prompt in prompts:
                        self.assertIn("녹음 진단은 회의록에 싣지 마라", prompt)
                        for issue in stored:
                            self.assertIn(f"- {issue['label']}. {issue['detail']}", prompt)
                            for start, end in issue["ranges"]:
                                self.assertIn(f"{start}–{end}", prompt)
                        self.assertIn(f"[{final['fallback']}]", prompt)

    def test_recording_issue_prompts_keep_session_normalization_bounds(self):
        from realminute.recording import RECORDING_ISSUES_MAX

        issues = [{
            "kind": "audio_gap", "label": f"Demo bounded issue {index:02d}",
            "detail": "Synthetic bounded recording problem.",
            "ranges": [[f"02:{index:02d}:10", f"02:{index:02d}:20"]],
            "fallback": "", "outcome": "unresolved", "at": "t",
        } for index in range(RECORDING_ISSUES_MAX + 1)]
        issues[0]["ranges"] = [[f"03:{index:02d}:10", f"03:{index:02d}:20"]
                               for index in range(21)]
        meta = {"title": "Demo bounded recording note", "recording_issues": issues}
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        with tempfile.TemporaryDirectory() as tmp:
            prompts = (
                build_prompt_text(profile, meta, session_dir=Path(tmp)),
                build_review_prompt_text(profile, meta, 1, 2, session_dir=Path(tmp)),
            )
        for prompt in prompts:
            for issue in issues[:RECORDING_ISSUES_MAX]:
                self.assertIn(issue["label"], prompt)
            self.assertNotIn(issues[-1]["label"], prompt)
            self.assertIn("03:19:10–03:19:20", prompt)
            self.assertNotIn("03:20:10–03:20:20", prompt)


class TestPartMimeClassification(unittest.TestCase):
    def test_binary_office_file_is_not_text_plain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pptx = Path(tmp) / "주간계획.pptx"
            pptx.write_bytes(b"PK\x03\x04" + bytes(range(256)) * 8)
            self.assertFalse(mmj.is_attachable_part(pptx))
            self.assertTrue(mmj.file_looks_binary(pptx))

    def test_text_files_are_attachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("notes.txt", "bundle.md", "메모.MD"):
                path = Path(tmp) / name
                path.write_text("# 제목\n본문 한 줄\n", encoding="utf-8")
                with self.subTest(name=name):
                    self.assertTrue(mmj.is_attachable_part(path))

    def test_pdf_and_images_stay_attachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "보고서.pdf"
            pdf.write_bytes(b"%PDF-1.7\n\x00\x01binary")
            self.assertTrue(mmj.is_attachable_part(pdf))

    def test_unreadable_file_is_treated_as_binary(self) -> None:
        self.assertTrue(mmj.file_looks_binary(Path("/없는/경로/파일.bin")))


if __name__ == "__main__":
    unittest.main()


class TestClaudeAuthoringContract(unittest.TestCase):
    """정밀 대조용 claude 실행기 계약: argv 형태 + 세션 산출 회수 + 팩토리."""

    def test_argv_shape(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        argv = build_claude_authoring_argv(
            bundle,
            {"usage": "기록형", "style": "민간", "output": "렌더형"},
            {"title": "T", "meeting_date": "2026-09-16", "project": "EID"},
            Path("/tmp/sess"),
        )
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[1], "-p")
        self.assertFalse(argv[2].startswith("-"))
        self.assertIn("minutes/v1/minutes.md", argv[2])
        self.assertIn(str(bundle.parent.resolve() / ".model-work" / bundle.name), argv[2])
        self.assertIn("SKILL.md", argv[2])
        self.assertEqual(CLAUDE_OPUS_MODEL, "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--model") + 1], CLAUDE_OPUS_MODEL)
        self.assertIn("--add-dir", argv)
        self.assertNotIn("-f", argv)
        self.assertNotIn(";", argv)

    def test_run_collects_session_outputs_with_fake_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            fake = session_dir / "claude"
            fake.write_text(
                "#!/bin/sh\n"
                f"mkdir -p '{session_dir}/minutes/v1'\n"
                f"printf '# T\\n' > '{session_dir}/minutes/v1/minutes.md'\n"
                "printf 'REPORT-OK'\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            adapter = ClaudeAuthoringAdapter(claude_bin=str(fake), timeout=60)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            argv = build_claude_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"}, session_dir,
                claude_bin=str(fake),
            )
            res = adapter.run(argv, bundle, {"usage": "기록형"})
            self.assertTrue(res["ok"], res)
            self.assertIn("REPORT-OK", res["report_text"])
            self.assertTrue(res["output_files"])
            self.assertIsNone(res["opencode_session"])

    def test_run_rejects_non_claude_argv(self):
        adapter = ClaudeAuthoringAdapter(claude_bin="/tmp/sess/claude")
        res = adapter.run(
            ["opencode", "run", "hi", "--agent"],
            Path("/tmp/sess/meeting_input_bundle.md"), {},
        )
        self.assertFalse(res["ok"])
        self.assertIn("claude -p", res["error"])

    def test_resume_and_review_unsupported(self):
        adapter = ClaudeAuthoringAdapter(claude_bin="/tmp/sess/claude")
        self.assertFalse(adapter.review()["ok"])

    def test_factory_claude_mode(self):
        runner = build_authoring_runner(mode="claude", claude_bin="/tmp/sess/claude")
        self.assertIsInstance(runner, ClaudeAuthoringAdapter)


class TestClaudeReviewContract(unittest.TestCase):
    """운영안(작성 무료 + 검토 Opus) 검토 경로 계약: argv 형태 + 산출 회수 + 선택."""

    def test_review_argv_shape(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        src = Path("/tmp/sess/minutes/v1/minutes.md")
        argv = build_claude_review_argv(
            bundle,
            {"usage": "기록형", "style": "민간", "output": "렌더형"},
            {"title": "T", "meeting_date": "2026-09-16", "project": "EID"},
            Path("/tmp/sess"), source_files=(src,),
            source_version=1, target_version=2,
        )
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[1], "-p")
        self.assertFalse(argv[2].startswith("-"))
        self.assertIn("I0 사실표", argv[2])
        self.assertIn("재질의 의무", argv[2])
        self.assertIn("minutes/v1/minutes.md", argv[2])
        self.assertIn("minutes/v2/minutes.md", argv[2])
        self.assertIn("review-checklist.md", argv[2])
        self.assertEqual(argv[argv.index("--model") + 1], CLAUDE_OPUS_MODEL)
        self.assertIn("Bash", argv[argv.index("--allowedTools") + 1])
        self.assertIn("--add-dir", argv)
        self.assertNotIn("-f", argv)

    def test_review_collects_session_outputs_with_fake_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            (session_dir / "minutes" / "v1" / "minutes.md").write_text("# v1\n")
            fake = session_dir / "claude"
            fake.write_text(
                "#!/bin/sh\n"
                f"mkdir -p '{session_dir}/minutes/v2'\n"
                f"printf '# T\\n' > '{session_dir}/minutes/v2/minutes.md'\n"
                "printf 'REVIEW-OK'\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            adapter = ClaudeReviewAdapter(claude_bin=str(fake), timeout=60)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            res = adapter.review(
                bundle, {"usage": "기록형"}, {"title": "T"},
                {"version": 1, "files": [{"kind": "main", "name": "minutes.md"}]},
            )
            self.assertTrue(res["ok"], res)
            self.assertIn("REVIEW-OK", res["report_text"])
            self.assertTrue(res["output_files"])
            self.assertEqual(res["source_version"], 1)
            self.assertEqual(res["target_version"], 2)
            self.assertIsNone(res["opencode_session"])

    def test_review_missing_source_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            adapter = ClaudeReviewAdapter(claude_bin="/tmp/sess/claude", timeout=60)
            res = adapter.review(
                session_dir / "meeting_input_bundle.md", {}, {},
                {"version": 1, "files": []},
            )
            self.assertFalse(res["ok"])
            self.assertIn("작성본 파일 없음", res["error"])

    def test_review_runner_defaults_to_opus(self):
        import realminute.job as m
        old = m.MINUTES_REVIEW_RUNNER
        m.MINUTES_REVIEW_RUNNER = "opus"
        try:
            runner = build_review_runner(object(), claude_bin="/tmp/sess/claude")
            self.assertIs(type(runner), ClaudeReviewAdapter)
        finally:
            m.MINUTES_REVIEW_RUNNER = old

    def test_review_runner_empty_restores_author_runner(self):
        import realminute.job as m
        old = m.MINUTES_REVIEW_RUNNER
        m.MINUTES_REVIEW_RUNNER = ""
        try:
            sentinel = object()
            self.assertIs(build_review_runner(sentinel), sentinel)
        finally:
            m.MINUTES_REVIEW_RUNNER = old

class TestClaudeAuthorToolsAndResume(unittest.TestCase):
    """작성용 claude 경로: Bash 포함 + 재개 지원."""

    def test_author_argv_includes_bash(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        argv = build_claude_authoring_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
        )
        self.assertIn("Bash", argv[argv.index("--allowedTools") + 1])

    def test_author_argv_message_override(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        argv = build_claude_authoring_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
            message_override="사용자 답변이다. 다시 써라.",
        )
        self.assertIn("사용자 답변이다. 다시 써라.", argv[2])

    def test_resume_runs_new_claude_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            fake = session_dir / "claude"
            fake.write_text(
                "#!/bin/sh\n"
                f"mkdir -p '{session_dir}/minutes/v1'\n"
                f"printf '# T\\n' > '{session_dir}/minutes/v1/minutes.md'\n"
                "printf 'RESUME-OK'\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            adapter = ClaudeAuthoringAdapter(claude_bin=str(fake), timeout=60)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            res = adapter.resume(
                bundle, {"usage": "기록형"}, {"title": "T"},
                [{"id": "q1", "answer": "9월 22일"}], None,
                current_version=1, next_version=2,
            )
            self.assertTrue(res["ok"], res)
            self.assertIn("RESUME-OK", res["report_text"])
            self.assertTrue(res["output_files"])

    def test_authoring_runner_for_selection(self):
        from realminute.job import build_authoring_runner_for
        opus = build_authoring_runner_for("opus", claude_bin="/tmp/sess/claude")
        self.assertIs(type(opus), ClaudeAuthoringAdapter)
        spark = build_authoring_runner_for("spark")
        self.assertNotIsInstance(spark, ClaudeAuthoringAdapter)
        legacy = build_authoring_runner_for("")
        self.assertNotIsInstance(legacy, ClaudeAuthoringAdapter)

    def test_normalize_author_model(self):
        from realminute.job import normalize_author_model
        self.assertEqual(normalize_author_model("opus"), "opus")
        self.assertEqual(normalize_author_model("OPUS"), "opus")
        self.assertEqual(normalize_author_model("spark"), "spark")
        self.assertEqual(normalize_author_model(""), "spark")
        self.assertEqual(normalize_author_model(None), "spark")
        self.assertEqual(normalize_author_model("gpt"), "gpt")


def _pid_gone(pid: int, wait: float = 5.0) -> bool:
    """프로세스가 사라졌거나 좀비(종료됨)이면 True."""
    end = time.time() + wait
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        try:
            if Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.1)
    return False


class TestOpusRunCancel(unittest.TestCase):
    """#182: opus 작성 호출도 취소되면 유료 subprocess를 멈추고 aborted를 돌려준다."""

    def _session_with_sleeper(self, tmp: str):
        session_dir = Path(tmp)
        pid_file = session_dir / "claude.pid"
        fake = session_dir / "claude"
        fake.write_text(
            "#!/bin/sh\n"
            f"echo $$ > '{pid_file}'\n"
            "sleep 120\n"
            "printf 'REPORT-OK'\n",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        bundle = session_dir / "meeting_input_bundle.md"
        bundle.write_text("x", encoding="utf-8")
        argv = build_claude_authoring_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, session_dir,
            claude_bin=str(fake),
        )
        adapter = ClaudeAuthoringAdapter(claude_bin=str(fake), timeout=60)
        return session_dir, pid_file, bundle, argv, adapter

    def test_run_stops_subprocess_on_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, pid_file, bundle, argv, adapter = self._session_with_sleeper(tmp)
            flag = {"cancel": False}
            holder: dict = {}
            thread = threading.Thread(
                target=lambda: holder.update(res=adapter.run(
                    argv, bundle, {"usage": "기록형"},
                    should_cancel=lambda: flag["cancel"])),
                daemon=True,
            )
            t0 = time.time()
            thread.start()
            try:
                end = time.time() + 15
                while not pid_file.exists() and time.time() < end:
                    time.sleep(0.1)
                self.assertTrue(pid_file.exists(), "opus subprocess never started")
                flag["cancel"] = True
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), "opus run kept running after cancel")
            finally:
                flag["cancel"] = True
                thread.join(timeout=20)
            self.assertLess(time.time() - t0, 30)
            res = holder.get("res", {})
            self.assertFalse(res.get("ok"))
            self.assertTrue(res.get("aborted"), res)
            self.assertEqual(res.get("error"), "사용자 취소")
            self.assertTrue(_pid_gone(int(pid_file.read_text().strip())), "opus 프로세스가 남음")

    def test_run_bails_before_start_when_already_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, pid_file, bundle, argv, adapter = self._session_with_sleeper(tmp)
            res = adapter.run(argv, bundle, {"usage": "기록형"}, should_cancel=lambda: True)
            self.assertFalse(res.get("ok"))
            self.assertTrue(res.get("aborted"), res)
            self.assertFalse(pid_file.exists(), "취소됐는데 유료 호출을 시작함")

    def test_resume_forwards_cancel_to_new_call(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            fake = session_dir / "claude"
            fake.write_text("#!/bin/sh\nprintf 'RESUME-OK'\n", encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            adapter = ClaudeAuthoringAdapter(claude_bin=str(fake), timeout=60)
            seen: dict = {}
            real_run = adapter.run

            def _spy(argv, bundle_path, profile, **kwargs):
                seen.update(kwargs)
                return real_run(argv, bundle_path, profile, **kwargs)

            with mock.patch.object(adapter, "run", side_effect=_spy):
                res = adapter.resume(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    [{"id": "q1", "answer": "9월 22일"}], None,
                    current_version=1, next_version=2,
                    should_cancel=lambda: True,
                )
            self.assertTrue(res.get("aborted"), res)


class TestCodexReviewCancel(unittest.TestCase):
    """#182: codex 검토 호출도 취소되면 subprocess를 멈추고 aborted를 돌려준다."""

    def test_review_stops_subprocess_on_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            (session_dir / "minutes" / "v1" / "minutes.md").write_text("# v1\n")
            pid_file = session_dir / "codex.pid"
            fake = session_dir / "codex"
            fake.write_text(
                "#!/bin/sh\n"
                f"{FAKE_CODEX_CATALOG}"
                f"echo $$ > '{pid_file}'\n"
                "sleep 120\n"
                "printf 'REVIEW-OK'\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            adapter = CodexReviewAdapter(codex_bin=str(fake), timeout=60)
            flag = {"cancel": False}
            holder: dict = {}
            thread = threading.Thread(
                target=lambda: holder.update(res=adapter.review(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    {"version": 1, "files": [{"kind": "main", "name": "minutes.md"}]},
                    should_cancel=lambda: flag["cancel"])),
                daemon=True,
            )
            thread.start()
            try:
                end = time.time() + 15
                while not pid_file.exists() and time.time() < end:
                    time.sleep(0.1)
                self.assertTrue(pid_file.exists(), "codex subprocess never started")
                flag["cancel"] = True
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), "codex review kept running after cancel")
            finally:
                flag["cancel"] = True
                thread.join(timeout=20)
            res = holder.get("res", {})
            self.assertFalse(res.get("ok"))
            self.assertTrue(res.get("aborted"), res)
            self.assertTrue(_pid_gone(int(pid_file.read_text().strip())), "codex 프로세스가 남음")


class TestCallPaidModelCancelForwarding(unittest.TestCase):
    """#182: call_paid_model은 should_cancel을 받는 실행기에만 전달하고, 나머지는 그대로 둔다."""

    def test_forwards_cancel_to_runner_that_accepts_it(self):
        seen: dict = {}

        def _fn(a, should_cancel=None):
            seen["cancel"] = should_cancel
            return {"ok": True}

        res = mmj.call_paid_model(_fn, 1, should_cancel=lambda: True)
        # 잠금 전 취소 검사가 먼저 걸리므로 함수는 불리지 않고 aborted다.
        self.assertTrue(res.get("aborted"), res)
        self.assertNotIn("cancel", seen)

        res = mmj.call_paid_model(_fn, 1, should_cancel=lambda: False)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(callable(seen.get("cancel")))
        self.assertFalse(seen["cancel"]())

    def test_legacy_runner_without_cancel_param_still_works(self):
        def _fn(a, b=2):
            return {"ok": True, "sum": a + b}

        res = mmj.call_paid_model(_fn, 1, should_cancel=lambda: False)
        self.assertEqual(res, {"ok": True, "sum": 3})

    def test_cancel_before_lock_wait_skips_paid_call(self):
        called = []

        def _fn():
            called.append(True)
            return {"ok": True}

        res = mmj.call_paid_model(_fn, should_cancel=lambda: True)
        self.assertTrue(res.get("aborted"), res)
        self.assertEqual(called, [])


class TestSearchToolClause(unittest.TestCase):
    """2026-09-21 제품경계 §4: 지시문은 검색 도구 호출문만 안다."""

    def test_search_tool_cmd_default_and_override(self):
        self.assertEqual(mmj.search_tool_cmd({}), mmj.DEFAULT_SEARCH_TOOL_CMD)
        self.assertEqual(
            mmj.search_tool_cmd({"MINUTES_SEARCH_TOOL_CMD": 'mysearch "<질의>"'}),
            'mysearch "<질의>"',
        )

    def test_search_tool_clause_default_and_override_status_contract(self):
        default = mmj.search_tool_clause({})
        custom = mmj.search_tool_clause({"MINUTES_SEARCH_TOOL_CMD": 'mysearch "<질의>"'})
        self.assertIn("status를 먼저 확인", default)
        self.assertIn("검색 미검증으로 보류", default)
        self.assertIn("상태 없는 빈 목록", custom)
        self.assertNotIn("status를 먼저 확인", custom)
        from unittest import mock
        with mock.patch.dict(os.environ, {"MINUTES_SEARCH_TOOL_CMD": 'mysearch "<질의>"'}):
            prompt = build_prompt_text(
                {"usage": "기록형", "style": "미확인", "output": "미확인"},
                {"title": "T"},
            )
        self.assertIn('mysearch "<질의>"', prompt)
        self.assertIn("상태 없는 빈 목록", prompt)
        self.assertNotIn("status를 먼저 확인", prompt)

    def test_host_org_clause_env_driven(self):
        """회사명은 코드가 아니라 환경에서 온다. 비어 있으면 줄 자체가 없다."""
        from unittest import mock
        self.assertEqual(mmj.host_org_clause({}), "")
        self.assertEqual(mmj.host_org_clause({"MINUTES_HOST_ORG": " OO컨설팅 "}), "작성 조직: OO컨설팅. ")
        with mock.patch.dict(os.environ, {"MINUTES_HOST_ORG": "OO컨설팅"}):
            prompt = build_prompt_text(
                {"usage": "기록형", "style": "미확인", "output": "미확인"},
                {"title": "T"},
            )
        self.assertIn("작성 조직: OO컨설팅.", prompt)
        with mock.patch.dict(os.environ, {"MINUTES_HOST_ORG": ""}):
            prompt = build_prompt_text(
                {"usage": "기록형", "style": "미확인", "output": "미확인"},
                {"title": "T"},
            )
        self.assertNotIn("작성 조직:", prompt)

    def test_prompts_have_no_company_specific_examples(self):
        for text in (mmj.SKILL_AGENT_PROMPT, mmj.REVIEW_AGENT_PROMPT, build_prompt_text(
                {"usage": "기록형", "style": "미확인", "output": "미확인"}, {"title": "T"})):
            # 데모 세계 이름이 지시문에 박혀 있으면 안 된다(호스트 사례는 환경에서만 들어온다).
            for word in ("NIDF", "MBWI", "IKCA", "새벼리"):
                self.assertNotIn(word, text)

    def test_build_prompt_uses_search_tool_not_qw_binary(self):
        prompt = build_prompt_text(
            {"usage": "기록형", "style": "미확인", "output": "미확인"},
            {"title": "T"},
        )
        self.assertIn(mmj.DEFAULT_SEARCH_TOOL_CMD, prompt)
        self.assertNotIn(".agents/tools/qw", prompt)

    def test_build_review_prompt_uses_search_tool_not_qw_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            prompt = build_review_prompt_text(
                {"usage": "기록형"}, {"title": "T"}, 1, 2,
                session_dir=session_dir,
            )
        self.assertIn(mmj.DEFAULT_SEARCH_TOOL_CMD, prompt)
        self.assertNotIn(".agents/tools/qw", prompt)

    def test_agent_prompts_have_no_qw_binary(self):
        self.assertNotIn(".agents/tools/qw", mmj.REVIEW_AGENT_PROMPT)
        self.assertNotIn(".agents/tools/qw", mmj.SKILL_AGENT_PROMPT)


class TestCodexReviewContract(unittest.TestCase):
    """검토 실행기 codex 전환(2026-09-22) 계약: argv 형태 + 산출 회수 + 선택."""

    def test_review_argv_shape(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        src = Path("/tmp/sess/minutes/v1/minutes.md")
        sandbox = Path("/tmp/sess")
        argv = build_codex_review_argv(
            bundle,
            {"usage": "기록형", "style": "민간", "output": "렌더형"},
            {"title": "T", "meeting_date": "2026-09-16", "project": "EID"},
            sandbox, source_files=(src,),
            source_version=1, target_version=2,
        )
        self.assertIsInstance(argv, list)
        self.assertEqual(
            argv[:6],
            ["codex", "exec", "-m", "gpt-5.6-sol", "-C", str(sandbox.resolve() / ".model-work")],
        )
        self.assertIn('default_permissions="minutes"', argv)
        self.assertIn("--skip-git-repo-check", argv)
        prompt = argv[-1]
        self.assertFalse(prompt.startswith("-"))
        self.assertIn("검토", prompt)
        self.assertIn("minutes/v1/minutes.md", prompt)
        self.assertIn("minutes/v2/minutes.md", prompt)
        self.assertIn("review-checklist.md", prompt)
        self.assertIn(str(bundle.parent.resolve() / ".model-work" / bundle.name), prompt)
        self.assertIn(str(src), prompt)

    def test_operating_review_runners_carry_user_requests(self):
        """운영 검토(codex·opus) 지시문에도 수정 요청 원문과 확인 답변이 실린다(2026-10-06)."""
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        src = Path("/tmp/sess/minutes/v5/minutes.md")
        meta = {
            "title": "T", "meeting_date": "2026-10-06",
            "user_requests": ["항목명을 주요 내용으로 바꿔줘", "추진 일정과 사업 구성 2단으로 구성해줘"],
            "confirmed_answers": [{"question": "착수 연도는?", "answer": "2029년"}],
        }
        profile = {"usage": "기록형", "style": "민간", "output": "렌더형"}
        for build in (build_codex_review_argv, build_claude_review_argv):
            argv = build(bundle, profile, dict(meta), Path("/tmp/sess"),
                         source_files=(src,), source_version=5, target_version=6)
            prompt = next(a for a in argv if "검토" in a and "수정 요청으로 정한 사항" in a)
            self.assertIn("- 항목명을 주요 내용으로 바꿔줘\n- 추진 일정과 사업 구성 2단으로 구성해줘", prompt)
            self.assertIn("착수 연도는?: 2029년", prompt)

    def test_review_argv_last_message_path(self):
        bundle = Path("/tmp/sess/meeting_input_bundle.md")
        src = Path("/tmp/sess/minutes/v1/minutes.md")
        last = Path("/tmp/sess/minutes/v2/trace/review.last.md")
        argv = build_codex_review_argv(
            bundle, {"usage": "기록형"}, {"title": "T"}, Path("/tmp/sess"),
            source_files=(src,), source_version=1, target_version=2,
            last_message_path=last,
        )
        self.assertIn("-o", argv)
        self.assertEqual(argv[argv.index("-o") + 1], str(last.resolve()))
        # 프롬프트는 여전히 마지막 위치 인자다.
        self.assertIn("검토", argv[-1])

    def test_review_collects_session_outputs_with_fake_binary(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            (session_dir / "minutes" / "v1" / "minutes.md").write_text("# v1\n")
            fake = session_dir / "codex"
            fake.write_text(
                "#!/bin/sh\n"
                f"{FAKE_CODEX_CATALOG}"
                f"echo \"$@\" > '{session_dir}/args.txt'\n"
                "OUT=''; ADDDIR=''; PREV=''\n"
                "for a in \"$@\"; do\n"
                "  if [ \"$PREV\" = '-o' ]; then OUT=\"$a\"; fi\n"
                "  if [ \"$PREV\" = '-C' ]; then ADDDIR=\"$a\"; fi\n"
                "  PREV=\"$a\"\n"
                "done\n"
                "mkdir -p \"$ADDDIR/../minutes/v2\"\n"
                "printf '# T\\n' > \"$ADDDIR/../minutes/v2/minutes.md\"\n"
                "[ -n \"$OUT\" ] && printf '검토 완료' > \"$OUT\"\n"
                "printf 'REVIEW-OK'\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            with mock.patch.object(mmj, "CODEX_BIN", str(fake)):
                adapter = CodexReviewAdapter(timeout=60)
                res = adapter.review(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    {"version": 1, "files": [{"kind": "main", "name": "minutes.md"}]},
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["review_model"], "gpt-5.6-sol")
            self.assertTrue(
                [f for f in res["output_files"] if int(f.get("version", 0)) == 2],
                res,
            )
            self.assertEqual(res["report_text"], "검토 완료")
            self.assertIsNone(res["opencode_session"])
            self.assertTrue(
                (session_dir / "minutes" / "v2" / "trace" / "review.codex.log").is_file()
            )
            self.assertIn(
                "--skip-git-repo-check",
                (session_dir / "args.txt").read_text(encoding="utf-8"),
            )

    def test_review_nonzero_exit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            (session_dir / "minutes" / "v1" / "minutes.md").write_text("# v1\n")
            fake = session_dir / "codex"
            fake.write_text(
                "#!/bin/sh\n"
                f"{FAKE_CODEX_CATALOG}"
                "printf 'boom-fail' >&2\n"
                "exit 3\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            adapter = CodexReviewAdapter(codex_bin=str(fake), timeout=60)
            res = adapter.review(
                bundle, {"usage": "기록형"}, {"title": "T"},
                {"version": 1, "files": [{"kind": "main", "name": "minutes.md"}]},
            )
            self.assertFalse(res["ok"])
            self.assertIn("종료코드 3", res["error"])

    def test_review_missing_binary_fails(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "minutes" / "v1").mkdir(parents=True)
            (session_dir / "minutes" / "v1" / "minutes.md").write_text("# v1\n")
            bundle = session_dir / "meeting_input_bundle.md"
            bundle.write_text("x", encoding="utf-8")
            adapter = CodexReviewAdapter(codex_bin="/tmp/sess/codex", timeout=60)
            with mock.patch.object(mmj.shutil, "which", return_value=None):
                res = adapter.review(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    {"version": 1, "files": [{"kind": "main", "name": "minutes.md"}]},
                )
            self.assertFalse(res["ok"])
            self.assertIn("codex", res["error"])

    def test_review_runner_selection(self):
        codex_runner = build_review_runner(object(), mode="codex")
        self.assertIs(type(codex_runner), CodexReviewAdapter)
        opus_runner = build_review_runner(
            object(), mode="opus", claude_bin="/tmp/sess/claude")
        self.assertIs(type(opus_runner), ClaudeReviewAdapter)
        sentinel = object()
        self.assertIs(build_review_runner(sentinel, mode=""), sentinel)

    def test_review_runner_defaults_to_codex(self):
        import realminute.job as m
        old = m.MINUTES_REVIEW_RUNNER
        m.MINUTES_REVIEW_RUNNER = "codex"
        try:
            runner = build_review_runner(object(), codex_bin="/tmp/sess/codex")
            self.assertIs(type(runner), CodexReviewAdapter)
        finally:
            m.MINUTES_REVIEW_RUNNER = old
        if "MINUTES_REVIEW_RUNNER" in os.environ:
            self.skipTest("MINUTES_REVIEW_RUNNER override present")
        self.assertEqual(m.MINUTES_REVIEW_RUNNER, "codex")
        self.assertEqual(CODEX_REVIEW_MODEL, "gpt-5.6-sol")


class TestCodexReviewHardening(unittest.TestCase):
    """2026-09-22: 전역 설정 무시 플래그, 시간 초과 시 프로세스 그룹 종료."""

    def test_session_scope_and_absolute_inputs_with_user_config_328(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp).resolve() / "session with spaces"
            bundle = session / "bundle.md"
            source = session / "minutes/v1/minutes.md"
            skill = Path(tmp).resolve() / "skills/review.md"
            context = session / "inputs/weekly-plan.md"
            relative = lambda p: Path(os.path.relpath(p))
            for user_config in ("0", "1"):
                with self.subTest(user_config=user_config), mock.patch.dict(
                    os.environ, {"MINUTES_CODEX_USER_CONFIG": user_config},
                ):
                    argv = build_codex_review_argv(
                        relative(bundle), {}, {}, relative(session),
                        (relative(source),), 1, 2,
                        skill_files=(relative(skill),), extra_inputs=(relative(context),),
                    )
                    self.assertEqual(argv[argv.index("-C") + 1], str(session / ".model-work"))
                    self.assertNotIn("--add-dir", argv)
                    overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
                    for setting in (
                        "approval_policy=never",
                        'default_permissions="minutes"',
                        "allow_login_shell=false",
                    ):
                        self.assertIn(setting, overrides)
                    for path in (session / ".model-work" / bundle.name, source, skill,
                                 session / ".model-work" / context.relative_to(session)):
                        self.assertIn(f"- {path}", argv[-1])

    def test_rejects_repository_and_escaping_last_message_paths_328(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repository"
            repo.mkdir()
            alias = root / "repo-alias"
            alias.symlink_to(repo, target_is_directory=True)
            session = root / "session"
            session.mkdir()
            (session / "trace").symlink_to(repo, target_is_directory=True)
            with mock.patch.object(mmj, "REPO_ROOT", repo), mock.patch.object(
                mmj, "resolve_agent_workdir", return_value=repo,
            ):
                for sandbox in (repo, root, alias):
                    with self.subTest(sandbox=sandbox), self.assertRaises(ValueError):
                        build_codex_review_argv(repo / "bundle.md", {}, {}, sandbox, (), 1, 2)
                with self.assertRaises(ValueError):
                    build_codex_review_argv(
                        session / "bundle.md", {}, {}, session, (), 1, 2,
                        last_message_path=session / "trace/review.last.md",
                    )

    def test_relative_session_and_binary_preserve_review_outputs_328(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp).resolve() / "session with spaces"
            source = session / "minutes/v1"
            source.mkdir(parents=True)
            (source / "minutes.md").write_text("# original\n", encoding="utf-8")
            (source / "v1-e.md").write_text("# original external\n", encoding="utf-8")
            bundle = session / "bundle.md"
            bundle.write_text("synthetic input", encoding="utf-8")
            fake = session / "fake-codex"
            fake.write_text(
                "#!/bin/sh\n"
                f"{FAKE_CODEX_CATALOG}"
                "ROOT=''; OUT=''; PREV=''\n"
                "for a in \"$@\"; do\n"
                "  [ \"$PREV\" = '-C' ] && ROOT=\"$a\"\n"
                "  [ \"$PREV\" = '-o' ] && OUT=\"$a\"\n"
                "  PREV=\"$a\"\n"
                "done\n"
                "[ \"$PWD\" = \"$ROOT\" ] || exit 9\n"
                "printf '# reviewed\\n' > ../minutes/v2/minutes.md\n"
                "printf '# reviewed external\\n' > ../minutes/v2/v2-e.md\n"
                "printf '[]' > ../minutes/pending_questions.json\n"
                "printf 'review complete' > \"$OUT\"\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            adapter = CodexReviewAdapter(codex_bin=os.path.relpath(fake))
            result = adapter.review(
                Path(os.path.relpath(bundle)), {}, {"title": "Synthetic"},
                {"version": 1, "files": [{"kind": "external", "name": "v1-e.md"}]},
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["report_text"], "review complete")
            self.assertEqual({f["name"] for f in result["output_files"]}, {"minutes.md", "v2-e.md"})
            self.assertTrue(all(f["version"] == 2 for f in result["output_files"]))
            self.assertEqual((source / "minutes.md").read_text(), "# original\n")
            self.assertEqual((source / "v1-e.md").read_text(), "# original external\n")
            self.assertEqual(json.loads((session / "minutes/pending_questions.json").read_text()), [])
            # A fresh collection after the process exits sees the persisted files.
            reloaded = [f for f in collect_minutes_outputs(session) if f["version"] == 2]
            self.assertEqual(reloaded, result["output_files"])

    def test_reviewer_cannot_redirect_host_trace_writes_after_launch_328(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            session = root / "session"
            source = session / "minutes/v1/minutes.md"
            source.parent.mkdir(parents=True)
            source.write_text("# original\n", encoding="utf-8")
            bundle = session / "bundle.md"
            bundle.write_text("synthetic input", encoding="utf-8")
            outside = root / "repository"
            outside.mkdir()
            for name in ("review.codex.log", "review.last.md"):
                (outside / name).write_text("keep", encoding="utf-8")
            private_paths = []

            def start(argv, **kwargs):
                self.assertEqual(kwargs["cwd"], str(session / ".model-work"))
                self.assertFalse(kwargs["shell"])
                last = Path(argv[argv.index("-o") + 1])
                private_paths.append(last)
                self.assertFalse(last.is_relative_to(session))

                def communicate(**_kwargs):
                    trace = session / "minutes/v2/trace"
                    (trace / "review.codex.log").unlink()
                    trace.rmdir()
                    trace.symlink_to(outside, target_is_directory=True)
                    (session / "minutes/v2/minutes.md").write_text("# reviewed\n", encoding="utf-8")
                    last.write_text("trusted report", encoding="utf-8")
                    return "review stdout", ""

                return mock.Mock(returncode=0, communicate=communicate)

            with mock.patch.object(mmj.shutil, "which", return_value="/synthetic/codex"), mock.patch.object(
                mmj.subprocess, "Popen", side_effect=start,
            ), mock.patch("realminute.desktop_cli.locked_review_catalog", return_value="{}"):
                result = CodexReviewAdapter().review(bundle, {}, {}, {"version": 1})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["report_text"], "trusted report")
            for name in ("review.codex.log", "review.last.md"):
                self.assertEqual((outside / name).read_text(), "keep")
            self.assertEqual(len(private_paths), 1)
            self.assertFalse(private_paths[0].parent.exists())

    def test_argv_ignores_user_config_by_default(self):
        import realminute.job as m
        from pathlib import Path as _P
        with tempfile.TemporaryDirectory() as tmp:
            sdir = _P(tmp)
            argv = m.build_codex_review_argv(
                sdir / "bundle.md", {"usage": "기록형", "style": "민간", "output": "렌더형"},
                {"title": "t", "meeting_date": "2026-09-17"}, sdir, (), 1, 2,
            )
        self.assertIn("--ignore-user-config", argv)
        i = argv.index("-c")
        self.assertEqual(argv[i + 1], "approval_policy=never")
        self.assertEqual(argv[:8][1], "exec")

    def test_timeout_kills_process_group_and_logs(self):
        import realminute.job as m
        from pathlib import Path as _P
        with tempfile.TemporaryDirectory() as tmp:
            sdir = _P(tmp)
            (sdir / "minutes" / "v1").mkdir(parents=True)
            (sdir / "minutes" / "v1" / "minutes.md").write_text("# v1\n", encoding="utf-8")
            (sdir / "bundle.md").write_text("b", encoding="utf-8")
            fake = sdir / "codex"
            fake.write_text("#!/usr/bin/env bash\n" + FAKE_CODEX_CATALOG + "sleep 30 &\nwait\n", encoding="utf-8")
            fake.chmod(0o755)
            from unittest.mock import patch as _patch
            with _patch.object(m, "CODEX_BIN", str(fake)):
                adapter = m.CodexReviewAdapter(codex_bin=str(fake), timeout=2)
                res = adapter.review(
                    sdir / "bundle.md", {"usage": "기록형", "style": "민간", "output": "렌더형"},
                    {"title": "t", "meeting_date": "2026-09-17"},
                    {"version": 1, "files": [{"name": "minutes.md", "kind": "main",
                                               "path": str(sdir / "minutes" / "v1" / "minutes.md")}]},
                )
            self.assertFalse(res["ok"])
            self.assertIn("시간 초과", res["error"])
            log = sdir / "minutes" / "v2" / "trace" / "review.codex.log"
            self.assertTrue(log.is_file())
            self.assertIn("강제 종료", log.read_text(encoding="utf-8"))


class TestGlossaryHintAndLearn(unittest.TestCase):
    """단어집 2단계: 표기 힌트 줄·재개 학습 지시·학습 회수.

    실제 단어집 저장소·위키·캐시를 건드리지 않는다(모듈 기본 none).
    힌트·학습은 가짜 공급자 patch로만 검사한다.
    """

    class _FakeVocabProvider:
        name = "fake"

        def __init__(self, hints=(), learn_report=None):
            self._hints = list(hints)
            self.learn_calls = []
            self._learn_report = dict(learn_report) if learn_report else {
                "added": 0, "merged": 0, "kept": 0, "lint": {}}

        def hints(self, project_hint="", limit=40):
            return list(self._hints)

        def learn(self, entries, source="learned"):
            self.learn_calls.append((list(entries), source))
            return dict(self._learn_report)

    FAKE_HINTS = [
        {"variant": "비국", "canonical": "B국", "kind": "국가·지역",
         "status": "confirmed", "projects": []},
        {"variant": "비쿡", "canonical": "B국", "kind": "국가·지역",
         "status": "confirmed", "projects": []},
        {"variant": "지아이씨", "canonical": "GIC", "kind": "기관",
         "status": "tentative", "projects": []},
    ]

    def test_hint_clause_groups_variants(self):
        from unittest import mock
        fake = self._FakeVocabProvider(hints=self.FAKE_HINTS)
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        return_value=fake):
            clause = mmj.glossary_hint_clause({"project": "x"})
        self.assertTrue(clause.startswith("표기 힌트(단어집, 변이→표준어):"))
        self.assertIn("비국·비쿡→B국(국가·지역)", clause)
        self.assertIn("지아이씨→GIC(기관·미확정)", clause)

    def test_hint_clause_carries_answer_note(self):
        """답변에 나온 소속·직함(항목 메모)은 표준어 괄호에 붙는다."""
        from unittest import mock
        hints = [{"variant": "쑥사판", "canonical": "Souksavanh Phommachanh", "kind": "인물",
                  "status": "confirmed", "projects": [], "note": "VFS 대표"}]
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        return_value=self._FakeVocabProvider(hints=hints)):
            clause = mmj.glossary_hint_clause({"project": "x"})
        self.assertIn("쑥사판→Souksavanh Phommachanh(인물; VFS 대표)", clause)

    def test_bridge_clause_splits_user_confirmed_from_candidates(self):
        """자동 수집 후보는 검색 확인을 요구하고, 사용자 답변으로 확정된 항목은 그대로 쓰게 한다
        (답변으로만 알려진 사람은 위키에 없어 검색 확인이 늘 실패해 같은 질문이 되풀이됐다)."""
        from unittest import mock
        fake = self._FakeVocabProvider()
        fake.bridge = lambda text, limit=20: [
            {"heard": "솜차이", "canonical": "Somchai Keomany", "kind": "인물", "score": 1.0,
             "confirmed_by_user": False, "note": ""},
            {"heard": "쑥사완", "canonical": "Souksavanh Phommachanh", "kind": "인물", "score": 0.97,
             "confirmed_by_user": True, "note": "VFS 대표"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            (sdir / "meeting_input_bundle.md").write_text(
                "## [상세 전사 세그먼트]\n솜차이 씨와 쑥사완 씨\n", encoding="utf-8")
            with mock.patch("realminute.context.resolve_vocabulary_provider", return_value=fake):
                clause = mmj.glossary_bridge_clause(sdir, env={"MINUTES_GLOSSARY_BRIDGE": "1"})
        cand, _, conf = clause.partition("사용자 답변으로 확정:")
        self.assertIn("솜차이≈Somchai Keomany(인물)", cand)
        self.assertIn("검색으로 소속·문맥을 확인한 뒤 쓰고", cand)
        self.assertIn("쑥사완≈Souksavanh Phommachanh(인물; VFS 대표)", conf)
        self.assertIn("다시 묻지 않는다", conf)
        self.assertIn("이 대조는 표기만 정한다", clause)
        fake.bridge = lambda text, limit=20: [
            {"heard": "쑥사완", "canonical": "Souksavanh Phommachanh", "kind": "인물", "score": 0.97,
             "confirmed_by_user": True, "note": ""}]
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            (sdir / "meeting_input_bundle.md").write_text("## [상세 전사 세그먼트]\n쑥사완 씨\n", encoding="utf-8")
            with mock.patch("realminute.context.resolve_vocabulary_provider", return_value=fake):
                only = mmj.glossary_bridge_clause(sdir, env={"MINUTES_GLOSSARY_BRIDGE": "1"})
        self.assertNotIn("검색으로 소속·문맥을 확인한 뒤", only)  # 확정 항목만 있으면 검색 확인 문구가 없다
        self.assertIn("쑥사완≈Souksavanh Phommachanh(인물)", only)

    def test_answer_resume_asks_for_affiliation_note(self):
        """답변 학습 파일 형식에 답변에 나온 소속·직함 한 줄(evidence)이 있다 — 다음 회의 지시문에 붙는다."""
        with tempfile.TemporaryDirectory() as tmp:
            text = mmj.build_resume_message([{"id": "q1", "answer": "쑥사판은 VFS의 Souksavanh Phommachanh"}],
                                            current_version=1, next_version=2, session_dir=Path(tmp))
        self.assertIn("glossary_learned.json", text)
        self.assertIn('"evidence": "답변에 나온 소속·직함 한 줄', text)

    def test_hint_clause_empty_and_error(self):
        from unittest import mock
        fake = self._FakeVocabProvider(hints=[])
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        return_value=fake):
            self.assertEqual(mmj.glossary_hint_clause({}), "")
        boom = mock.Mock()
        boom.hints.side_effect = RuntimeError("boom")
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        return_value=boom):
            self.assertEqual(mmj.glossary_hint_clause({}), "")
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        side_effect=ValueError("bogus")):
            self.assertEqual(mmj.glossary_hint_clause({}), "")

    def test_prompts_carry_hint_and_none_by_default(self):
        from unittest import mock
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        fake = self._FakeVocabProvider(hints=self.FAKE_HINTS)
        with mock.patch("realminute.context.resolve_vocabulary_provider",
                        return_value=fake):
            prompt = mmj.build_prompt_text(profile, {"title": "t", "project": "x"})
            self.assertIn("표기 힌트", prompt)
            review = mmj.build_review_prompt_text(
                profile, {"title": "t", "project": "x"}, 1, 2)
            self.assertIn("표기 힌트", review)
        self.assertNotIn(
            "표기 힌트", mmj.build_prompt_text(profile, {"title": "t"}))
        self.assertNotIn(
            "표기 힌트",
            mmj.build_review_prompt_text(profile, {"title": "t"}, 1, 2))

    def test_bridge_clause_from_bundle_and_switch(self):
        """단어집 대조 줄: 전사 절만 대조하고, 후보를 표준어와 함께 내며, 스위치로 끈다."""
        from unittest import mock
        fake = self._FakeVocabProvider()
        seen = []

        def bridge(text, limit=20):
            seen.append(text)
            return ([{"heard": "솜차이", "canonical": "Somchai Keomany", "kind": "인물", "score": 1.0}]
                    if "솜차이" in text else [])

        fake.bridge = bridge
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            bundle = sdir / "meeting_input_bundle.md"
            bundle.write_text("# 번들\n## [상세 전사 세그먼트]\n솜차이 담당관이 말했다\n"
                              "<!-- ax:session-inputs -->\n참석자: 니파폰\n", encoding="utf-8")
            with mock.patch("realminute.context.resolve_vocabulary_provider", return_value=fake), \
                    mock.patch.dict(os.environ, {"MINUTES_GLOSSARY_BRIDGE": "1"}):
                self.assertEqual(mmj.glossary_bridge_clause(sdir, env={}), "")  # 기본은 끔
                clause = mmj.glossary_bridge_clause(sdir, env={"MINUTES_GLOSSARY_BRIDGE": "1"})
                self.assertTrue(clause.startswith("단어집 대조("))
                self.assertIn("솜차이≈Somchai Keomany(인물)", clause)
                self.assertIn("한글 음차를 새로 만들지 않는다", clause)
                self.assertIn("이 대조는 표기만 정한다", clause)  # 실명 귀속(F4)을 넘어서지 않게
                self.assertNotIn("니파폰", seen[-1])  # 참석자 절은 대조하지 않는다
                self.assertEqual(mmj.glossary_bridge_clause(sdir, env={"MINUTES_GLOSSARY_BRIDGE": "0"}), "")
                prompt = mmj.build_prompt_text(profile, {"title": "t", "project": "x"},
                                               session_dir=sdir, bundle_path=bundle)
                self.assertIn("단어집 대조", prompt)
                review = mmj.build_review_prompt_text(profile, {"title": "t", "project": "x"}, 1, 2,
                                                      session_dir=sdir)
                self.assertIn("단어집 대조", review)
        # 번들이 없거나 공급자에 대조가 없으면 줄을 내지 않는다.
        on = {"MINUTES_GLOSSARY_BRIDGE": "1"}
        self.assertEqual(mmj.glossary_bridge_clause(None, env=on), "")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "meeting_input_bundle.md").write_text("솜차이 담당관", encoding="utf-8")
            with mock.patch("realminute.context.resolve_vocabulary_provider",
                            return_value=self._FakeVocabProvider()):
                self.assertEqual(mmj.glossary_bridge_clause(Path(tmp), env=on), "")

    def test_resume_message_learn_file(self):
        msg = mmj.build_resume_message(
            [{"id": "q1", "answer": "B국"}], 1, 2, Path("/tmp/sess"))
        self.assertIn("minutes/v2/glossary_learned.json", msg)
        self.assertIn("question_id", msg)
        plain = mmj.build_resume_message([{"id": "q1", "answer": "B국"}])
        self.assertNotIn("glossary_learned.json", plain)
        self.assertNotIn("question_id", plain)

    def test_harvest_learns_entries(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "minutes" / "v3"
            vdir.mkdir(parents=True)
            (vdir / "glossary_learned.json").write_text(json.dumps([
                {"canonical": "B국", "kind": "국가·지역",
                 "misheard": ["비국"], "aliases": [], "question_id": "q1"},
                {"canonical": "GIC", "kind": "엉뚱한값",
                 "misheard": [], "aliases": ["지아이씨"]},
            ]), encoding="utf-8")
            fake = self._FakeVocabProvider(
                learn_report={"added": 1, "merged": 1, "kept": 0, "lint": {}})
            with mock.patch("realminute.context.resolve_vocabulary_provider",
                            return_value=fake):
                rep = mmj.harvest_glossary_learned(Path(tmp), 3, "sess1")
            self.assertEqual(rep["learned"], 2)
            self.assertEqual(len(fake.learn_calls), 1)
            entries, source = fake.learn_calls[0]
            self.assertEqual(source, "learned")
            self.assertEqual(len(entries), 2)
            by_canon = {e["canonical"]: e for e in entries}
            self.assertEqual(by_canon["GIC"]["kind"], "용어")
            self.assertEqual(
                by_canon["B국"]["evidence"],
                {"session": "sess1", "version": 3,
                 "question_id": "q1", "origin": "answer"})
            self.assertNotIn("question_id", by_canon["GIC"]["evidence"])
            # 회수 후 파일은 판본 trace로 그대로 둔다.
            self.assertTrue((vdir / "glossary_learned.json").is_file())

    def test_harvest_canonical_only_entry(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "glossary_learned.json").write_text(json.dumps([
                {"canonical": "OO공단", "kind": "기관"},
            ]), encoding="utf-8")
            fake = self._FakeVocabProvider(
                learn_report={"added": 1, "merged": 0, "kept": 0, "lint": {}})
            with mock.patch("realminute.context.resolve_vocabulary_provider",
                            return_value=fake):
                rep = mmj.harvest_glossary_learned(Path(tmp), 1, "sess1")
            self.assertEqual(rep["learned"], 1)
            entries, _ = fake.learn_calls[0]
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["misheard"], [])
            self.assertEqual(entries[0]["aliases"], [])

    def test_harvest_missing_broken_and_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"MINUTES_VOCAB_PROVIDER": "none"}
            self.assertEqual(
                mmj.harvest_glossary_learned(Path(tmp), 1, "s", env=env),
                {"learned": 0})
            vdir = Path(tmp) / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "glossary_learned.json").write_text("{깨짐", encoding="utf-8")
            rep = mmj.harvest_glossary_learned(Path(tmp), 1, "s", env=env)
            self.assertEqual(rep["learned"], 0)
            self.assertIn("error", rep)
            (vdir / "glossary_learned.json").write_text(
                json.dumps({"dict": "배열 아님"}), encoding="utf-8")
            rep = mmj.harvest_glossary_learned(Path(tmp), 1, "s", env=env)
            self.assertEqual(rep["learned"], 0)
            self.assertIn("error", rep)
            # 공급자가 Null이면 error 있고 예외 없음.
            (vdir / "glossary_learned.json").write_text(json.dumps([
                {"canonical": "B국", "kind": "국가·지역"},
            ]), encoding="utf-8")
            rep = mmj.harvest_glossary_learned(Path(tmp), 1, "s", env=env)
            self.assertEqual(rep["learned"], 0)
            self.assertIn("error", rep)


    def test_harvest_review_kwargs_tentative(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "minutes" / "v2"
            vdir.mkdir(parents=True)
            (vdir / "glossary_learned.json").write_text(json.dumps([
                {"canonical": "테스트국", "kind": "국가·지역",
                 "misheard": ["테스국"], "aliases": [],
                 "evidence": "검토 근거 한 줄"},
                {"canonical": "테스트기관", "kind": "기관"},
            ]), encoding="utf-8")
            fake = self._FakeVocabProvider(
                learn_report={"added": 2, "merged": 0, "kept": 0, "lint": {}})
            with mock.patch("realminute.context.resolve_vocabulary_provider",
                            return_value=fake):
                rep = mmj.harvest_glossary_learned(
                    Path(tmp), 2, "sess9",
                    status="tentative", origin="review", weight=5)
            self.assertEqual(rep["learned"], 2)
            entries, _ = fake.learn_calls[0]
            self.assertEqual(len(entries), 2)
            for entry in entries:
                self.assertEqual(entry["status"], "tentative")
                self.assertEqual(entry["weight"], 5)
                self.assertEqual(entry["evidence"]["origin"], "review")
                self.assertEqual(entry["evidence"]["session"], "sess9")
                self.assertEqual(entry["evidence"]["version"], 2)
            by_canon = {e["canonical"]: e for e in entries}
            self.assertEqual(
                by_canon["테스트국"]["evidence"]["note"], "검토 근거 한 줄")
            self.assertNotIn("note", by_canon["테스트기관"]["evidence"])

    def test_harvest_evidence_note_truncated_and_bad_status(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "glossary_learned.json").write_text(json.dumps([
                {"canonical": "테스트국", "kind": "국가·지역",
                 "evidence": "근" * 400},
            ]), encoding="utf-8")
            fake = self._FakeVocabProvider(
                learn_report={"added": 1, "merged": 0, "kept": 0, "lint": {}})
            with mock.patch("realminute.context.resolve_vocabulary_provider",
                            return_value=fake):
                rep = mmj.harvest_glossary_learned(
                    Path(tmp), 1, "s",
                    status="bogus", origin="review", weight=5)
            self.assertEqual(rep["learned"], 1)
            entries, _ = fake.learn_calls[0]
            self.assertEqual(entries[0]["status"], "confirmed")
            self.assertEqual(len(entries[0]["evidence"]["note"]), 300)

    def test_review_prompt_learn_file_clause(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "sess"
            session_dir.mkdir()
            prompt = mmj.build_review_prompt_text(
                {"usage": "기록형"}, {"title": "T"}, 1, 2,
                session_dir=session_dir,
            )
        self.assertIn("glossary_learned.json", prompt)
        self.assertIn("문장을 다듬거나", prompt)
        ban = prompt.index("raw/wiki에 쓰지 마라")
        self.assertLess(prompt.index("glossary_learned.json"), ban)
        self.assertLess(prompt.index("문장을 다듬거나"), ban)


class TestRequiredRuleInputs(unittest.TestCase):
    """REA-7: 모델 호출 전 필수 규칙 입력 검사.

    유료 호출 대신 mock 호출 횟수를 센다. 입력 누락이면 해당 단계의
    모델 호출·subprocess 실행·서버 시작·HTTP 요청이 0회다.
    """

    def _session(self, tmp: str):
        session_dir = Path(tmp) / "sess"
        session_dir.mkdir(parents=True, exist_ok=True)
        bundle = session_dir / "meeting_input_bundle.md"
        bundle.write_text("bundle", encoding="utf-8")
        return session_dir, bundle

    def _stand_in(self, tmp: str, name: str = "SKILL.md") -> Path:
        path = Path(tmp) / "skill" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# stand-in\n", encoding="utf-8")
        return path

    def _missing(self, tmp: str, *names: str):
        base = Path(tmp) / "noskill"
        return tuple(base / name for name in names)

    def test_helper_reports_missing_and_ready(self):
        from unittest import mock
        self.assertEqual(mmj.missing_required_inputs(()), [])
        with tempfile.TemporaryDirectory() as tmp:
            ready = self._stand_in(tmp)
            gone = self._missing(tmp, "writing-guide.md")[0]
            self.assertEqual(mmj.missing_required_inputs((ready,)), [])
            self.assertEqual(mmj.missing_required_inputs((ready, gone)), [str(gone)])
            err = mmj.required_inputs_error([str(gone)], role="authoring")
            self.assertFalse(err["ok"])
            self.assertIn("writing-guide.md", err["error"])
            self.assertIn("제품 규칙 설치", err["error"])
            self.assertIn("installation", err["error"])
            review_err = mmj.required_inputs_error([str(gone)], role="review")
            self.assertIn("검토(review)", review_err["error"])
            with mock.patch("subprocess.run") as sp:
                self.assertEqual(sp.call_count, 0)

    def test_default_authoring_requires_all_three_references(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            present = self._stand_in(tmp, "SKILL.md")
            gone = self._missing(tmp, "writing-guide.md")[0]
            fake_defaults = (
                present,
                self._stand_in(tmp, "meeting-master-schema.md"),
                gone,
            )
            with mock.patch.object(mmj, "DEFAULT_SKILL_VERSION_INPUTS", fake_defaults):
                adapter = OpencodeAuthoringAdapter(opencode_bin="no-such-opencode")
                argv = build_authoring_argv(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    sandbox_dir=session_dir,
                )
                with mock.patch("subprocess.run") as sp:
                    res = adapter.run(argv, bundle, {"usage": "기록형"})
                self.assertFalse(res["ok"])
                self.assertIn("writing-guide.md", res["error"])
                self.assertEqual(sp.call_count, 0)

    def test_authoring_missing_blocks_subprocess(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            missing = self._missing(tmp, "SKILL.md", "writing-guide.md")
            adapter = OpencodeAuthoringAdapter(
                opencode_bin="no-such-opencode", skill_files=missing)
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir, skill_files=(),
            )
            with mock.patch("subprocess.run") as sp:
                res = adapter.run(argv, bundle, {"usage": "기록형"})
            self.assertFalse(res["ok"])
            self.assertIn("SKILL.md", res["error"])
            self.assertIn("writing-guide.md", res["error"])
            self.assertEqual(sp.call_count, 0)
            # 재개 경로도 같은 원칙을 지킨다
            with mock.patch("subprocess.run") as sp2:
                resumed = adapter.resume(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    [{"id": "q1", "answer": "답변"}], "stub-sess-1")
            self.assertFalse(resumed["ok"])
            self.assertEqual(sp2.call_count, 0)

    def test_review_missing_blocks_and_keeps_draft(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            draft = session_dir / "minutes" / "v1" / "minutes.md"
            draft.parent.mkdir(parents=True)
            draft.write_text("draft", encoding="utf-8")
            missing = self._missing(tmp, "review-checklist.md")[0]
            adapter = OpencodeAuthoringAdapter(
                opencode_bin="no-such-opencode",
                review_skill_files=(self._stand_in(tmp, "schema.md"), missing),
            )
            with mock.patch("subprocess.run") as sp:
                res = adapter.review(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    {"version": 1, "files": []},
                )
            self.assertFalse(res["ok"])
            self.assertIn("review-checklist.md", res["error"])
            self.assertEqual(sp.call_count, 0)
            self.assertEqual(draft.read_text(encoding="utf-8"), "draft")

    def test_present_inputs_keep_existing_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            adapter = OpencodeAuthoringAdapter(opencode_bin="no-such-opencode")
            self.assertIsNone(adapter._check_authoring_inputs())
            self.assertIsNone(adapter._check_review_inputs())
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir,
            )
            self.assertEqual(argv[1], "run")
            self.assertIn(SKILL_AGENT_NAME, argv)

    def test_custom_inputs_not_widened(self):
        with tempfile.TemporaryDirectory() as tmp:
            single = (self._stand_in(tmp),)
            narrow = OpencodeAuthoringAdapter(
                opencode_bin="no-such-opencode", skill_files=single)
            self.assertIsNone(narrow._check_authoring_inputs())
            gone = self._missing(tmp, "only-this.md")[0]
            strict = OpencodeAuthoringAdapter(
                opencode_bin="no-such-opencode", skill_files=(gone,))
            failed = strict._check_authoring_inputs()
            self.assertIsNotNone(failed)
            self.assertIn("only-this.md", failed["error"])
            self.assertNotIn("writing-guide.md", failed["error"])

    def test_hosted_mode_missing_blocks(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            agent_dir = Path(tmp) / "agent-empty"
            agent_dir.mkdir()
            env = {"MINUTES_HOSTED_MODE": "1", "MINUTES_AGENT_DIR": str(agent_dir)}
            with mock.patch.dict(os.environ, env):
                runner = OpencodeAuthoringAdapter(skill_files=mmj.hosted_skill_inputs())
                self.assertIsNotNone(runner._check_authoring_inputs())
                argv = build_authoring_argv(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    sandbox_dir=session_dir, skill_files=(),
                )
                with mock.patch("subprocess.run") as sp:
                    res = runner.run(argv, bundle, {"usage": "기록형"})
                self.assertFalse(res["ok"])
                self.assertIn("SKILL.md", res["error"])
                self.assertEqual(sp.call_count, 0)

    def test_server_runner_missing_blocks_before_server(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            missing = self._missing(tmp, "SKILL.md")[0]
            review_missing = self._missing(tmp, "review-checklist.md")[0]
            server = mock.Mock()
            runner = mmj.OpencodeServerRunner(
                server=server,
                skill_files=(missing,),
                review_skill_files=(review_missing,),
            )
            argv = mmj.build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir, skill_files=(),
            )
            res = runner.run(argv, bundle, {"usage": "기록형"})
            self.assertFalse(res["ok"])
            self.assertIn("SKILL.md", res["error"])
            resumed = runner.resume(
                bundle, {"usage": "기록형"}, {"title": "T"}, [], None)
            self.assertFalse(resumed["ok"])
            revised = runner.revise(
                bundle, {"usage": "기록형"}, {"title": "T"}, "고쳐라", None)
            self.assertFalse(revised["ok"])
            reviewed = runner.review(
                bundle, {"usage": "기록형"}, {"title": "T"}, {})
            self.assertFalse(reviewed["ok"])
            self.assertIn("review-checklist.md", reviewed["error"])
            server.ensure_running.assert_not_called()

    def test_claude_authoring_missing_blocks(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            missing = self._missing(tmp, "SKILL.md")[0]
            adapter = ClaudeAuthoringAdapter(
                claude_bin="no-such-claude", skill_files=(missing,))
            argv = mmj.build_claude_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir,
            )
            with mock.patch("subprocess.run") as sp:
                res = adapter.run(argv, bundle, {"usage": "기록형"})
            self.assertFalse(res["ok"])
            self.assertIn("SKILL.md", res["error"])
            self.assertEqual(sp.call_count, 0)
            with mock.patch("subprocess.run") as sp2:
                resumed = adapter.resume(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    [{"id": "q1", "answer": "답변"}], None)
            self.assertFalse(resumed["ok"])
            self.assertEqual(sp2.call_count, 0)

    def test_claude_and_codex_review_missing_block(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            missing = self._missing(tmp, "review-checklist.md")[0]
            opus = ClaudeReviewAdapter(
                claude_bin="no-such-claude", review_skill_files=(missing,))
            with mock.patch("subprocess.run") as sp:
                opus_res = opus.review(
                    bundle, {"usage": "기록형"}, {"title": "T"}, {})
            self.assertFalse(opus_res["ok"])
            self.assertIn("review-checklist.md", opus_res["error"])
            self.assertIn("검토(review)", opus_res["error"])
            self.assertEqual(sp.call_count, 0)
            codex = CodexReviewAdapter(review_skill_files=(missing,))
            with mock.patch("subprocess.Popen") as popen:
                codex_res = codex.review(
                    bundle, {"usage": "기록형"}, {"title": "T"}, {})
            self.assertFalse(codex_res["ok"])
            self.assertIn("review-checklist.md", codex_res["error"])
            self.assertEqual(popen.call_count, 0)

    def _review_draft(self, session_dir: Path) -> Path:
        draft = session_dir / "minutes" / "v1" / "minutes.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text("draft", encoding="utf-8")
        return draft

    def _fake_claude_run(self, session_dir: Path):
        import subprocess

        def _run(argv, **kwargs):
            target = session_dir / "minutes" / "v2" / "minutes.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# v2\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "REVIEW-OK", "")

        return _run

    def test_claude_review_reaches_subprocess_without_authoring_inputs(self):
        """REA-11: 검토 입력만 있으면 검토가 subprocess에 도달한다.

        작성 입력 누락이 검토를 막지 않는다. 작성·재개 검사는 유지된다.
        """
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            draft = self._review_draft(session_dir)
            authoring_missing = self._missing(tmp, "SKILL.md")
            review_present = (
                self._stand_in(tmp, "meeting-master-schema.md"),
                self._stand_in(tmp, "review-checklist.md"),
            )
            opus = ClaudeReviewAdapter(
                claude_bin="no-such-claude",
                skill_files=authoring_missing,
                review_skill_files=review_present,
            )
            with mock.patch(
                "subprocess.run",
                side_effect=self._fake_claude_run(session_dir),
            ) as sp:
                res = opus.review(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    {"version": 1, "files": []},
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(sp.call_count, 1)
            self.assertEqual(draft.read_text(encoding="utf-8"), "draft")
            # 작성·재개 검사는 유지된다: 같은 작성 누락에서 호출 0회
            author = ClaudeAuthoringAdapter(
                claude_bin="no-such-claude", skill_files=authoring_missing)
            argv = mmj.build_claude_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir,
            )
            with mock.patch("subprocess.run") as sp2:
                blocked = author.run(argv, bundle, {"usage": "기록형"})
            self.assertFalse(blocked["ok"])
            self.assertIn("SKILL.md", blocked["error"])
            self.assertEqual(sp2.call_count, 0)
            with mock.patch("subprocess.run") as sp3:
                resumed = author.resume(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    [{"id": "q1", "answer": "답변"}], None)
            self.assertFalse(resumed["ok"])
            self.assertEqual(sp3.call_count, 0)

    def test_claude_review_default_inputs_role_separation(self):
        """REA-11 기본 경로: 기본 작성 입력이 없어도 기본 검토 입력이면 도달한다."""
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            self._review_draft(session_dir)
            gone = self._missing(tmp, "writing-guide.md")[0]
            fake_defaults = (
                self._stand_in(tmp, "SKILL.md"),
                self._stand_in(tmp, "meeting-master-schema.md"),
                gone,
            )
            with mock.patch.object(
                mmj, "DEFAULT_SKILL_VERSION_INPUTS", fake_defaults,
            ):
                opus = ClaudeReviewAdapter(claude_bin="no-such-claude")
                with mock.patch(
                    "subprocess.run",
                    side_effect=self._fake_claude_run(session_dir),
                ) as sp:
                    res = opus.review(
                        bundle, {"usage": "기록형"}, {"title": "T"},
                        {"version": 1, "files": []},
                    )
            self.assertTrue(res["ok"], res)
            self.assertEqual(sp.call_count, 1)

    def test_claude_review_hosted_without_authoring_inputs(self):
        """REA-11 hosted 경로: 검토 파일만 있는 호스트에서 검토가 도달한다."""
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            self._review_draft(session_dir)
            refs = (Path(tmp) / "agent" / ".agents" / "skills"
                    / "meeting-minutes-pipeline" / "references")
            refs.mkdir(parents=True)
            (refs / "meeting-master-schema.md").write_text("# schema\n")
            (refs / "review-checklist.md").write_text("# review\n")
            env = {"MINUTES_HOSTED_MODE": "1",
                   "MINUTES_AGENT_DIR": str(Path(tmp) / "agent")}
            with mock.patch.dict(os.environ, env):
                opus = ClaudeReviewAdapter(claude_bin="no-such-claude")
                self.assertIsNone(opus._check_review_inputs())
                self.assertIsNotNone(opus._check_authoring_inputs())
                with mock.patch(
                    "subprocess.run",
                    side_effect=self._fake_claude_run(session_dir),
                ) as sp:
                    res = opus.review(
                        bundle, {"usage": "기록형"}, {"title": "T"},
                        {"version": 1, "files": []},
                    )
            self.assertTrue(res["ok"], res)
            self.assertEqual(sp.call_count, 1)


class TestRea23AuthoringRuleInputs(unittest.TestCase):
    """REA-23: hosted 필수 규칙 누락 차단과 작성 규칙 3건 실제 전달.

    일반/hosted 각각 CLI subprocess와 서버 프롬프트 경계에
    작성 규칙 3건·검토 2건이 정확히 전달된다. 공통 녹음 시각
    프롬프트는 meeting-master-schema의 일시 규칙을 가리킨다.
    """

    AUTHORING_NAMES = ("SKILL.md", "meeting-master-schema.md", "writing-guide.md")
    REVIEW_NAMES = ("meeting-master-schema.md", "review-checklist.md")

    def _session(self, tmp):
        session_dir = Path(tmp) / "sess"
        session_dir.mkdir(parents=True, exist_ok=True)
        bundle = session_dir / "meeting_input_bundle.md"
        bundle.write_text("bundle", encoding="utf-8")
        return session_dir, bundle

    def test_default_skill_inputs_reuse_version_inputs(self):
        self.assertIs(mmj.DEFAULT_SKILL_INPUTS, mmj.DEFAULT_SKILL_VERSION_INPUTS)
        self.assertEqual([p.name for p in mmj.DEFAULT_SKILL_INPUTS],
                         list(self.AUTHORING_NAMES))

    def test_hosted_inputs_are_three_authoring_and_two_review(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            agent_dir = Path(tmp) / "agent"
            skill = agent_dir / ".agents" / "skills" / "meeting-minutes-pipeline"
            (skill / "references").mkdir(parents=True)
            (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            for name in ("meeting-master-schema.md", "writing-guide.md",
                         "review-checklist.md"):
                (skill / "references" / name).write_text("# ref\n", encoding="utf-8")
            env = {"MINUTES_HOSTED_MODE": "1",
                   "MINUTES_AGENT_DIR": str(agent_dir)}
            with mock.patch.dict(os.environ, env):
                authoring = mmj.hosted_skill_inputs(False)
                review = mmj.hosted_skill_inputs(review=True)
        self.assertEqual([p.name for p in authoring], list(self.AUTHORING_NAMES))
        self.assertEqual([p.name for p in review], list(self.REVIEW_NAMES))

    def test_authoring_argv_carries_three_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir,
            )
            attached = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
            names = [Path(a).name for a in attached]
            for expected in self.AUTHORING_NAMES:
                self.assertIn(expected, names)

    def test_hosted_argv_carries_three_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            hosted = []
            for name in self.AUTHORING_NAMES:
                path = Path(tmp) / "skill" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# rule\n", encoding="utf-8")
                hosted.append(path)
            argv = build_authoring_argv(
                bundle, {"usage": "기록형"}, {"title": "T"},
                sandbox_dir=session_dir, skill_files=tuple(hosted),
            )
            attached = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
            self.assertEqual(
                sorted(Path(a).name for a in attached
                       if Path(a).name in self.AUTHORING_NAMES),
                sorted(self.AUTHORING_NAMES))

    def test_server_parts_carry_three_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for name in self.AUTHORING_NAMES:
                path = Path(tmp) / name
                path.write_text("# rule\n", encoding="utf-8")
                files.append(str(path))
            _, attached = mmj.OpencodeServerRunner._build_message("작성하라", files)
            self.assertEqual(sorted(item["name"] for item in attached),
                             sorted(self.AUTHORING_NAMES))

    def _hosted_agent_dir(self, tmp, missing):
        agent_dir = Path(tmp) / "agent"
        skill = agent_dir / ".agents" / "skills" / "meeting-minutes-pipeline"
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        for name in ("meeting-master-schema.md", "writing-guide.md"):
            (skill / "references" / name).write_text("# ref\n", encoding="utf-8")
        target = (skill / missing if missing == "SKILL.md"
                  else skill / "references" / missing)
        target.unlink()
        return agent_dir

    def test_hosted_each_missing_rule_blocks_subprocess(self):
        from unittest import mock
        for missing_name in self.AUTHORING_NAMES:
            with tempfile.TemporaryDirectory() as tmp:
                session_dir, bundle = self._session(tmp)
                agent_dir = self._hosted_agent_dir(tmp, missing_name)
                env = {"MINUTES_HOSTED_MODE": "1",
                       "MINUTES_AGENT_DIR": str(agent_dir)}
                with mock.patch.dict(os.environ, env):
                    runner = build_authoring_runner()
                    blocked = runner._check_authoring_inputs()
                    self.assertIsNotNone(blocked, missing_name)
                    self.assertIn(missing_name, blocked["error"])
                    argv = build_authoring_argv(
                        bundle, {"usage": "기록형"}, {"title": "T"},
                        sandbox_dir=session_dir, skill_files=(),
                    )
                    with mock.patch("subprocess.run") as sp:
                        res = runner.run(argv, bundle, {"usage": "기록형"})
                    self.assertFalse(res["ok"])
                    self.assertIn(missing_name, res["error"])
                    self.assertEqual(sp.call_count, 0)

    def test_server_each_missing_rule_blocks_before_start(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, bundle = self._session(tmp)
            present = {}
            for name in self.AUTHORING_NAMES:
                path = Path(tmp) / "skill" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# rule\n", encoding="utf-8")
                present[name] = path
            base = Path(tmp) / "noskill"
            for missing_name in self.AUTHORING_NAMES:
                skill_files = tuple(
                    present[name] if name != missing_name else base / missing_name
                    for name in self.AUTHORING_NAMES)
                server = mock.Mock()
                runner = mmj.OpencodeServerRunner(
                    server=server, skill_files=skill_files)
                argv = mmj.build_authoring_argv(
                    bundle, {"usage": "기록형"}, {"title": "T"},
                    sandbox_dir=session_dir, skill_files=(),
                )
                res = runner.run(argv, bundle, {"usage": "기록형"})
                self.assertFalse(res["ok"], missing_name)
                self.assertIn(missing_name, res["error"])
                server.ensure_running.assert_not_called()

    def test_recording_time_clause_points_to_schema(self):
        clause = build_recording_time_clause(
            {"recording_source": "portal_recording",
             "recording_started_at": "2026-10-01T10:00:00+09:00"})
        self.assertIn("meeting-master-schema", clause)
        self.assertNotIn("writing-guide", clause)


class MinutesSkillDirTest(unittest.TestCase):
    """The minutes skill is found under its current name, else its pre-rename name."""

    def test_prefers_current_name_then_old_name(self):
        from realminute import job
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills = root / ".agents" / "skills"
            self.assertEqual(job.minutes_skill_dir(root).name, "draft-minutes")
            (skills / "meeting-minutes-pipeline").mkdir(parents=True)
            self.assertEqual(job.minutes_skill_dir(root).name, "meeting-minutes-pipeline")
            (skills / "draft-minutes").mkdir()
            self.assertEqual(job.minutes_skill_dir(root).name, "draft-minutes")


class TestJobLanes187(unittest.TestCase):
    """#187: 전사·작성·발행 차선 분리 + 대기 순번 안내."""

    def test_failing_factory_leaves_no_phantom_in_queue(self):
        """작업 만들기가 실패해도 대기 순번 장부에 유령이 남지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            runner = SingleJobRunner(JobStore(Path(tmp)))
            try:
                def bad_factory(job_id):
                    raise RuntimeError("boom")

                with self.assertRaises(RuntimeError):
                    runner.submit("meet-bad", "minutes", {}, bad_factory)
                self.assertEqual(len(runner._pending["transcribe"]), 0)
                self.assertEqual(runner._job_lane, {})
            finally:
                runner.close()

    def test_lane_routing(self):
        self.assertEqual(mmj.job_lane_for("minutes", {}), "transcribe")
        self.assertEqual(mmj.job_lane_for("minutes", {"kind": "revise"}), "author")
        self.assertEqual(mmj.job_lane_for("minutes", {"kind": "review_only"}), "author")
        self.assertEqual(mmj.job_lane_for("ingest", {}), "publish")
        self.assertEqual(mmj.job_lane_for("ingest", {"kind": "revise"}), "publish")

    def test_slow_transcription_does_not_block_author_and_publish(self):
        """긴 전사가 도는 동안 다른 회의의 작성·발행이 끝난다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            slow_started = threading.Event()
            release_slow = threading.Event()
            author_done = threading.Event()
            publish_done = threading.Event()
            try:
                def slow_factory(job_id):
                    def run():
                        slow_started.set()
                        self.assertTrue(release_slow.wait(timeout=10))
                        store.update(job_id, stage="transcribed")
                    return run

                def author_factory(job_id):
                    def run():
                        store.update(job_id, stage="review_pending")
                        author_done.set()
                    return run

                def publish_factory(job_id):
                    def run():
                        store.update(job_id, stage="review_pending")
                        publish_done.set()
                    return run

                slow, is_new = runner.submit("meet-slow", "minutes", {}, slow_factory)
                self.assertTrue(is_new)
                self.assertTrue(slow_started.wait(timeout=10))
                time.sleep(0.3)
                author, is_new = runner.submit(
                    "meet-next", "minutes", {"kind": "revise"}, author_factory)
                self.assertTrue(is_new)
                published, is_new = runner.submit(
                    "meet-next", "ingest",
                    {"ingest_request_id": "r1", "version": 1}, publish_factory)
                self.assertTrue(is_new)
                # 느린 전사 게이트를 닫아 둔 채로 끝난다 — 단일 큐에서는 시간 안에 못 끝난다.
                self.assertTrue(author_done.wait(timeout=5), "작성 차선이 느린 전사에 막힘")
                self.assertTrue(publish_done.wait(timeout=5), "발행 차선이 느린 전사에 막힘")
                self.assertFalse(release_slow.is_set())
                self.assertEqual(store.load(slow["job_id"])["stage"], "running")
                self.assertEqual(store.load(author["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(published["job_id"])["stage"], "review_pending")
            finally:
                release_slow.set()
                runner.close(timeout=5.0)

    def test_queue_positions_reported_and_updated(self):
        """대기 순번이 접수 순서대로 매겨지고 풀리면 앞으로 당겨진다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            gate = threading.Event()
            first_running = threading.Event()
            try:
                def block_factory(job_id):
                    def run():
                        first_running.set()
                        self.assertTrue(gate.wait(timeout=10))
                        store.update(job_id, stage="review_pending")
                    return run

                first, _ = runner.submit("s-first", "minutes", {}, block_factory)
                self.assertTrue(first_running.wait(timeout=10))
                second, _ = runner.submit(
                    "s-second", "minutes", {},
                    lambda jid: lambda: store.update(jid, stage="review_pending"))
                third, _ = runner.submit(
                    "s-third", "minutes", {},
                    lambda jid: lambda: store.update(jid, stage="review_pending"))
                self.assertEqual(runner.queue_position(second["job_id"]), 1)
                self.assertEqual(runner.queue_position(third["job_id"]), 2)
                info = runner.queue_info(third["job_id"])
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["lane"], "transcribe")
                self.assertEqual(info["depth"], 2)
                gate.set()
                deadline = time.time() + 10
                while time.time() < deadline:
                    if (store.load(second["job_id"]) or {}).get("stage") == "review_pending" \
                            and (store.load(third["job_id"]) or {}).get("stage") == "review_pending":
                        break
                    time.sleep(0.05)
                self.assertEqual(store.load(second["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(third["job_id"])["stage"], "review_pending")
                self.assertIsNone(runner.queue_info(second["job_id"]))
                self.assertIsNone(runner.queue_info(third["job_id"]))
                self.assertIsNone(runner.queue_position(second["job_id"]))
            finally:
                gate.set()
                runner.close(timeout=5.0)

    def test_same_session_never_runs_two_lanes_at_once(self):
        """같은 회의는 차선을 가로질러도 동시에 돌지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            guard = threading.Lock()
            live = {"now": 0, "peak": 0}
            both_done = threading.Event()
            finished: list = []
            try:
                def tracked_factory(job_id):
                    def run():
                        with guard:
                            live["now"] += 1
                            live["peak"] = max(live["peak"], live["now"])
                        try:
                            time.sleep(0.2)
                            store.update(job_id, stage="review_pending")
                        finally:
                            with guard:
                                live["now"] -= 1
                        finished.append(job_id)
                        if len(finished) == 2:
                            both_done.set()
                    return run

                minutes_job, is_new = runner.submit(
                    "meet-same", "minutes", {}, tracked_factory)
                self.assertTrue(is_new)
                ingest_job, is_new = runner.submit(
                    "meet-same", "ingest",
                    {"ingest_request_id": "r1", "version": 1}, tracked_factory)
                self.assertTrue(is_new)
                self.assertTrue(both_done.wait(timeout=10))
                self.assertEqual(live["peak"], 1)
                self.assertEqual(store.load(minutes_job["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(ingest_job["job_id"])["stage"], "review_pending")
            finally:
                runner.close(timeout=5.0)


class TestPaidModelLock187(unittest.TestCase):
    """차선이 나뉘어도 유료 모델 호출은 한 번에 하나, 전사는 그 밖이다 (#187)."""

    def _runner(self, tmp):
        store = JobStore(Path(tmp))
        return store, SingleJobRunner(store)

    def test_authoring_steps_from_two_lanes_never_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            first_in = threading.Event()
            second_waiting = threading.Event()
            second_in = threading.Event()
            state = {"overlap": None}
            try:
                def first_step():
                    first_in.set()
                    # 잠금이 없다면 둘째가 곧바로 들어온다. 있으면 이 대기가 시간 초과로 끝난다.
                    state["entered_while_first"] = second_in.wait(timeout=0.5)

                def second_step():
                    second_in.set()

                def first_factory(job_id):
                    def run():
                        mmj.call_paid_model(first_step)
                        store.update(job_id, stage="review_pending")
                    return run

                def second_factory(job_id):
                    def run():
                        second_waiting.set()
                        mmj.call_paid_model(second_step)
                        store.update(job_id, stage="review_pending")
                    return run

                one, _ = runner.submit("s-one", "minutes", {}, first_factory)  # 전사 차선
                self.assertTrue(first_in.wait(timeout=10))
                two, _ = runner.submit(
                    "s-two", "minutes", {"kind": "revise"}, second_factory)  # 작성 차선
                self.assertEqual(runner.queue_info(two["job_id"])["lane"], "author")
                self.assertTrue(second_waiting.wait(timeout=10))
                deadline = time.time() + 10
                while time.time() < deadline and (
                        store.load(two["job_id"]) or {}).get("stage") != "review_pending":
                    time.sleep(0.02)
                self.assertEqual(store.load(two["job_id"])["stage"], "review_pending")
                self.assertTrue(second_in.is_set())
                self.assertFalse(state["entered_while_first"],
                                 "두 작성 호출이 동시에 돌았다")
            finally:
                runner.close(timeout=5.0)

    def test_transcription_overlaps_an_authoring_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            transcribing = threading.Event()
            release = threading.Event()
            author_done = threading.Event()
            try:
                def slow_transcribe(job_id):
                    def run():
                        transcribing.set()  # 잠금을 쓰지 않는다
                        self.assertTrue(release.wait(timeout=10))
                        store.update(job_id, stage="review_pending")
                    return run

                def author(job_id):
                    def run():
                        mmj.call_paid_model(lambda: None)
                        store.update(job_id, stage="review_pending")
                        author_done.set()
                    return run

                slow, _ = runner.submit("s-slow", "minutes", {}, slow_transcribe)
                self.assertTrue(transcribing.wait(timeout=10))
                runner.submit("s-other", "minutes", {"kind": "revise"}, author)
                self.assertTrue(author_done.wait(timeout=5), "전사가 작성 호출을 막았다")
                self.assertFalse(release.is_set())
                self.assertEqual(store.load(slow["job_id"])["stage"], "running")
            finally:
                release.set()
                runner.close(timeout=5.0)

    def test_queue_info_reports_jobs_ahead_including_the_running_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            gate = threading.Event()
            running = threading.Event()
            try:
                def block(job_id):
                    def run():
                        running.set()
                        self.assertTrue(gate.wait(timeout=10))
                        store.update(job_id, stage="review_pending")
                    return run

                runner.submit("a-1", "minutes", {}, block)
                self.assertTrue(running.wait(timeout=10))
                quick = lambda jid: (lambda: store.update(jid, stage="review_pending"))
                second, _ = runner.submit("a-2", "minutes", {}, quick)
                third, _ = runner.submit("a-3", "minutes", {}, quick)
                info2 = runner.queue_info(second["job_id"])
                info3 = runner.queue_info(third["job_id"])
                self.assertEqual((info2["position"], info2["ahead"], info2["running"]), (1, 1, True))
                self.assertEqual((info3["position"], info3["ahead"], info3["depth"]), (2, 2, 2))
            finally:
                gate.set()
                runner.close(timeout=5.0)

    def test_job_waiting_for_its_session_is_reported_as_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            gate = threading.Event()
            running = threading.Event()
            try:
                def block(job_id):
                    def run():
                        running.set()
                        self.assertTrue(gate.wait(timeout=10))
                        store.update(job_id, stage="review_pending")
                    return run

                runner.submit("same", "minutes", {}, block)  # 전사 차선, 같은 회의
                self.assertTrue(running.wait(timeout=10))
                revise, _ = runner.submit(
                    "same", "ingest", {}, lambda jid: (lambda: store.update(jid, stage="review_pending")))
                deadline = time.time() + 10
                info = runner.queue_info(revise["job_id"])
                while time.time() < deadline and not info.get("blocked"):
                    time.sleep(0.02)
                    info = runner.queue_info(revise["job_id"])
                self.assertTrue(info.get("blocked"), "같은 회의를 기다리는 상태가 보이지 않는다")
                self.assertEqual((info["position"], info["running"], info["ahead"]), (1, False, 0))
                gate.set()
                deadline = time.time() + 10
                while time.time() < deadline and runner.queue_info(revise["job_id"]) is not None:
                    time.sleep(0.02)
                self.assertIsNone(runner.queue_info(revise["job_id"]))
            finally:
                gate.set()
                runner.close(timeout=5.0)


class TestTranscriptionFreeRouting187(unittest.TestCase):
    """#187 검토: 검증된 전사가 있는 보통 회의록 요청도 작성 차선으로.

    revise/review_only가 아닌 보통 minutes 요청(`kind` 없음)도 전사가
    필요 없으면(`transcription_free`) 작성 차선을 탄다. 긴 전사가 도는
    동안 다른 회의의 보통 작성·발행이 끝나야 한다.
    """

    def _runner(self, tmp):
        store = JobStore(Path(tmp))
        return store, SingleJobRunner(store)

    def test_lane_routing_transcription_free(self):
        self.assertEqual(
            mmj.job_lane_for("minutes", {"reuse_transcript": True,
                                         "transcription_free": True}),
            "author")
        self.assertEqual(
            mmj.job_lane_for("minutes", {"memo_only": True,
                                         "transcription_free": True}),
            "author")
        # 표시가 없거나 False면 예전대로 전사 차선이다.
        self.assertEqual(mmj.job_lane_for("minutes", {}), "transcribe")
        self.assertEqual(
            mmj.job_lane_for("minutes", {"reuse_transcript": True}), "transcribe")
        self.assertEqual(
            mmj.job_lane_for("minutes", {"transcription_free": False}),
            "transcribe")
        # 발행은 그대로 발행 차선이다.
        self.assertEqual(
            mmj.job_lane_for("ingest", {"transcription_free": True}), "publish")

    def test_verified_minutes_and_publish_finish_during_slow_transcription(self):
        """긴 전사(보통 요청)가 도는 동안 검증된 전사의 보통 작성·발행이 끝난다."""
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            slow_started = threading.Event()
            release_slow = threading.Event()
            author_started = threading.Event()
            author_gate = threading.Event()
            author_done = threading.Event()
            publish_done = threading.Event()
            try:
                def slow_factory(job_id):
                    def run():
                        slow_started.set()
                        self.assertTrue(release_slow.wait(timeout=10))
                        store.update(job_id, stage="transcribed")
                    return run

                def author_factory(job_id):
                    def run():
                        author_started.set()
                        self.assertTrue(author_gate.wait(timeout=10))
                        store.update(job_id, stage="review_pending")
                        author_done.set()
                    return run

                def publish_factory(job_id):
                    def run():
                        store.update(job_id, stage="review_pending")
                        publish_done.set()
                    return run

                slow, _ = runner.submit("meet-slow", "minutes", {}, slow_factory)
                self.assertTrue(slow_started.wait(timeout=10))
                time.sleep(0.3)
                # 보통 회의록 요청: kind 없음, 검증된 전사 재사용 표시만 있다.
                author, _ = runner.submit(
                    "meet-next", "minutes",
                    {"reuse_transcript": True, "transcription_free": True},
                    author_factory)
                published, _ = runner.submit(
                    "meet-next", "ingest",
                    {"ingest_request_id": "r1", "version": 1}, publish_factory)
                self.assertTrue(author_started.wait(timeout=10))
                info = runner.queue_info(author["job_id"])
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["lane"], "author")
                author_gate.set()
                self.assertTrue(author_done.wait(timeout=5), "보통 작성이 느린 전사에 막힘")
                self.assertTrue(publish_done.wait(timeout=5), "발행이 느린 전사에 막힘")
                self.assertFalse(release_slow.is_set())
                self.assertEqual(store.load(slow["job_id"])["stage"], "running")
                self.assertEqual(store.load(author["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(published["job_id"])["stage"], "review_pending")
            finally:
                author_gate.set()
                release_slow.set()
                runner.close(timeout=5.0)

    def test_handoff_frees_transcribe_lane_for_next_transcription(self):
        """전사가 끝난 작업은 작성 차선으로 넘기고 전사 차선을 비운다 (#187).

        넘긴 뒤 전사 차선에서는 같은 회의의 세션 소유권도 이어져, 같은
        회의의 발행은 작성이 끝난 뒤에 돈다. 모르는 작업·같은 차선 넘김은
        False로 가만히 둔다.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store, runner = self._runner(tmp)
            self.assertFalse(runner.handoff_to_lane("no-such-job", "s-x", "author", lambda: None))
            author_gate = threading.Event()
            author_started = threading.Event()
            author_done = threading.Event()
            publish_done = threading.Event()
            try:
                def transcribe_factory(job_id):
                    def run():
                        store.update(job_id, stage="transcribed")

                        def continued():
                            author_started.set()
                            self.assertTrue(author_gate.wait(timeout=10))
                            store.update(job_id, stage="review_pending")
                            author_done.set()

                        handed = runner.handoff_to_lane(
                            job_id, "s-full", "author", continued)
                        self.assertTrue(handed, "전사→작성 넘김 실패")
                        # 같은 차선으로 다시 넘기면 가만히 둔다.
                        self.assertFalse(runner.handoff_to_lane(
                            job_id, "s-full", "author", continued))
                    return run

                def publish_factory(job_id):
                    def run():
                        store.update(job_id, stage="done")
                        publish_done.set()
                    return run

                full, _ = runner.submit("s-full", "minutes", {}, transcribe_factory)
                self.assertTrue(author_started.wait(timeout=10))
                # 전사 차선은 비었고 장부는 작성 차선의 실행 중으로 보인다.
                self.assertIsNone(runner._running["transcribe"])
                info = runner.queue_info(full["job_id"])
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(
                    (info["lane"], info["position"], info["running"]),
                    ("author", 0, True))
                # 같은 회의의 발행은 작성이 세션을 쥐고 있어 기다린다.
                pub, _ = runner.submit(
                    "s-full", "ingest",
                    {"ingest_request_id": "r1", "version": 1}, publish_factory)
                deadline = time.time() + 10
                blocked = runner.queue_info(pub["job_id"])
                while time.time() < deadline and not (blocked or {}).get("blocked"):
                    time.sleep(0.02)
                    blocked = runner.queue_info(pub["job_id"])
                self.assertTrue((blocked or {}).get("blocked"),
                                "같은 회의를 기다리는 발행이 보이지 않는다")
                self.assertFalse(publish_done.is_set())
                author_gate.set()
                self.assertTrue(author_done.wait(timeout=10))
                self.assertTrue(publish_done.wait(timeout=10))
                self.assertEqual(store.load(full["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(pub["job_id"])["stage"], "done")
            finally:
                author_gate.set()
                runner.close(timeout=5.0)


class TestHandoffDoesNotQueueBehindBlockedLane187(unittest.TestCase):
    """#187 review: a handoff must not wait behind a lane worker that is itself
    waiting for the session the handing-off job still owns."""

    def test_cancel_and_resubmit_does_not_deadlock_author_lane(self):
        import unittest.mock

        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = SingleJobRunner(store)
            original_gate = threading.Event()
            original_started = threading.Event()
            replacement_blocked = threading.Event()
            other_done = threading.Event()
            replacement_done = threading.Event()
            outcome = {}
            real_sleep = time.sleep

            def watching_sleep(seconds):
                # The author worker only sleeps while waiting for a session.
                if threading.current_thread().name.endswith("author"):
                    replacement_blocked.set()
                real_sleep(seconds)

            def original_factory(job_id):
                def continuation():
                    outcome["continuation_thread"] = threading.current_thread().name
                    store.update(job_id, stage="review_pending")

                def run():
                    original_started.set()
                    self.assertTrue(original_gate.wait(timeout=10))
                    handed = runner.handoff_to_lane(
                        job_id, "demo-meeting-a", "author", continuation)
                    outcome["handed_off"] = handed
                    if not handed:
                        continuation()
                return run

            def replacement_factory(job_id):
                def run():
                    store.update(job_id, stage="review_pending")
                    replacement_done.set()
                return run

            def other_factory(job_id):
                def run():
                    store.update(job_id, stage="review_pending")
                    other_done.set()
                return run

            try:
                with unittest.mock.patch.object(mmj.time, "sleep", watching_sleep):
                    original, _ = runner.submit("demo-meeting-a", "minutes", {}, original_factory)
                    self.assertTrue(original_started.wait(timeout=10))
                    # Cancelled jobs are not "active", so the same meeting can
                    # be submitted again while the original still owns it.
                    store.update(original["job_id"], stage="cancelled")
                    runner.submit("demo-meeting-a", "minutes",
                                  {"transcription_free": True}, replacement_factory)
                    self.assertTrue(replacement_blocked.wait(timeout=10))
                    runner.submit("demo-meeting-b", "minutes", {"kind": "revise"}, other_factory)
                    original_gate.set()
                    self.assertTrue(other_done.wait(timeout=10),
                                    "Another meeting's authoring is stranded behind the deadlock")
                    self.assertTrue(replacement_done.wait(timeout=10))
                self.assertFalse(outcome["handed_off"])
                self.assertEqual(outcome["continuation_thread"], "minutes-job-worker-transcribe")
                runner.close(timeout=5.0)
                self.assertNotIn("demo-meeting-a", runner._sessions_running)
            finally:
                original_gate.set()
                runner.close(timeout=5.0)
