const SOURCES = new Set(["mes_pre_notas", "relatorio_geral", "pmp"]);
const RESULTS = new Set(["queued", "already_active", "cooldown", "limit", "busy", "unsupported"]);
const send = (result: string, status = 200) => Response.json({ result }, {
  status, headers: { "Cache-Control": "no-store" },
});

export async function handleRequest(req: Request, enqueue: (source: string) => Promise<unknown>): Promise<Response> {
  if (req.method !== "POST") return send("method_not_allowed", 405);
  if (req.headers.get("content-type")?.split(";")[0].trim() !== "application/json") {
    return send("unsupported", 415);
  }
  let body: unknown;
  try {
    const reader = req.body?.getReader();
    if (!reader) return send("unsupported", 400);
    const decoder = new TextDecoder("utf-8", { fatal: true });
    let raw = "";
    let bytes = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > 200) {
        void reader.cancel().catch(() => {});
        return send("unsupported", 413);
      }
      raw += decoder.decode(value, { stream: true });
    }
    body = JSON.parse(raw + decoder.decode());
  } catch {
    return send("unsupported", 400);
  }
  if (!body || typeof body !== "object" || Array.isArray(body) ||
      Object.keys(body).length !== 1 || !Object.hasOwn(body, "source")) {
    return send("unsupported", 400);
  }
  const source = (body as { source: unknown }).source;
  if (typeof source !== "string" || !SOURCES.has(source)) return send("unsupported", 400);
  try {
    const result = await enqueue(source);
    return typeof result === "string" && RESULTS.has(result)
      ? send(result)
      : send("unavailable", 503);
  } catch {
    return send("unavailable", 503);
  }
}

if (import.meta.main) {
  Deno.serve((req) => handleRequest(req, async (source) => {
    const url = Deno.env.get("SUPABASE_URL");
    const key = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
    if (!url || !key) throw new Error("missing backend configuration");
    const response = await fetch(new URL("/rest/v1/rpc/setta_sparks_enqueue_public_refresh", url), {
      method: "POST",
      headers: { apikey: key, Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
      body: JSON.stringify({ p_source: source }),
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error("queue RPC unavailable");
    return await response.json();
  }));
}
