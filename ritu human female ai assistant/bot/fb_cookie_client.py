from __future__ import annotations

import html
import json
import logging
import os
import random
import re
import string
import threading
import time
from typing import Any, Callable, Optional

import requests

LOG = logging.getLogger("fb")

FB_BASE = "https://www.facebook.com"
GRAPHQL_URL = FB_BASE + "/api/graphql"
SEND_URL = FB_BASE + "/messaging/send/"
TYPING_URL = FB_BASE + "/ajax/messaging/typ.php"
READ_URL = FB_BASE + "/ajax/mercury/change_read_status.php"

DEFAULT_DOC_ID = "9523489954627239"

FB_DOC_ID = os.getenv("FB_DOC_ID", DEFAULT_DOC_ID).strip() or DEFAULT_DOC_ID
FB_DOC_ID_FALLBACKS = [
    d.strip() for d in os.getenv("FB_DOC_ID_FALLBACKS", "").split(",") if d.strip()
]
THREAD_DOC_IDS: list[str] = []
for _d in [FB_DOC_ID] + FB_DOC_ID_FALLBACKS:
    if _d and _d not in THREAD_DOC_IDS:
        THREAD_DOC_IDS.append(_d)

_send_primary = os.getenv("FB_SEND_DOC_ID", "").strip()
_send_fallbacks = [
    d.strip() for d in os.getenv("FB_SEND_DOC_ID_FALLBACKS", "").split(",") if d.strip()
]
SEND_DOC_IDS: list[str] = (
    [_send_primary] + [d for d in _send_fallbacks if d != _send_primary]
    if _send_primary
    else list(THREAD_DOC_IDS)
)

SEND_MAX_ATTEMPTS = 3
SEND_BACKOFFS = [2, 5]
REQUEST_TIMEOUT = 20
DTD_REFRESH_SECONDS = 6 * 60 * 60

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

class CookieExpiredError(Exception):
    pass

class AccountBlockedError(Exception):
    pass

