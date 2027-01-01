// Test barrier for real fetches AND the consumer's response decoding. A received
// response is not yet a completed postJSON/saveInfo/saveMemoDirect continuation.
const turn = () => new Promise<void>((done) => setImmediate(done));
export interface NoteRequest {
  pending: Set<Promise<unknown>>;
  path: string;
  body: unknown;
  revision: string | null;
  status?: number;
  decoded?: unknown;
}

export function noteHttp(nativeFetch: typeof fetch, origin: string,
  beforeDelivery: (response: Response, path: string) => Promise<void> = async () => {},
) {
  const requests = new Set<NoteRequest>();
  function track<T>(request: NoteRequest, promise: Promise<T>): Promise<T> {
    request.pending.add(promise);
    void promise.then(() => request.pending.delete(promise), () => request.pending.delete(promise));
    return promise;
  }
  const wrapped = ((url: string | URL | Request, init?: RequestInit) => {
    const target = new URL(String(url), origin);
    const request: NoteRequest = { pending: new Set(), path: target.pathname, revision: new Headers(init?.headers).get("X-Meeting-Revision"),
      body: init?.body ? JSON.parse(String(init.body)) : undefined };
    requests.add(request);
    return track(request, nativeFetch(target, init).then(async (response) => {
      request.status = response.status;
      await response.clone().arrayBuffer();
      await beforeDelivery(response, target.pathname);
      const json = response.json.bind(response);
      response.json = () => track(request, json().then((data) => { request.decoded = data; return data; }));
      return response;
    }));
  }) as typeof fetch;
  async function settle(excluded = new Set<NoteRequest>()): Promise<void> {
    const pending = () => [...requests].filter((request) => !excluded.has(request)).flatMap((request) => [...request.pending]);
    do {
      await Promise.all(pending());
      // Decode completion queues the API and saver continuations as microtasks.
      // Drain that turn before checking for requests those consumers started.
      await turn();
    } while (pending().length);
  }
  process.on("uncaughtExceptionMonitor", () => {
    process.stderr.write(JSON.stringify([...requests].map(({ pending, decoded, ...request }) => {
      const data = decoded as Record<string, any> | undefined;
      const session = data?.session;
      return { ...request, pending: pending.size, decoded: session
        ? { title: session.title, agenda: session.agenda, purpose: session.meeting_purpose }
        : data?.memo_blocks ? { memo: data.memo_blocks[0]?.text, participants: data.participants_text }
          : { ok: data?.ok, block: data?.block } };
    })) + "\n");
  });
  return { fetch: wrapped, requests, settle };
}
