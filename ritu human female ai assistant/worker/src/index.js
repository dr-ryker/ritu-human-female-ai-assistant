import { SYSTEM_PROMPT } from "./persona.js";

const SESSION_GAP_MS = 60 * 60 * 1000;
const MAX_MESSAGE_CHARS = 4000;
const GEMINI_TIMEOUT_MS = 20000;
const RETRY_LIMIT = 3;
const HISTORY_LIMIT = 60;
const HISTORY_TTL_SEC = 7 * 24 * 60 * 60;

const TUI_FAMILY_RE = /\b(tui|tor|toke|tore|tora|torar|toray|toder|toi)\b/i;

const SAFE_REPLY = "hmm, ekto bhule gelam. abar bolo na 😅";

function reqId() {
  try {
    return typeof crypto !== "undefined" && crypto.randomUUID
      ? crypto.randomUUID()
      : `req-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  } catch {
    return `req-${Date.now()}`;
  }
}

function log(level, id, msg, extra = {}) {
  const line = {
    ts: new Date().toISOString(),
    level,
    request_id: id,
    msg,
    ...extra,
  };
  const out = JSON.stringify(line);
  if (level === "ERROR" || level === "CRITICAL") console.error(out);
  else console.log(out);
}

function jsonResponse(body, status = 200, id = null) {
  return new Response(JSON.stringify({ ...body, ...(id ? { request_id: id } : {}) }), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

function timeOfDayContext() {
  const bd = new Date(Date.now() + 6 * 60 * 60 * 1000);
  const h = bd.getUTCHours();
  const d = bd.getUTCDay();

  let tod = "";
  if (h < 6) tod = "gobhir raat";
  else if (h < 9) tod = "shokal";
  else if (h < 12) tod = "shokal-dupur";
  else if (h < 15) tod = "dupur";
  else if (h < 18) tod = "bikal";
  else if (h < 21) tod = "shondha";
  else tod = "raat";

  const weekend = d === 5 || d === 6 ? " (shukra/shonibar)" : "";
  return `Ekhon Bangladesh time ${h} ta, ${tod}${weekend}।`;
}

function banglaScriptCount(text) {
  return (text.match(/[\u0980-\u09FF]/g) || []).length;
}

function postProcess(text) {
  return String(text || "")
    .replace(/^(Ritu|রিতু)\s*[:：]\s*/i, "")
    .replace(/^["'“”‘’](.*)["'“”‘’]$/s, "$1")
    .replace(/\*\*/g, "")
    .replace(/`/g, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function extractText(data) {
  const candidate = data?.candidates?.[0];
  if (candidate?.finishReason === "SAFETY") {
    throw new Error("Gemini blocked the reply by safety settings");
  }
  return candidate?.content?.parts?.map((p) => p.text || "").join("")?.trim() || null;
}

function splitIntoBubbles(text) {
  if (text.length < 40) return [text];
  const parts = text.split(/(?<=[.!?…])\s+/).filter(Boolean);
  if (parts.length <= 1) return [text];
  if (parts.length <= 2) return parts;

  const out = [];
  const per = Math.ceil(parts.length / 3);
  for (let i = 0; i < parts.length; i += per) {
    out.push(parts.slice(i, i + per).join(" ").trim());
  }
  return out.filter(Boolean).slice(0, 3);
}

function computeDelay(now, lastMessageAt, lastReplyAt) {
  const gapSinceLast = lastMessageAt ? now - lastMessageAt : Infinity;
  const gapSinceReply = lastReplyAt ? now - lastReplyAt : Infinity;

  if (gapSinceLast > SESSION_GAP_MS && gapSinceReply > SESSION_GAP_MS) {
    return 5 * 60 * 1000 + Math.random() * 5 * 60 * 1000;
  }
  if (gapSinceLast < 30 * 1000) {
    return 1500 + Math.random() * 6000;
  }
  return 20 * 1000 + Math.random() * 70 * 1000;
}

function makeGeminiCaller(url, id) {
  return async (contents, temperature = 1.05) => {
    let response;
    try {
      response = await fetch(url, {
        method: "POST",
        headers: { "content-type": "application/json" },
        signal: AbortSignal.timeout(GEMINI_TIMEOUT_MS),
        body: JSON.stringify({
          contents,
          generationConfig: {
            temperature,
            topP: 0.97,
            topK: 50,
            maxOutputTokens: 220,
          },
          safetySettings: [
            { category: "HARM_CATEGORY_HARASSMENT", threshold: "BLOCK_ONLY_HIGH" },
            { category: "HARM_CATEGORY_HATE_SPEECH", threshold: "BLOCK_ONLY_HIGH" },
            { category: "HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold: "BLOCK_ONLY_HIGH" },
            { category: "HARM_CATEGORY_DANGEROUS_CONTENT", threshold: "BLOCK_ONLY_HIGH" },
          ],
        }),
      });
    } catch (e) {
      log("ERROR", id, "gemini network error", { detail: e.message });
      throw new Error("AI request failed (network/timeout)");
    }

    if (!response.ok) {
      const detail = (await response.text()).slice(0, 300);
      log("ERROR", id, "gemini http error", { status: response.status, detail });
      throw new Error(`AI request failed with HTTP ${response.status}`);
    }
    return response.json();
  };
}

async function generateCleanReply(callGemini, contents, id) {
  let reply = extractText(await callGemini(contents, 1.05)) || SAFE_REPLY;

  for (let attempt = 1; attempt <= RETRY_LIMIT; attempt++) {
    reply = postProcess(reply);
    const scriptChars = banglaScriptCount(reply);
    const hasTui = TUI_FAMILY_RE.test(reply);
    if (scriptChars === 0 && !hasTui) return reply;

    const complaints = [];
    if (scriptChars > 0) {
      complaints.push("Bangla script (বাংলা অক্ষর) likhba na — shudhu roman Banglish e likho. 20-25% English mix koro.");
    }
    if (hasTui) {
      complaints.push("tui/tor/toke/tore/tora/toder/toi KOKHONO na — samner manusher address mirror kore 'tumi/tomar/tomake' ba 'apni/apnar/apnake' use koro.");
    }
    complaints.push("Shudhu 1-3 line, kono prefix/quote/markdown chara, abar lekho.");

    log("WARNING", id, "reply rejected by post-check", {
      attempt,
      bangla_chars: scriptChars,
      tui_family: hasTui,
    });

    const retryContents = contents.concat([
      { role: "model", parts: [{ text: reply }] },
      { role: "user", parts: [{ text: complaints.join(" ") }] },
    ]);

    try {
      const next = extractText(await callGemini(retryContents, 1.0));
      if (!next) break;
      reply = next;
    } catch (e) {
      log("WARNING", id, "retry failed, keeping last reply", { detail: e.message });
      break;
    }
  }

  reply = postProcess(reply);
  if (banglaScriptCount(reply) > 0 || TUI_FAMILY_RE.test(reply)) {
    log("ERROR", id, "reply still unsafe after retries — using safe fallback");
    return SAFE_REPLY;
  }
  return reply;
}

async function handleChat(payload, env, id) {
  const { chatId, message, lastMessageAt, lastReplyAt } = payload;

  const key = `hist:${chatId}`;
  let history = [];
  try {
    const raw = await env.CHAT_MEMORY.get(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) history = parsed.slice(-HISTORY_LIMIT);
    }
  } catch (e) {
    log("WARNING", id, "history read failed", { detail: e.message });
  }

  const now = Date.now();
  const delayMs = computeDelay(now, lastMessageAt, lastReplyAt);

  history.push({ role: "user", content: message });
  if (history.length > HISTORY_LIMIT) history = history.slice(-HISTORY_LIMIT);

  const contents = [
    { role: "user", parts: [{ text: SYSTEM_PROMPT }] },
    { role: "model", parts: [{ text: "Bujhlam." }] },
    { role: "user", parts: [{ text: `[context: ${timeOfDayContext()}]` }] },
    { role: "model", parts: [{ text: "Hmm." }] },
    ...history.map((m) => ({
      role: m.role === "user" ? "user" : "model",
      parts: [{ text: String(m.content || "") }],
    })),
  ];

  if (!env.GEMINI_API_KEY) {
    log("ERROR", id, "GEMINI_API_KEY secret is not configured");
    throw new Error("AI is not configured on the server");
  }
  const model = env.GEMINI_MODEL || "gemini-2.0-flash";
  const url =
    `https://generativelanguage.googleapis.com/v1beta/models/${model}` +
    `:generateContent?key=${encodeURIComponent(env.GEMINI_API_KEY)}`;

  const reply = await generateCleanReply(makeGeminiCaller(url, id), contents, id);

  history.push({ role: "assistant", content: reply });
  try {
    await env.CHAT_MEMORY.put(key, JSON.stringify(history), {
      expirationTtl: HISTORY_TTL_SEC,
    });
  } catch (e) {
    log("WARNING", id, "history write failed", { detail: e.message });
  }

  const bubbles = splitIntoBubbles(reply);
  const totalChars = bubbles.reduce((s, b) => s + b.length, 0);
  const typingMs = Math.min(9000, Math.max(1200, totalChars * 50));

  log("INFO", id, "reply ready", {
    chat_id: chatId,
    bubbles: bubbles.length,
    delay_ms: Math.round(delayMs),
    typing_ms: typingMs,
  });

  return jsonResponse(
    { ok: true, reply, bubbles, delay_ms: Math.round(delayMs), typing_ms: typingMs },
    200,
    id
  );
}

export default {
  async fetch(request, env) {
    const id = reqId();
    const url = new URL(request.url);

    try {
      if (url.pathname === "/health") {
        return jsonResponse(
          { ok: true, service: "ritu", version: "4.0.0", bd_time: new Date(Date.now() + 21600000).toISOString() },
          200,
          id
        );
      }

      if (url.pathname === "/chat") {
        if (request.method !== "POST") {
          return jsonResponse({ ok: false, error: "method_not_allowed" }, 405, id);
        }

        if (env.AUTH_KEY) {
          const supplied = request.headers.get("X-Auth-Key");
          if (!supplied || supplied !== env.AUTH_KEY) {
            log("WARNING", id, "unauthorized request", { path: url.pathname });
            return jsonResponse({ ok: false, error: "unauthorized" }, 401, id);
          }
        } else {
          log("WARNING", id, "AUTH_KEY not set — auth disabled (dev mode only)");
        }

        let text;
        try {
          text = await request.text();
        } catch (e) {
          return jsonResponse({ ok: false, error: "cannot_read_body" }, 400, id);
        }
        if (text.length > MAX_MESSAGE_CHARS * 4) {
          return jsonResponse({ ok: false, error: "payload_too_large" }, 413, id);
        }

        let payload;
        try {
          payload = JSON.parse(text);
        } catch {
          return jsonResponse({ ok: false, error: "invalid_json" }, 400, id);
        }

        if (!payload || typeof payload !== "object") {
          return jsonResponse({ ok: false, error: "invalid_payload" }, 400, id);
        }
        if (typeof payload.chatId !== "string" || !payload.chatId.trim()) {
          return jsonResponse({ ok: false, error: "chatId_required" }, 400, id);
        }
        if (typeof payload.message !== "string" || !payload.message.trim()) {
          return jsonResponse({ ok: false, error: "message_required" }, 400, id);
        }
        if (payload.message.length > MAX_MESSAGE_CHARS) {
          return jsonResponse({ ok: false, error: "message_too_long" }, 400, id);
        }

        const safeChatId = payload.chatId.trim().slice(0, 128).replace(/[^a-zA-Z0-9_\-:]/g, "_");
        const numOrZero = (v) => (Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : 0);

        log("INFO", id, "chat request accepted", { chat_id: safeChatId });

        return await handleChat(
          {
            chatId: safeChatId,
            message: payload.message.trim(),
            lastMessageAt: numOrZero(payload.lastMessageAt),
            lastReplyAt: numOrZero(payload.lastReplyAt),
          },
          env,
          id
        );
      }

      return jsonResponse({ ok: false, error: "not_found" }, 404, id);
    } catch (e) {
      log("ERROR", id, "unhandled error", { detail: String(e && e.message ? e.message : e) });
      return jsonResponse({ ok: false, error: "internal_error" }, 500, id);
    }
  },
};
