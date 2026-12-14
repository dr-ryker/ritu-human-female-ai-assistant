from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

import aiohttp
import requests

from fb_cookie_client import (
    AccountBlockedError,
    CookieExpiredError,
    FBCookieClient,
)

BASE_DIR = Path(__file__).resolve().parent

COOKIES_FILE = os.getenv("FB_COOKIES_FILE", str(BASE_DIR / "cookies.json"))

INLINE_COOKIES: dict[str, str] = {
    "c_user": "10000xxxxxxxxxx",
    "xs": "12%3Axxxxxxxxxxxxxxxx",
    "datr": "xxxxxxxxxxxxxxxxxxxx",
    "fr": "1.xxxxxxxxxxxxxxxx",
    "sb": "xxxxxxxxxxxxxxxxxxxx",
    "locale": "en_US",
}

TARGET_THREAD_IDS: list[str] = [
    t.strip()
    for t in os.getenv("FB_TARGET_THREAD_IDS", "").split(",")
    if t.strip()
]
if not TARGET_THREAD_IDS:
    TARGET_THREAD_IDS = [
        os.getenv("FB_TARGET_THREAD_ID", "10000yyyyyyyyyy").strip()
    ]

WORKER_URL = os.getenv(
    "RITU_WORKER_URL", "https://ritu-ai.YOURNAME.workers.dev/chat"
).strip()
WORKER_HEALTH_URL = os.getenv(
    "RITU_WORKER_HEALTH_URL",
    WORKER_URL.rstrip("/").removesuffix("/chat") + "/health",
).strip()
AUTH_KEY = os.getenv("RITU_AUTH_KEY", "PUT_A_LONG_RANDOM_AUTH_KEY_HERE").strip()
STATE_FILE = os.getenv("RITU_STATE_FILE", str(BASE_DIR / "state.json"))

POLL_INTERVAL_SEC = 5
DEBOUNCE_MS = 4000
MIN_SEND_GAP_SEC = 3
MAX_MSG_PER_HOUR = 100
MAX_REPLY_WAIT_SEC = 120
TYPING_MS_CAP = 9000

SLEEP_START_HOUR = 0
SLEEP_END_HOUR = 7
BD_TZ = timezone(timedelta(hours=6))
WAKEUP_FIRST_REPLY = "sorry ghum chilam, ekhon uthechi"

HEALTH_PING_SEC = 300
HEALTH_FAIL_LIMIT = 3
WEBHOOK_URL = os.getenv("RITU_ALERT_WEBHOOK", "").strip()

CALL_EXCUSES: list[str] = [
    "are, ekhon call e jawa jabe na. ammu kachei ase 😅",
    "ei somoy ta call dewa mushkil. pore kotha hobe.",
    "hmm na, voice call e ami ekto comfortable na. text e kotha boli better.",
    "ammu dakhtese, ekto pore ashi",
    "ajke possible na, basay sobai ase. onno kono din bolo.",
    "uff, call e ami ekdom i baje shonai 😅 text e thaki.",
]
CALL_REQUEST_RE = re.compile(
    r"\b(call|voice|vdo|video|audio|call kor|call de|call di)\b", re.IGNORECASE
)

TYPOS: dict[str, str] = {
    "ami": "am",
    "tumi": "tmi",
    "tomar": "tmr",
    "kemon": "kmn",
    "achhi": "achi",
    "bhalo": "blo",
    "khub": "kb",
    "hobe": "hbe",
    "korchi": "krci",
    "bujhte": "bjte",
    "bolte": "blte",
    "kotha": "kta",
}
TYPO_CHANCE_MIN = 0.05
TYPO_CHANCE_MAX = 0.10

LOG = logging.getLogger("bot")