def _base36(n: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n <= 0:
        return "0"
    out = ""
    while n:
        n, rem = divmod(n, 36)
        out = alphabet[rem] + out
    return out

def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0

class FBCookieClient:
    _req_seq = 0
    _req_lock = threading.Lock()

    def __init__(self, cookies: dict[str, str], validate: bool = True):
        if not isinstance(cookies, dict) or not cookies.get("c_user"):
            raise CookieExpiredError("c_user missing from cookies — check COOKIES/cookies.json")

        self.s = requests.Session()
        self.s.cookies.update({str(k): str(v) for k, v in cookies.items()})
        self.user_id = str(cookies["c_user"])

        self.ua = random.choice(USER_AGENTS)
        self.s.headers.update(
            {
                "User-Agent": self.ua,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": FB_BASE,
                "Referer": FB_BASE + "/",
                "X-Facebook-Locale": "en_US",
                "X-Requested-With": "XMLHttpRequest",
            }
        )

        self.fb_dtsg: Optional[str] = None
        self._dtsg_refreshed_at = 0.0
        self.last_dtsg_refresh = 0.0

        self.__rev = "1000000000"
        self.__spin_r = "1000000000"
        self.__spin_b = "trunk"

        self._refresh_dtsg(force=True)
        if validate and not self.is_valid():
            raise CookieExpiredError(
                "Cookie validation failed (/me redirected to login). "
                "Re-extract cookies — README 'Cookie extraction' section."
            )

    @staticmethod
    def _jazoest(token: str) -> str:
        return "2" + str(sum(ord(c) for c in token))

    @staticmethod
    def _msgid() -> str:
        return "mid." + "".join(
            random.choices(string.ascii_lowercase + string.digits, k=24)
        )

    def _next_req(self) -> str:
        with FBCookieClient._req_lock:
            FBCookieClient._req_seq += 1
            seq = FBCookieClient._req_seq
        return _base36(seq)

    def _common(self) -> dict[str, str]:
        token = self.fb_dtsg or ""
        return {
            "av": self.user_id,
            "__user": self.user_id,
            "fb_dtsg": token,
            "jazoest": self._jazoest(token),
            "__req": self._next_req(),
            "__rev": self.__rev,
            "__spin_r": self.__spin_r,
            "__spin_b": self.__spin_b,
            "__spin_t": str(int(time.time())),
        }

    def _ensure_dtsg(self, force: bool = False) -> bool:
        stale = time.time() - self._dtsg_refreshed_at > DTD_REFRESH_SECONDS
        if not self.fb_dtsg or stale or force:
            return self._refresh_dtsg(force=True)
        return True

    def _detect_block(self, text: str, status: int = 200, url: str = "") -> None:
        low = (text or "").lower()
        low_url = (url or "").lower()
        if "checkpoint" in low_url or "checkpoint" in low[:4000]:
            LOG.critical("Facebook checkpoint detected — account needs review")
            raise AccountBlockedError("Facebook checkpoint page detected")
        if "you're temporarily blocked" in low or "temporarily blocked" in low:
            LOG.critical("Facebook temporary block detected")
            raise AccountBlockedError("Account temporarily blocked by Facebook")
        if status == 403:
            LOG.critical("HTTP 403 from Facebook — possible ban/restriction")
            raise AccountBlockedError("HTTP 403 from Facebook")
        if "/login/" in low_url or "facebook.com/login" in low or 'action="/login"' in low:
            LOG.critical("Facebook login page detected — cookie expired mid-run")
            raise CookieExpiredError("Cookie expired mid-run (login page returned)")

    def is_valid(self) -> bool:
        try:
            r = self.s.get(FB_BASE + "/me", timeout=REQUEST_TIMEOUT, allow_redirects=True)
        except Exception as e:
            LOG.warning("cookie validation network error: %s", e)
            return False

        text = r.text or ""
        final_url = (r.url or "").lower()
        self._detect_block(text, r.status_code, final_url)

        if r.status_code in (401, 403) or "/login" in final_url:
            return False

        low = text.lower()
        if "/login" in low and self.user_id not in text:
            return False
        if len(text) < 500:
            return False

        if (
            self.user_id in text
            or '"viewer"' in low
            or "logout" in low
            or 'name="logout"' in low
        ):
            LOG.info("cookie validation OK (c_user=%s)", self.user_id)
            return True
        return False

    def _refresh_dtsg(self, force: bool = False) -> bool:
        if (
            not force
            and self.fb_dtsg
            and time.time() - self._dtsg_refreshed_at < DTD_REFRESH_SECONDS
        ):
            return True

        try:
            r = self.s.get(
                FB_BASE + "/",
                params={"_": str(int(time.time()))},
                timeout=REQUEST_TIMEOUT,
            )
        except Exception as e:
            LOG.warning("fb_dtsg refresh network error: %s", e)
            return False

        self._detect_block(r.text, r.status_code, r.url)
        text = r.text or ""
        patterns = [
            r'"DTSGInitData".*?"token"\s*:\s*"([^"]+)"',
            r'name="fb_dtsg"\s+value="([^"]+)"',
            r'"fb_dtsg"\s*:\s*"([^"]+)"',
            r'\["fb_dtsg",\s*null,\s*"([^"]+)"',
        ]
        for pattern in patterns:
            m = re.search(pattern, text, re.S)
            if not m:
                continue
            token = html.unescape(m.group(1)).strip()
            if len(token) > 5:
                self.fb_dtsg = token
                self._dtsg_refreshed_at = time.time()
                self.last_dtsg_refresh = self._dtsg_refreshed_at
                LOG.info("fb_dtsg refreshed")
                return True

        LOG.warning(
            "fb_dtsg NOT found — cookies may be expired. "
            "Re-extract cookies (README 'Cookie extraction')."
        )
        return False

    @staticmethod
    def _strip_json_prefix(text: str) -> Optional[Any]:
        t = (text or "").strip()
        if t.startswith("for (;;);"):
            t = t[len("for (;;);") :]
        lines = [ln for ln in t.splitlines() if ln.strip()]
        for line in reversed(lines):
            try:
                return json.loads(line.strip())
            except (ValueError, TypeError):
                continue
        return None

    def _is_send_success(self, text: str, status: int) -> bool:
        raw = (text or "").strip()
        if status >= 400:
            return False

        data = self._strip_json_prefix(raw)
        if data is None:
            if raw in ("", "for (;;);"):
                return True
            low = raw.lower()
            if "error" in low or "login" in low or "checkpoint" in low:
                return False
            return True

        if not isinstance(data, dict):
            return False
        if data.get("error") or data.get("errorSummary") or data.get("error_summary"):
            LOG.warning("send body has error key: %s", str(data.get("errorSummary") or data.get("error"))[:160])
            return False
        if data.get("errors"):
            return False
        if data.get("success") is False:
            return False
        payload = data.get("payload")
        if isinstance(payload, dict) and payload.get("error"):
            return False
        return True

    def _post_graphql(
        self,
        payload: dict[str, str],
        doc_ids: list[str],
        require_data: bool = True,
    ) -> Optional[dict[str, Any]]:
        last_error = "no doc_id configured"
        for doc_id in doc_ids:
            attempt_payload = dict(payload)
            attempt_payload["doc_id"] = doc_id
            try:
                r = self.s.post(GRAPHQL_URL, data=attempt_payload, timeout=REQUEST_TIMEOUT)
                self._detect_block(r.text, r.status_code, r.url)
                parsed = self._strip_json_prefix(r.text)
                if not isinstance(parsed, dict):
                    last_error = "non-JSON response"
                    continue
                if parsed.get("errors"):
                    last_error = str(parsed["errors"])[:200]
                    continue
                if require_data and not parsed.get("data"):
                    last_error = "empty data"
                    continue
                return parsed
            except (CookieExpiredError, AccountBlockedError):
                raise
            except Exception as e:
                last_error = str(e)

            LOG.warning(
                "doc_id %s failed: %s — trying next fallback", doc_id, last_error
            )

        LOG.warning(
            "ALL doc_id attempts failed (%s). Last error: %s. "
            "Open F12 -> Network -> /api/graphql/ -> Request payload -> copy "
            "the current 'doc_id' value into FB_DOC_ID (README).",
            ", ".join(doc_ids) or "(none)",
            last_error,
        )
        return None

    def send_message(self, thread_id: str, body: str) -> bool:
        if not body or not str(body).strip():
            return False

        last_error = ""
        for attempt in range(1, SEND_MAX_ATTEMPTS + 1):
            try:
                if not self._ensure_dtsg(force=attempt > 1):
                    raise CookieExpiredError("no fb_dtsg available")

                data = self._common()
                data.update(
                    {
                        "thread_fbid": str(thread_id),
                        "body": str(body),
                        "msgid": self._msgid(),
                    }
                )
                r = self.s.post(SEND_URL, data=data, timeout=REQUEST_TIMEOUT)
                self._detect_block(r.text, r.status_code, r.url)

                if r.status_code == 200 and self._is_send_success(r.text, r.status_code):
                    LOG.info("message sent (thread=%s, attempt=%d)", thread_id, attempt)
                    return True

                last_error = f"HTTP {r.status_code}: {r.text[:120]}"
                LOG.warning(
                    "send attempt %d/%d failed (thread=%s): %s",
                    attempt,
                    SEND_MAX_ATTEMPTS,
                    thread_id,
                    last_error,
                )
            except (CookieExpiredError, AccountBlockedError):
                raise
            except Exception as e:
                last_error = str(e)
                LOG.warning(
                    "send attempt %d/%d exception (thread=%s): %s",
                    attempt,
                    SEND_MAX_ATTEMPTS,
                    thread_id,
                    last_error,
                )

            if attempt < SEND_MAX_ATTEMPTS:
                delay = SEND_BACKOFFS[attempt - 1] if attempt - 1 < len(SEND_BACKOFFS) else 5
                LOG.info("backing off %ds before retry (thread=%s)", delay, thread_id)
                time.sleep(delay)

        LOG.warning("legacy send exhausted (thread=%s) — GraphQL fallback", thread_id)
        try:
            return self._graphql_send(thread_id, body)
        except (CookieExpiredError, AccountBlockedError):
            raise
        except Exception as e:
            LOG.error("GraphQL send fallback failed: %s", e)
            return False

    def _graphql_send(self, thread_id: str, body: str) -> bool:
        if not self._ensure_dtsg():
            return False
        variables = {
            "messagetext": str(body),
            "threadid": str(thread_id),
            "userid": self.user_id,
            "clientMutationId": str(int(time.time() * 1000)),
            "attrs": [
                {"key": "source", "value": "source_id:" + str(int(time.time() * 1000))}
            ],
        }
        payload = self._common()
        payload.update(
            {
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": "LSPlatformGraphQLLightspeedRequestForSendMessageMutation",
                "variables": json.dumps(variables, separators=(",", ":")),
            }
        )
        result = self._post_graphql(payload, SEND_DOC_IDS, require_data=True)
        if result is not None:
            LOG.info("message sent via GraphQL fallback (thread=%s)", thread_id)
            return True
        return False

    def send_bubbles(
        self,
        thread_id: str,
        bubbles: list[str],
        typing_ms_per_bubble: int = 1600,
        before_send: Optional[Callable[[str], bool]] = None,
        after_send: Optional[Callable[[str], None]] = None,
    ) -> int:
        sent = 0
        total = len(bubbles)
        for i, bubble in enumerate(bubbles):
            if not bubble or not str(bubble).strip():
                continue
            if before_send is not None:
                try:
                    allowed = bool(before_send(thread_id))
                except Exception as e:
                    LOG.warning("before_send hook error: %s", e)
                    allowed = False
                if not allowed:
                    LOG.warning("send skipped by rate limiter (thread=%s)", thread_id)
                    break

            ok = self.send_message(thread_id, str(bubble))
            if not ok:
                LOG.error("bubble send failed (thread=%s, bubble=%d/%d)", thread_id, i + 1, total)
                break

            sent += 1
            if after_send is not None:
                try:
                    after_send(thread_id)
                except Exception as e:
                    LOG.warning("after_send hook error: %s", e)

            if i < total - 1:
                pause = typing_ms_per_bubble / 1000 + random.uniform(0.5, 1.5)
                time.sleep(pause)
        return sent

    def _parse_thread_data(self, parsed: dict[str, Any]) -> list[dict[str, Any]]:
        thread = ((parsed.get("data") or {}).get("message_thread") or {})
        edges = (thread.get("messages") or {}).get("edges") or []
        out: list[dict[str, Any]] = []

        for edge in edges:
            node = edge.get("node") or {}
            sender = node.get("message_sender") or {}
            sender_id = sender.get("id") if isinstance(sender, dict) else sender
            message = node.get("message") or {}
            text = message.get("text") or node.get("snippet") or ""

            attachments = message.get("attachments") or []
            media_type = None
            for att in attachments:
                typename = (att.get("attachable") or {}).get("__typename") or att.get("type") or ""
                low = str(typename).lower()
                if any(k in low for k in ("image", "photo", "sticker", "voice", "audio", "video")):
                    media_type = low
                    break

            mid = node.get("message_id") or node.get("id")
            if not mid:
                continue
            out.append(
                {
                    "id": str(mid),
                    "sender_id": str(sender_id) if sender_id else None,
                    "body": str(text or ""),
                    "timestamp": str(node.get("timestamp_precise") or node.get("timestamp") or 0),
                    "has_media": bool(attachments) or not bool(text),
                    "media_type": media_type,
                }
            )

        out.sort(key=lambda m: _safe_int(m["timestamp"]))
        return out

    def _fetch_thread(self, thread_id: str, limit: int) -> list[dict[str, Any]]:
        if not self._ensure_dtsg():
            return []
        variables = {
            "id": str(thread_id),
            "message_limit": limit,
            "load_messages": True,
            "load_read_receipts": False,
            "before": None,
        }
        payload = self._common()
        payload.update(
            {
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": "ThreadQuery",
                "variables": json.dumps(variables, separators=(",", ":")),
            }
        )
        parsed = self._post_graphql(payload, THREAD_DOC_IDS, require_data=True)
        if parsed is None:
            return []
        return self._parse_thread_data(parsed)

    def get_thread_messages(self, thread_id: str, limit: int = 15) -> list[dict[str, Any]]:
        msgs = self._fetch_thread(thread_id, limit)
        if not msgs:
            LOG.warning("empty thread result — forcing dtsg refresh and retrying once")
            self._refresh_dtsg(force=True)
            msgs = self._fetch_thread(thread_id, limit)
        return msgs

    def poll_new(self, thread_id: str, last_msg_id: Optional[str] = None) -> list[dict[str, Any]]:
        msgs = self.get_thread_messages(thread_id)
        if not msgs:
            return []
        msgs.sort(key=lambda m: _safe_int(m["timestamp"]))

        incoming = [m for m in msgs if m["sender_id"] != self.user_id]
        if last_msg_id is None:
            return incoming

        index = next((i for i, m in enumerate(msgs) if m["id"] == last_msg_id), None)
        if index is None:
            LOG.warning(
                "last_seen_id not in current window — returning %d recent incoming messages",
                len(incoming),
            )
            return incoming

        tail = msgs[index + 1 :]
        return [m for m in tail if m["sender_id"] != self.user_id]

    def mark_as_seen(self, thread_id: str, msg_ids: list[str]) -> bool:
        if not msg_ids:
            return False
        if not self._ensure_dtsg():
            return False
        data = self._common()
        for mid in msg_ids:
            data[f"ids[{mid}]"] = "true"
        data.update(
            {
                "shouldSendReadReceipts": "true",
                "watermarkTimestamp": str(int(time.time() * 1000)),
                "thread_fbid": str(thread_id),
            }
        )
        try:
            r = self.s.post(READ_URL, data=data, timeout=REQUEST_TIMEOUT)
            self._detect_block(r.text, r.status_code, r.url)
            if r.status_code == 200:
                LOG.info("marked %d message(s) as seen (thread=%s)", len(msg_ids), thread_id)
                return True
            LOG.warning("mark_as_seen failed HTTP %d", r.status_code)
        except (CookieExpiredError, AccountBlockedError):
            raise
        except Exception as e:
            LOG.warning("mark_as_seen exception: %s", e)
        return False

    def send_typing(self, thread_id: str, msg_id: Optional[str] = None, on: bool = True) -> bool:
        if not self._ensure_dtsg():
            return False
        data = self._common()
        data.update(
            {
                "typ": "1" if on else "0",
                "to": str(thread_id),
                "source": "source_id:" + str(msg_id or int(time.time() * 1000)),
            }
        )
        try:
            r = self.s.post(TYPING_URL, data=data, timeout=REQUEST_TIMEOUT)
            if r.status_code == 200:
                return True
            LOG.warning("typing indicator failed HTTP %d", r.status_code)
        except Exception as e:
            LOG.warning("typing indicator exception: %s", e)
        return False

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass
