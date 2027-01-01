// api.ts retryable·errMsg 시험. node --test로 실행한다.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { ApiError, errMsg, retryable } from "./api.ts";

describe("retryable", () => {
  it("연결 끊김·시간 초과는 다시 보낸다", () => {
    assert.equal(retryable(new TypeError("Failed to fetch")), true);
    const aborted = new Error("aborted");
    aborted.name = "AbortError";
    assert.equal(retryable(aborted), true);
  });
  it("일시 상태(0·401·408·429·5xx)는 다시 보낸다", () => {
    for (const s of [0, 401, 408, 429, 500, 502, 530]) {
      assert.equal(retryable(new ApiError("x", s, {})), true, `status ${s}`);
    }
  });
  it("입력 거절(4xx)은 사유를 보인다", () => {
    for (const s of [400, 403, 404, 409, 413, 422]) {
      assert.equal(retryable(new ApiError("x", s, {})), false, `status ${s}`);
    }
  });
  it("일반 오류는 다시 보내지 않는다", () => {
    assert.equal(retryable(new Error("x")), false);
  });
});

describe("errMsg", () => {
  it("끊김(TypeError)·오프라인은 연결 문구로 바꾼다", () => {
    assert.equal(errMsg(new TypeError("Failed to fetch")), "인터넷 연결이 끊겼습니다. 연결을 확인한 뒤 다시 시도하세요.");
    const prev = Object.getOwnPropertyDescriptor(globalThis, "navigator");
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: false } });
    try {
      assert.equal(errMsg(new Error("boom")), "인터넷 연결이 끊겼습니다. 연결을 확인한 뒤 다시 시도하세요.");
    } finally {
      if (prev) Object.defineProperty(globalThis, "navigator", prev);
      else Reflect.deleteProperty(globalThis, "navigator");
    }
  });
  it("중단·시간 초과는 대기 문구로 바꾼다", () => {
    const aborted = new Error("aborted");
    aborted.name = "AbortError";
    assert.equal(errMsg(aborted), "응답이 너무 오래 걸려 멈췄습니다. 잠시 뒤 다시 시도하세요.");
    const timedOut = new Error("timed out");
    timedOut.name = "TimeoutError";
    assert.equal(errMsg(timedOut), "응답이 너무 오래 걸려 멈췄습니다. 잠시 뒤 다시 시도하세요.");
  });
  it("서버 오류(0·5xx, 서버 문구 없음)는 서버 문구로 바꾼다", () => {
    assert.equal(errMsg(new ApiError("요청 실패 (500)", 500, {})), "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.");
    assert.equal(errMsg(new ApiError("x", 0, {})), "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요.");
  });
  it("로그인 만료(401)는 다시 로그인 문구로 바꾼다", () => {
    assert.equal(errMsg(new ApiError("올리기 실패 (401)", 401, {})), "로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다.");
    assert.equal(errMsg(new ApiError("요청 실패 (401)", 401, {})), "로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다.");
  });
  it("그 밖의 오류는 알 수 없음 문구로 바꾼다", () => {
    assert.equal(errMsg(new Error("kaboom")), "알 수 없는 문제가 생겼습니다. 다시 시도하세요.");
  });
  it("서버가 준 문구는 그대로 둔다", () => {
    assert.equal(errMsg(new ApiError("서버가 준 사유", 500, { ok: false, error: "서버가 준 사유" })), "서버가 준 사유");
    assert.equal(errMsg(new ApiError("입력 거절 사유", 400, { ok: false, error: "입력 거절 사유" })), "입력 거절 사유");
  });
  it("원문 영어는 inline에 남지 않는다", () => {
    for (const err of [new TypeError("Failed to fetch"), new Error("kaboom"), new ApiError("요청 실패 (503)", 503, {})]) {
      assert.doesNotMatch(errMsg(err), /Failed to fetch|kaboom|요청 실패/);
    }
  });
});