def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for h in list(root.handlers):
        root.removeHandler(h)

    stream = logging.StreamHandler(sys.stdout)
    stream.setLevel(logging.INFO)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    try:
        rotating = RotatingFileHandler(
            BASE_DIR / "bot.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        rotating.setLevel(logging.DEBUG)
        rotating.setFormatter(fmt)
        root.addHandler(rotating)
    except Exception as e:
        LOG.warning("file logging unavailable: %s", e)

def load_cookies() -> dict[str, str]:
    env_json = os.getenv("FB_COOKIES_JSON", "").strip()
    if env_json:
        try:
            data = json.loads(env_json)
            if isinstance(data, dict) and data.get("c_user"):
                LOG.info("cookies loaded from FB_COOKIES_JSON")
                return {str(k): str(v) for k, v in data.items()}
            LOG.warning("FB_COOKIES_JSON missing c_user — ignoring")
        except Exception as e:
            LOG.warning("FB_COOKIES_JSON parse failed: %s", e)

    path = Path(COOKIES_FILE)
    if path.exists():
        if os.name != "nt":
            try:
                mode = path.stat().st_mode & 0o777
                if mode & 0o077:
                    os.chmod(path, 0o600)
                    LOG.warning("cookie file was world-readable — chmod 600 applied")
            except Exception as e:
                LOG.warning("could not chmod cookie file: %s", e)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cookies = data.get("cookies", data)
                if isinstance(cookies, dict) and cookies.get("c_user"):
                    LOG.info("cookies loaded from cookies.json")
                    return {str(k): str(v) for k, v in cookies.items()}
            LOG.warning("cookies.json format invalid — falling back")
        except Exception as e:
            LOG.warning("cookies.json read failed: %s", e)

    LOG.warning("using INLINE placeholder cookies — set cookies.json or FB_COOKIES_JSON")
    return dict(INLINE_COOKIES)

class StateStore:
    DEFAULT: dict[str, Any] = {
        "last_seen_id": None,
        "last_reply_at": 0,
        "used_excuses": [],
        "threads": {},
    }
    THREAD_DEFAULT: dict[str, Any] = {
        "last_seen_id": None,
        "last_reply_at": 0,
        "send_times": [],
        "used_excuses": {},
        "queue": [],
    }

    def __init__(self, path: str):
        self.path = Path(path)
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return deepcopy(self.DEFAULT)
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("state root is not an object")
            data = deepcopy(self.DEFAULT)
            data.update(loaded)
            if not isinstance(data.get("threads"), dict):
                data["threads"] = {}
            for tid, tstate in list(data["threads"].items()):
                merged = deepcopy(self.THREAD_DEFAULT)
                if isinstance(tstate, dict):
                    merged.update(tstate)
                data["threads"][tid] = merged
            return data
        except Exception as e:
            LOG.error("state.json corrupt (%s) — starting fresh", e)
            try:
                self.path.replace(str(self.path) + ".corrupt")
            except Exception:
                pass
            return deepcopy(self.DEFAULT)

    def save(self) -> None:
        tmp = str(self.path) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if os.name != "nt":
                try:
                    os.chmod(self.path, 0o600)
                except Exception:
                    pass
        except Exception as e:
            LOG.error("state save failed: %s", e)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def thread(self, thread_id: str) -> dict[str, Any]:
        return self.data["threads"].setdefault(
            str(thread_id), deepcopy(self.THREAD_DEFAULT)
        )

    def _prune(self, tstate: dict[str, Any], now: float) -> None:
        times = tstate.setdefault("send_times", [])
        tstate["send_times"] = [t for t in times if now - t < 3600]

    def wait_for_slot(self, tstate: dict[str, Any], now: float) -> bool:
        while True:
            self._prune(tstate, time.time())
            times = tstate["send_times"]
            if len(times) >= MAX_MSG_PER_HOUR:
                LOG.warning(
                    "hourly message limit (%d) reached — skipping send", MAX_MSG_PER_HOUR
                )
                return False
            if not times:
                return True
            remaining = MIN_SEND_GAP_SEC - (time.time() - times[-1])
            if remaining <= 0:
                return True
            time.sleep(min(remaining, MIN_SEND_GAP_SEC) + 0.05)

    def record_send(self, tstate: dict[str, Any]) -> None:
        tstate.setdefault("send_times", []).append(time.time())
        self._prune(tstate, time.time())

    def pick_excuse(self, tstate: dict[str, Any]) -> str:
        now = time.time()
        used = tstate.setdefault("used_excuses", {})
        fresh = [e for e in CALL_EXCUSES if now - float(used.get(e, 0)) >= 24 * 3600]
        if fresh:
            excuse = random.choice(fresh)
        else:
            LOG.info("all call excuses used within 24h — choosing the oldest one")
            excuse = min(CALL_EXCUSES, key=lambda e: float(used.get(e, 0)))
        used[excuse] = now
        self.data["used_excuses"] = list(used.keys())
        self.save()
        return excuse

    def queue_message(self, tstate: dict[str, Any], msg: dict[str, Any]) -> None:
        q = tstate.setdefault("queue", [])
        if len(q) >= 100:
            q.pop(0)
        q.append(msg)
        self.save()

    def drain_queue(self, tstate: dict[str, Any]) -> list[dict[str, Any]]:
        queued = tstate.pop("queue", []) or []
        self.save()
        return queued

def apply_typos(text: str) -> str:
    if not text:
        return text
    chance = random.uniform(TYPO_CHANCE_MIN, TYPO_CHANCE_MAX)
    chunks = re.split(r"(\s+)", text)
    out: list[str] = []

    for chunk in chunks:
        if not chunk or chunk.isspace():
            out.append(chunk)
            continue
        lead_match = re.match(r"^\W*", chunk)
        trail_match = re.search(r"\W*$", chunk)
        lead = lead_match.group(0) if lead_match else ""
        trail = trail_match.group(0) if trail_match else ""
        end = len(chunk) - len(trail) if trail else len(chunk)
        core = chunk[len(lead):end]
        if not core or random.random() > chance:
            out.append(chunk)
            continue
        replacement = TYPOS.get(core.lower())
        if not replacement:
            out.append(chunk)
            continue
        if core[:1].isupper():
            replacement = replacement[:1].upper() + replacement[1:]
        out.append(lead + replacement + trail)

    return "".join(out)

def is_offline(now: datetime) -> bool:
    h = now.astimezone(BD_TZ).hour
    if SLEEP_START_HOUR <= SLEEP_END_HOUR:
        return SLEEP_START_HOUR <= h < SLEEP_END_HOUR
    return h >= SLEEP_START_HOUR or h < SLEEP_END_HOUR

def send_alert(message: str) -> None:
    LOG.critical("ALERT: %s", message)
    if not WEBHOOK_URL:
        return
    try:
        requests.post(
            WEBHOOK_URL,
            json={"text": "[Ritu AI] " + message},
            timeout=10,
        )
    except Exception as e:
        LOG.warning("alert webhook failed: %s", e)

async def _call_worker_async(
    message: str, last_msg_at: float, last_reply_at: float, chat_id: str
) -> Optional[dict[str, Any]]:
    payload = {
        "chatId": chat_id,
        "message": message,
        "lastMessageAt": int(last_msg_at * 1000),
        "lastReplyAt": int(last_reply_at * 1000),
    }
    headers = {"Content-Type": "application/json", "X-Auth-Key": AUTH_KEY}
    timeout = aiohttp.ClientTimeout(total=60)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(WORKER_URL, json=payload, headers=headers) as r:
                if r.status != 200:
                    text = await r.text()
                    LOG.error("worker HTTP %d: %s", r.status, text[:200])
                    return None
                return await r.json()
    except asyncio.TimeoutError:
        LOG.error("worker call timed out")
    except Exception as e:
        LOG.error("worker call exception: %s", e)
    return None

def call_worker(
    message: str, last_msg_at: float, last_reply_at: float, chat_id: str
) -> Optional[dict[str, Any]]:
    try:
        return asyncio.run(_call_worker_async(message, last_msg_at, last_reply_at, chat_id))
    except Exception as e:
        LOG.error("worker wrapper exception: %s", e)
        return None

async def _health_async() -> bool:
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                WORKER_HEALTH_URL, headers={"X-Auth-Key": AUTH_KEY}
            ) as r:
                return r.status == 200
    except Exception as e:
        LOG.warning("health check exception: %s", e)
        return False

