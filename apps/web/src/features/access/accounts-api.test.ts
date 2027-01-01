import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  absoluteAuthLink,
  isThisPcOnlyLink,
  activeAdminCount,
  inviteState,
  isLastActiveAdmin,
  type AccountInvite,
  type AccountUser,
} from "./accounts-api.ts";

const makeUser = (overrides: Partial<AccountUser>): AccountUser => ({
  id: "local:u1",
  name: "김민수",
  email: "minsu@example.com",
  groups: ["user"],
  status: "active",
  session_version: 1,
  created_at: "2026-12-23T00:00:00Z",
  updated_at: "2026-12-23T00:00:00Z",
  ...overrides,
});

const makeInvite = (overrides: Partial<AccountInvite>): AccountInvite => ({
  id: "inv1",
  kind: "invite",
  target_user_id: null,
  email_hint: "",
  name_hint: "",
  groups: ["user"],
  created_by: "local:admin",
  created_at: "2026-12-23T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  used_at: null,
  revoked_at: null,
  ...overrides,
});

describe("accounts-api helpers", () => {
  it("protects the last active admin only", () => {
    const admin1 = makeUser({ id: "local:a1", groups: ["admin"] });
    const admin2 = makeUser({ id: "local:a2", groups: ["admin"] });
    const suspendedAdmin = makeUser({ id: "local:a3", groups: ["admin"], status: "suspended" });
    const member = makeUser({ id: "local:m1", groups: ["user"] });

    assert.equal(activeAdminCount([admin1, suspendedAdmin, member]), 1);
    assert.equal(isLastActiveAdmin([admin1, suspendedAdmin, member], admin1), true);
    assert.equal(isLastActiveAdmin([admin1, suspendedAdmin, member], member), false);
    assert.equal(isLastActiveAdmin([admin1, admin2], admin1), false);
  });

  it("classifies invite states accurately", () => {
    const now = Date.parse("2026-12-23T12:00:00Z");
    assert.equal(inviteState(makeInvite({ expires_at: "2026-12-24T00:00:00Z" }), now), "pending");
    assert.equal(inviteState(makeInvite({ expires_at: "2026-12-22T00:00:00Z" }), now), "expired");
    assert.equal(inviteState(makeInvite({ used_at: "2026-12-23T01:00:00Z" }), now), "used");
    assert.equal(inviteState(makeInvite({ revoked_at: "2026-12-23T01:00:00Z" }), now), "revoked");
  });

  it("keeps absolute URLs unchanged", () => {
    assert.equal(absoluteAuthLink("https://minutes.example/signup#token=abc"), "https://minutes.example/signup#token=abc");
    assert.equal(absoluteAuthLink("/signup#token=abc"), "/signup#token=abc");
  });
});

describe("isThisPcOnlyLink", () => {
  it("is true only for a link that opens on this PC alone", () => {
    for (const url of ["http://127.0.0.1:18877/signup#token=t", "http://localhost:5173/signup#token=t", "http://[::1]/signup#token=t"]) {
      assert.equal(isThisPcOnlyLink(url), true, url);
    }
    assert.equal(isThisPcOnlyLink("https://pc.tailnet.example/signup#token=t"), false);
  });
});
