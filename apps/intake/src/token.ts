// 접수 열쇠(intake key): 호스트가 로그인한 사람에게 건네는 서명 문자열이다.
// 형식 `v1.<이메일 base64url>.<만료 epoch 초>.<HMAC-SHA256 base64url>`, 서명 대상은 `v1|<이메일>|<만료>`.
// 호스트(Python `realminute.intake.mint_intake_key`)와 이 Worker가 같은 비밀값을 나눠 가진다.
const enc = new TextEncoder();
const dec = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

export function b64url(bytes: Uint8Array): string {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function unb64url(text: string): Uint8Array | null {
  if (!/^[A-Za-z0-9_-]*$/.test(text)) return null;
  try {
    const s = atob(text.replaceAll("-", "+").replaceAll("_", "/") + "===".slice((text.length + 3) % 4));
    const bytes = Uint8Array.from(s, (c) => c.charCodeAt(0));
    return b64url(bytes) === text ? bytes : null;
  } catch {
    return null;
  }
}

function hmacKey(secret: string, usage: "sign" | "verify"): Promise<CryptoKey> {
  return crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [usage]);
}

export async function mintKey(secret: string, email: string, exp: number): Promise<string> {
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(secret, "sign"), enc.encode(`v1|${email}|${exp}`));
  return `v1.${b64url(enc.encode(email))}.${exp}.${b64url(new Uint8Array(sig))}`;
}

/** 열쇠가 맞고 만료 전이면 이메일, 아니면 null. */
export async function verifyKey(secret: string, token: string, nowSec = Date.now() / 1000): Promise<string | null> {
  const parts = token.split(".");
  if (!secret || parts.length !== 4 || parts[0] !== "v1" || !/^(?:0|[1-9]\d{0,11})$/.test(parts[2])) return null;
  const emailBytes = unb64url(parts[1]);
  const sig = unb64url(parts[3]);
  if (!emailBytes || !sig || Number(parts[2]) <= nowSec) return null;
  let email: string;
  try {
    email = dec.decode(emailBytes);
  } catch {
    return null;
  }
  const exp = Number(parts[2]);
  if (token !== `v1.${b64url(enc.encode(email))}.${exp}.${b64url(sig)}`) return null;
  const ok = await crypto.subtle.verify(
    "HMAC", await hmacKey(secret, "verify"), sig, enc.encode(`v1|${email}|${exp}`));
  return ok ? email : null;
}

export async function sameText(a: string, b: string): Promise<boolean> {
  const [x, y] = await Promise.all([a, b].map((s) => crypto.subtle.digest("SHA-256", enc.encode(s))));
  return crypto.subtle.timingSafeEqual(x, y);
}
