const prefix = "realminute-offline-";
const signedOutCache = "realminute-signed-out";
const signOutPaths = ["/oauth2/sign_out", "/cdn-cgi/access/logout"];
const marker = new URL("/api/meetings/offline-shell", self.location.origin).href;

self.addEventListener("install", (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", (event) => event.waitUntil(
  removeAccountFromOldShells().then(() => self.clients.claim())));

let preparing = Promise.resolve();
self.addEventListener("message", (event) => {
  if (event.data?.type !== "prepare-recording") return;
  preparing = preparing.catch(() => {}).then(() => prepare(event.data));
  event.waitUntil(preparing);
});

async function removeAccountFromOldShells() {
  for (const name of (await caches.keys()).filter((key) => key.startsWith(prefix))) {
    const cache = await caches.open(name);
    const shell = await cache.match(marker);
    if (!shell) continue;
    const page = (await shell.text()).replace(/ data-user-id="[^"]*"/, "");
    await cache.put(marker, new Response(page, { headers: shell.headers }));
  }
}

async function preparedShell() {
  const prepared = (await caches.keys()).filter((key) => key.startsWith(prefix)).reverse();
  for (const cacheName of prepared) {
    const shell = await caches.match(marker, { cacheName });
    if (shell) return shell;
  }
}

async function prepare({ script, style, features }) {
  const listed = typeof features === "string" && /^[a-z0-9 -]*$/.test(features) ? ' data-features="' + features + '"' : "";
  const js = new URL(script, self.location.origin);
  const css = new URL(style, self.location.origin);
  if (js.origin !== self.location.origin || css.origin !== self.location.origin ||
      !js.pathname.endsWith("/meetings-app.js") || !css.pathname.endsWith("/meetings-app.css")) return;
  const name = prefix + crypto.randomUUID();
  const cache = await caches.open(name);
  try {
    const [bundle, stylesheet] = await Promise.all([js, css].map((url) =>
      fetch(url, { cache: "reload", redirect: "error" })));
    if (!bundle.ok || !bundle.headers.get("Content-Type")?.includes("javascript") ||
        !stylesheet.ok || !stylesheet.headers.get("Content-Type")?.includes("text/css")) {
      throw new Error("Offline assets unavailable");
    }
    const alias = (url) => url.pathname + "?rm-offline=" + name;
    await Promise.all([cache.put(alias(js), bundle), cache.put(alias(css), stylesheet)]);
    await cache.put(marker, new Response(
      '<!doctype html><html lang="ko"><head><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1.0, user-scalable=no"><title>RealMinute</title>' +
      '<link rel="stylesheet" href="' + alias(css) + '"></head>' +
      '<body><div id="app" data-device-offline="1" data-logout="none"' + listed +
      '></div><script type="module" src="' + alias(js) + '"></script></body></html>',
      { headers: { "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "Cache-Control": "no-store" } },
    ));
    const old = (await caches.keys()).filter((key) => key.startsWith(prefix) && key !== name);
    await Promise.all(old.slice(0, -1).map((key) => caches.delete(key)));
  } catch (error) {
    await caches.delete(name);
    throw error;
  }
}

let latestCheck = 0;
async function noteSignedOut() {
  const check = ++latestCheck;
  const reply = await fetch("/api/meetings/device-profile",
    { cache: "no-store", redirect: "manual", headers: { Accept: "application/json" } });
  if (check !== latestCheck || (reply.status !== 401 && reply.type !== "opaqueredirect")) return false;
  await caches.open(signedOutCache);
  return true;
}

async function waitForServerSignOut() {
  for (let tries = 0; tries < 20; tries++) {
    if (await noteSignedOut().catch(() => false)) return;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || req.method !== "GET") return;
  const version = url.searchParams.get("rm-offline");
  if (version?.startsWith(prefix) && /\/meetings-app\.(js|css)$/.test(url.pathname)) {
    event.respondWith(caches.match(req, { cacheName: version }).then((hit) => hit ?? fetch(req)));
    return;
  }
  const meetings = ["/", "/meetings", "/meetings/"].includes(url.pathname);
  if (req.mode !== "navigate") return;
  // Chromium webRequest reports a navigation answered by a worker as a subresource, and the desktop app clears its data on the main-frame one.
  if (signOutPaths.includes(url.pathname)) return event.waitUntil(waitForServerSignOut());
  if (!meetings && url.pathname !== "/login") return;
  const answered = fetch(req);
  event.waitUntil(answered.then(noteSignedOut).catch(() => {}));
  if (!meetings) {
    event.respondWith(answered);
  } else {
    event.respondWith(answered.then(
      async (reply) => (reply.status >= 500 && await preparedShell()) || reply,
      async () => (await preparedShell()) || Response.error(),
    ));
  }
});
