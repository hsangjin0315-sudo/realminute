from __future__ import annotations

from .contract import Choice, Engine, Place, Use

ENGINES = {e.id: e for e in (
    Engine("claude", "Claude Code", Place("claude", "Anthropic", (
           "이 PC에서 Claude Code에 로그인한 계정의 사용량과 요금을 씁니다. 한도를 넘으면 추가 요금이 나올 수 있으니 계정 설정을 확인하세요. "
           "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 Anthropic으로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. "
           "계정의 학습 사용 설정에 따라 내용이 학습에 쓰이고 오래 보관될 수 있습니다. 먼저 확인하세요. ")), "login", "claude"),
    Engine("codex", "Codex", Place("codex", "OpenAI", (
           "이 PC에서 Codex에 로그인한 ChatGPT 구독 계정의 사용량을 씁니다. 크레딧 설정에 따라 추가 요금이 나올 수 있으니 확인하세요. "
           "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 OpenAI로 전송됩니다. 휴대폰에서 올린 녹음의 글도 포함됩니다. "
           "ChatGPT 데이터 설정에 따라 내용이 학습에 쓰일 수 있습니다. 먼저 확인하세요. ")), "login", "codex"),
    Engine("opencode", "opencode", Place("opencode", "OpenCode", (
           "이 PC의 opencode에 로그인한 OpenCode Go 구독의 사용량을 씁니다. 잔액 사용을 켜 두었으면 한도를 넘을 때 요금이 더 나옵니다. "
           "회의 이름, 회의 날짜, 회의 시간, 회의 성격, 장소, 참석자, 안건, 녹취록, 메모, 첨부 파일에서 읽은 글, 조직 이름이 OpenCode(opencode.ai)를 거쳐 GLM-5.4 모델 운영 업체로 전송됩니다. "
           "휴대폰에서 올린 녹음의 글도 포함됩니다. 보관과 학습 사용 조건은 OpenCode Go 안내에서 먼저 확인하세요. ")), "login", "opencode"),
    Engine("gemini", "Gemini", Place("gemini", "Google", (
           "AI 작성 켜짐 · 회의 이름·날짜·시간·성격·장소·참석자·안건·녹취록·메모·첨부 파일에서 읽은 글·조직 이름이 Google로 전송됩니다"),
           frozenset({"generativelanguage.googleapis.com"})), "key", "gemini"),
    Engine("local", "로컬(보안)", None, "address", "local-llm"),
)}
PROVIDERS = {e.provider: e for e in ENGINES.values()}

CHOICES = {c.id: c for c in (
    Choice("spark", "Spark", company_tools=True),
    Choice("opus", "Claude Opus", engine="claude", review="opus", company_tools=True),
    Choice("gemini", "Gemini", engine="gemini", excerpts=False, default_on=False),
    Choice("local", ENGINES["local"].name, engine="local", excerpts=False, default_on=False),
    Choice("none", "이번엔 AI 없이"),
)}
DEFAULT_ID = "spark"
TEAM_DEFAULT_IDS = ("spark", "opus")


def uses(choice_id: str) -> tuple[Use, ...]:
    """Who writes (first) and who reviews (last) for a team choice."""
    from .. import job

    if choice_id == "spark":
        writer = (Use("claude", job.CLAUDE_OPUS_MODEL) if str(job.MINUTES_RUNNER).lower() == "claude"
                  else Use("opencode", job.OPENCODE_MODEL))
        review = {"codex": Use("codex", job.CODEX_REVIEW_MODEL), "opus": Use("claude", job.CLAUDE_OPUS_MODEL)}
        return writer, review.get(str(job.MINUTES_REVIEW_RUNNER).lower(),
                                  Use("opencode", job.OPENCODE_REVIEW_MODEL))
    choice = CHOICES.get(choice_id)
    if choice is None or not choice.engine:
        return ()
    use = Use(choice.engine, job.CLAUDE_OPUS_MODEL if choice.engine == "claude" else "")
    return use, use


def places(used: tuple[Use, ...]) -> set[str]:
    return {ENGINES[use.engine].place.id for use in used if ENGINES[use.engine].place}