def check_health() -> bool:
    try:
        return asyncio.run(_health_async())
    except Exception as e:
        LOG.warning("health wrapper exception: %s", e)
        return False

def process_batch(
    fb: FBCookieClient,
    state: StateStore,
    thread_id: str,
    batch: str,
    wakeup: bool,
    last_msg_at: float,
) -> None:
    tstate = state.thread(thread_id)
    chat_id = f"fb_{thread_id}"

    forced_excuse: Optional[str] = None
    if CALL_REQUEST_RE.search(batch):
        forced_excuse = state.pick_excuse(tstate)

    resp: Optional[dict[str, Any]] = None
    if forced_excuse:
        bubbles: list[str] = [str(forced_excuse)]
        delay_s = 2.0
        typing_ms = 1600
    else:
        resp = call_worker(batch, last_msg_at, float(tstate.get("last_reply_at") or 0), chat_id)
        if not resp:
            LOG.warning("no worker response (thread=%s) — skipping", thread_id)
            return
        raw_bubbles = resp.get("bubbles") or [resp.get("reply", "")]
        bubbles = [str(b) for b in raw_bubbles if b and str(b).strip()]
        delay_s = float(resp.get("delay_ms", 2000) or 2000) / 1000.0
        typing_ms = int(resp.get("typing_ms", 1600) or 1600)

    bubbles = [apply_typos(b) for b in bubbles if b.strip()]
    if not bubbles:
        return
    if wakeup:
        bubbles = [WAKEUP_FIRST_REPLY] + bubbles

    delay_s = max(0.0, min(delay_s, MAX_REPLY_WAIT_SEC))
    LOG.info("waiting %.1fs before replying (thread=%s)", delay_s, thread_id)
    time.sleep(delay_s)

    last_seen = tstate.get("last_seen_id")
    try:
        fb.send_typing(thread_id, msg_id=last_seen, on=True)
    except (CookieExpiredError, AccountBlockedError) as e:
        LOG.critical("auth/block error on typing start: %s", e)
        send_alert(str(e))
        return
    except Exception as e:
        LOG.warning("typing start failed: %s", e)

    time.sleep(max(0.0, min(typing_ms, TYPING_MS_CAP)) / 1000.0)

    try:
        sent = fb.send_bubbles(
            thread_id,
            bubbles,
            typing_ms_per_bubble=1600,
            before_send=lambda _tid: state.wait_for_slot(tstate, time.time()),
            after_send=lambda _tid: (state.record_send(tstate), state.save()),
        )
    except (CookieExpiredError, AccountBlockedError) as e:
        LOG.critical("auth/block error while sending: %s", e)
        send_alert(str(e))
        return
    except Exception as e:
        LOG.error("send_bubbles exception: %s", e)
        sent = 0

    try:
        fb.send_typing(thread_id, msg_id=last_seen, on=False)
    except Exception as e:
        LOG.warning("typing stop failed: %s", e)

    if sent > 0:
        now_ts = time.time()
        tstate["last_reply_at"] = now_ts
        state.data["last_reply_at"] = now_ts
        state.data["last_seen_id"] = tstate.get("last_seen_id")
        state.save()
        LOG.info("Ritu sent %d bubble(s) (thread=%s)", sent, thread_id)
        LOG.info("Ritu: %s", " / ".join(bubbles)[:250])

