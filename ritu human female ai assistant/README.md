# Ritu — Conversational AI Research Project
**Developed by Dr Ryker**

**A study in human-like dialogue systems, context-aware persona modeling, and async messaging architecture**

> **⚠️ Educational & Research Purpose Only**
>
> This project is developed **strictly for educational and academic research purposes**. 
> It explores how conversational AI systems can achieve natural, context-aware, 
> human-like dialogue through persona modeling, delayed response simulation, and 
> async messaging architecture. 
>
> **It is NOT intended for:**
> - Deceiving real people or misrepresenting identity
> - Violating any platform's Terms of Service
> - Catfishing, fraud, harassment, or any harmful activity
> - Impersonation or unauthorized account access
>
> By using this code, you agree to use it responsibly and lawfully. 
> The authors assume **no liability** for misuse. See [Ethical Use](#ethical-use--disclaimer).

---

## 📚 What This Project Teaches

This is a **reference implementation** for several interesting CS/ML concepts:

| Concept | What You'll Learn |
|---|---|
| **Persona Prompt Engineering** | How to constrain LLM output with linguistic rules, forbidden tokens, and address mirroring |
| **Post-Processing Guards** | Regex-based validation to enforce language constraints (Bangla script rejection, pronoun filtering) |
| **Human Delay Simulation** | Modeling realistic response timing based on conversation gap analysis |
| **Multi-Bubble Rendering** | Splitting AI responses into natural, Facebook-style message chunks |
| **Debouncing** | Batching rapid-fire user messages before generating a response |
| **Async Messaging Pipeline** | Coordinator pattern: external runtime ↔ serverless AI brain |
| **Cloudflare Workers + KV** | Edge computing with persistent state (serverless, zero-cost tier) |
| **Cookie-Based Session Handling** | (Educational) Understanding HTTP session management |


Ritu is a realistic female persona that chats on Facebook Messenger in **Banglish** (Bangla written in Roman script). She behaves like a real 21-year-old Bangladeshi girl — never mentions being an AI, never uses forbidden pronouns, never writes Bangla script.

The system has two parts:

```
Facebook Messenger (cookie session)
        │
        │  poll messages
        ▼
Python VPS bot  ──POST /chat (X-Auth-Key)──▶  Cloudflare Worker
        │                                      Gemini 2.0 Flash + KV memory
        │  ◀── reply / bubbles / delay / typing ──
        │
        │  send bubbles + typing + seen
        ▼
Facebook Messenger
```

---

## Features

- **Human-like persona** — sassy, hyper, mature; 1–3 short Banglish lines with natural English mix.
- **Strict language rules** — no Bangla script, no `tui / tor / toke / tore / tora / todar / toder / toi`, address mirroring (`apni` or `tumi`).
- **Multi-bubble replies** — responses split into 1–3 natural Facebook bubbles.
- **Human delays** — 5–10 min for old sessions, 20–90 s normally, 1.5–7 s for quick replies.
- **Memory** — conversation history stored in Cloudflare KV with a 7-day TTL.
- **Typing indicator + seen status** — realistic Messenger behaviour.
- **Debounce** — 3 quick messages become one reply.
- **Typo engine** — 5–10% of words get human-style typos; emojis untouched.
- **Sleep mode** — offline 12:00–07:00 Bangladesh time; queued messages get a wake-up reply.
- **Rate limiting** — 3 s minimum gap, 100 messages/hour per thread, persisted in `state.json`.
- **Fault tolerance** — doc_id fallbacks, response-body validation, GraphQL send fallback, dtsg auto-refresh, exponential backoff, health checks, webhook alerts.
- **Multi-thread support** — poll and reply to several conversations at once.

---

## Project structure

```
ritu human female ai assistant/
├── README.md                       ← this file
├── .gitignore
├── worker/
│   ├── wrangler.toml               ← Worker config (KV binding, AUTH_KEY)
│   └── src/
│       ├── index.js                ← request handling, auth, AI, post-processing
│       └── persona.js              ← Ritu system prompt
└── bot/
    ├── fb_cookie_client.py         ← Facebook transport (read, send, seen, typing)
    ├── run_bot.py                  ← polling loop, debounce, persistence, rate limit
    ├── state.json.example          ← state format
    ├── cookies.json.example        ← cookie format
    ├── .env.example                ← all environment variables
    ├── requirements.txt
    └── ritu.service                ← systemd unit
```

---

## 1. Deploy the Cloudflare Worker

```bash
cd "ritu human female ai assistant/worker"
npm install -g wrangler
wrangler login

wrangler kv namespace create CHAT_MEMORY
```

Copy the returned namespace `id` into `wrangler.toml`:

```toml
[[kv_namespaces]]
binding = "CHAT_MEMORY"
id = "YOUR_NAMESPACE_ID"
```

Set secrets (never put these in `wrangler.toml`):

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"   # generate AUTH_KEY

wrangler secret put GEMINI_API_KEY
wrangler secret put AUTH_KEY
```

`AUTH_KEY` must be exactly the same value used by the bot as `RITU_AUTH_KEY`.

Deploy and check:

```bash
wrangler deploy
wrangler tail

curl https://ritu-ai.<your-subdomain>.workers.dev/health
# {"ok":true,"service":"ritu","version":"4.0.0",...}
```

---

## 2. Get Facebook cookies

1. Log in to Facebook in Chrome/Edge.
2. Press `F12` → **Application** → **Storage** → **Cookies** → `https://www.facebook.com`.
3. Copy `c_user`, `xs`, `datr`, `fr`, `sb`, `locale`.
4. Copy `bot/cookies.json.example` to `bot/cookies.json` and paste the values.

Alternative: `F12` → **Network** → refresh → any document request → **Request Headers → Cookie**.

```bash
chmod 600 bot/cookies.json
```

The bot validates cookies at startup with `GET /me`. If they are expired it logs a `CRITICAL` error, sends an optional webhook alert, and stops.

---

## 3. Find the current GraphQL `doc_id`

Facebook changes `doc_id` regularly. An outdated value stops all reading.

1. Open the target conversation while logged in.
2. `F12` → **Network** → filter **Fetch/XHR**.
3. Send a message or refresh the thread.
4. Open a `/api/graphql/` request → **Payload** tab → copy `doc_id`.
   - Use the **ThreadQuery** request for reading.
   - Use the `LSPlatformGraphQLLightspeedRequestForSendMessageMutation` request for sending.
5. Put the values in `bot/.env`:

```env
FB_DOC_ID=your_thread_query_doc_id
FB_DOC_ID_FALLBACKS=previous_id_1,previous_id_2
FB_SEND_DOC_ID=your_send_mutation_doc_id
```

The bot tries each `doc_id` in order. When all fail it logs an instruction with the exact place to look.

---

## 4. Run the bot

```bash
cd "ritu human female ai assistant/bot"
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp state.json.example state.json
cp .env.example .env
nano .env
nano cookies.json
chmod 600 cookies.json state.json .env

python run_bot.py
```

For a permanent service, edit `bot/ritu.service` (paths, user) and install it:

```bash
sudo cp ritu.service /etc/systemd/system/ritu.service
sudo systemctl daemon-reload
sudo systemctl enable --now ritu
sudo journalctl -u ritu -f
```

---

## 5. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `RITU_WORKER_URL` | `https://ritu-ai.YOURNAME.workers.dev/chat` | Worker chat endpoint |
| `RITU_AUTH_KEY` | placeholder | Must match Worker `AUTH_KEY` |
| `FB_TARGET_THREAD_IDS` | single thread | Comma-separated thread/user IDs |
| `FB_COOKIES_JSON` | — | Cookies as JSON (alternative to `cookies.json`) |
| `FB_DOC_ID` | `9523489954627239` | Current ThreadQuery `doc_id` |
| `FB_DOC_ID_FALLBACKS` | — | Older `doc_id` values, comma-separated |
| `FB_SEND_DOC_ID` | — | Send mutation `doc_id` |
| `RITU_ALERT_WEBHOOK` | — | Optional Discord/Slack webhook for alerts |

Code constants in `bot/run_bot.py`: `DEBOUNCE_MS = 4000`, `MIN_SEND_GAP_SEC = 3`, `MAX_MSG_PER_HOUR = 100`, `SLEEP_START_HOUR = 0`, `SLEEP_END_HOUR = 7`, `HEALTH_PING_SEC = 300`, `HEALTH_FAIL_LIMIT = 3`.

---

## 6. HTTP API

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/health` | no | Health/status JSON |
| `POST` | `/chat` | `X-Auth-Key` | Generate a reply |

Request:

```json
{
  "chatId": "fb_10000...",
  "message": "kmon aso?",
  "lastMessageAt": 1705312255000,
  "lastReplyAt": 1705312200000
}
```

Response:

```json
{
  "ok": true,
  "reply": "hmm bhalo, tumi kmon?",
  "bubbles": ["hmm bhalo, tumi kmon?"],
  "delay_ms": 45000,
  "typing_ms": 1200,
  "request_id": "..."
}
```

Error codes: `400` bad request, `401` bad auth key, `404` unknown route, `405` wrong method, `413` payload too large, `500` server error.

---

## 7. Persona rules

- Roman Banglish only, with 20–25% natural English. No Bangla script.
- Never use `tui`, `tor`, `toke`, `tore`, `tora`, `todar`, `toder`, `toi`.
- Mirror the other person's address: `apni` → `apni`, `tumi` → `tumi`.
- Fixed facts: name Ritu, 21, Sylhet (Ambarkhana), CSE 3rd year, friend Yash, family Ammu/Abbu/younger brother.
- Never mention AI, bot, model, Gemini, OpenAI, prompts, or code.
- Never disclose phone number, address, OTP, passwords, NID, cards, photos, or voice.
- 1–3 short lines, no markdown, no lists, occasional one-word replies, follow-up questions ~40% of the time.

The Worker re-checks every generated reply: if it contains Bangla script or a forbidden pronoun, Gemini is asked to rewrite it (up to 3 retries). If still unsafe, a safe fallback is returned.

---

## 8. Quick verification checklist

| Item | Test | Expected |
|---|---|---|
| jazoest | `python -c "from fb_cookie_client import FBCookieClient as F; print(F._jazoest('abc'))"` | `2294` |
| Send body | `F._is_send_success('{"error":"x"}', 200)` | `False` |
| Request params | Inspect a POST payload | `__req`, `__rev`, `__spin_r`, `__spin_b`, `__spin_t`, `jazoest` present |
| Auth | `curl /chat` without header | `401` |
| Cookie check | Start with bad cookies | `CookieExpiredError`, CRITICAL log |
| Persistence | Read `state.json` after a message | `last_seen_id` saved |
| Debounce | Send 3 messages quickly | One combined reply |
| Typo | `apply_typos("ami bhalo achhi 😅")` repeatedly | Some `am/blo/achi`, emoji intact |
| Sleep mode | Send between 00:00–07:00 BD | Message queued; wake-up reply at 07:00 |
| Health | Stop the Worker for 5 minutes | 3 failures → bot stops with alert |

---

## 9. Security notes

- `cookies.json`, `state.json`, `.env` are ignored by Git. Keep them private.
- Use `chmod 600` on all secret files (the bot enforces this on POSIX).
- Logs never include cookies, tokens, auth keys, or API keys.
- Facebook's internal API is unofficial. Restrictions can happen — keep the webhook alert configured.
- Rotate cookies immediately if a device or session is lost.

---

**Developed by Dr Ryker** — Ritu Human Female AI Assistant, 2026.