def run() -> None:
    setup_logging()
    LOG.info("Ritu bot v4 starting (threads=%d)", len(TARGET_THREAD_IDS))

    if not WORKER_URL.startswith("http") or "YOURNAME" in WORKER_URL:
        LOG.critical("WORKER_URL is not configured — set RITU_WORKER_URL")
        return
    if "PUT_A_" in AUTH_KEY:
        LOG.warning(
            "AUTH_KEY placeholder detected — set RITU_AUTH_KEY to the SAME value "
            "as the Worker's AUTH_KEY"
        )

    cookies = load_cookies()
    state = StateStore(STATE_FILE)

    try:
        fb = FBCookieClient(cookies)
    except CookieExpiredError as e:
        LOG.critical("cookie invalid/expired: %s", e)
        send_alert("Cookie expired — re-extract cookies")
        return
    except AccountBlockedError as e:
        LOG.critical("account blocked: %s", e)
        send_alert("Facebook account blocked/checkpoint")
        return
    except Exception as e:
        LOG.critical("FB client init failed: %s", e)
        send_alert("FB client init failed")
        return

    LOG.info("logged in as c_user=%s", cookies.get("c_user"))

    for tid in TARGET_THREAD_IDS:
        tstate = state.thread(tid)
        if not tstate.get("last_seen_id"):
            try:
                initial = fb.get_thread_messages(tid, limit=5)
                if initial:
                    tstate["last_seen_id"] = initial[-1]["id"]
                    state.data["last_seen_id"] = tstate["last_seen_id"]
                    state.save()
                    LOG.info("primed last_seen_id (thread=%s)", tid)
            except (CookieExpiredError, AccountBlockedError) as e:
                LOG.critical("auth/block error while priming: %s", e)
                send_alert(str(e))
                fb.close()
                return
            except Exception as e:
                LOG.warning("prime failed (thread=%s): %s", tid, e)

    failures = 0
    last_health = time.time()
    if not check_health():
        failures = 1
        LOG.warning("initial Worker health check failed (1/%d)", HEALTH_FAIL_LIMIT)

    pending: dict[str, dict[str, Any]] = {}
    was_offline = is_offline(datetime.now(BD_TZ))
    LOG.info("polling started (offline_now=%s)", was_offline)

    try:
        while True:
            try:
                now_dt = datetime.now(BD_TZ)
                offline = is_offline(now_dt)

                if offline and not was_offline:
                    LOG.info("offline hours started — queuing incoming messages")
                if not offline and was_offline:
                    LOG.info("online — processing queued messages")
                    for tid in TARGET_THREAD_IDS:
                        queued = state.drain_queue(state.thread(tid))
                        bodies = [str(m.get("body", "")).strip() for m in queued]
                        bodies = [b for b in bodies if b]
                        if bodies:
                            pending[tid] = {
                                "messages": ["\n".join(bodies)],
                                "deadline": time.time(),
                                "wakeup": True,
                                "last_msg_at": time.time(),
                            }
                was_offline = offline

                if time.time() - last_health >= HEALTH_PING_SEC:
                    last_health = time.time()
                    if check_health():
                        failures = 0
                    else:
                        failures += 1
                        LOG.error(
                            "Worker health failed %d/%d", failures, HEALTH_FAIL_LIMIT
                        )
                        if failures >= HEALTH_FAIL_LIMIT:
                            LOG.critical("Worker unhealthy — stopping polling")
                            send_alert("Worker /health failed 3 times — bot stopped")
                            break

                for tid in TARGET_THREAD_IDS:
                    tstate = state.thread(tid)
                    try:
                        new_msgs = fb.poll_new(tid, tstate.get("last_seen_id"))
                    except CookieExpiredError as e:
                        LOG.critical("cookie expired: %s", e)
                        send_alert("Cookie expired — re-extract cookies")
                        return
                    except AccountBlockedError as e:
                        LOG.critical("account blocked: %s", e)
                        send_alert("Facebook account blocked/checkpoint")
                        return
                    except Exception as e:
                        LOG.warning("poll error (thread=%s): %s", tid, e)
                        continue

                    for msg in new_msgs:
                        if msg.get("sender_id") == fb.user_id:
                            continue

                        tstate["last_seen_id"] = msg["id"]
                        state.data["last_seen_id"] = msg["id"]
                        state.save()

                        if msg.get("has_media"):
                            LOG.info(
                                "media received (thread=%s, type=%s) — skipping",
                                tid,
                                msg.get("media_type") or "unknown",
                            )
                            continue

                        body = str(msg.get("body") or "").strip()
                        if not body:
                            continue

                        try:
                            fb.mark_as_seen(tid, [msg["id"]])
                        except (CookieExpiredError, AccountBlockedError) as e:
                            LOG.critical("auth/block on mark_as_seen: %s", e)
                            send_alert(str(e))
                            return
                        except Exception as e:
                            LOG.warning("mark_as_seen failed: %s", e)

                        LOG.info("user (thread=%s): %s", tid, body[:250])

                        if offline:
                            state.queue_message(
                                tstate,
                                {"id": msg["id"], "body": body, "ts": int(time.time())},
                            )
                            LOG.info("offline — message queued (thread=%s)", tid)
                            continue

                        entry = pending.setdefault(
                            tid,
                            {"messages": [], "deadline": 0.0, "wakeup": False, "last_msg_at": time.time()},
                        )
                        entry["messages"].append(body)
                        entry["last_msg_at"] = time.time()
                        entry["deadline"] = time.time() + DEBOUNCE_MS / 1000.0
                        LOG.debug(
                            "debounce reset (thread=%s, buffered=%d)",
                            tid,
                            len(entry["messages"]),
                        )

                for tid in list(pending.keys()):
                    entry = pending[tid]
                    if time.time() < entry["deadline"]:
                        continue
                    batch = "\n".join(entry.get("messages", []))
                    wakeup = bool(entry.get("wakeup"))
                    last_msg_at = float(entry.get("last_msg_at") or time.time())
                    pending.pop(tid, None)
                    if batch.strip():
                        process_batch(fb, state, tid, batch, wakeup, last_msg_at)

                time.sleep(POLL_INTERVAL_SEC)

            except KeyboardInterrupt:
                LOG.info("stopped by user")
                break
            except Exception as e:
                LOG.exception("main loop exception: %s", e)
                time.sleep(10)
    finally:
        fb.close()
        LOG.info("bot stopped")

if __name__ == "__main__":
    run()
