#!/usr/bin/env python3
"""
Local NGINX auth_request gate for Jellyfin Direct Play caching.
- Validates user/API credentials strictly against JELLYFIN_ORIGIN_URL.
- Never trusts client-supplied UserId; resolves identity from /Users/Me.
- Enforces per-user library permissions and parental rating restrictions via /Users/{id}/Items/{itemId}.
- Hardening: Rejects unknown client-supplied MediaSourceId values (HTTP 403 for NGINX auth_request).
- Returns authoritative canonical ItemId, MediaSourceId, and MediaSource ETag for cache-key versioning.
- Never logs credentials or tokens.
"""
import http.server
import json
import os
import re
import socketserver
import sys
import urllib.error
import urllib.request

ORIGIN = os.environ.get("JELLYFIN_ORIGIN_URL", "http://host.docker.internal:8096").rstrip("/")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8097"))
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
SAFE_VER_RE = re.compile(r"[^0-9A-Za-z._-]")


def norm_uuid(val: str) -> str:
    if not val:
        return ""
    return val.replace("-", "").strip().lower()


def jf_get(path: str, auth_headers: dict, timeout: float = 10.0):
    req = urllib.request.Request(f"{ORIGIN}{path}", method="GET", headers=auth_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 502, b""


class AuthGateHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"X-Status": "ok"})
            return

        raw_item = self.headers.get("X-JF-Item-Id", "")
        raw_ms = self.headers.get("X-JF-Media-Source", "")
        item_id = norm_uuid(raw_item)
        req_ms = norm_uuid(raw_ms)

        if not HEX32_RE.match(item_id):
            self._send(403)
            return

        # Extract credentials ONLY from headers or NGINX-extracted query token (never UserId)
        auth_hdr = self.headers.get("Authorization", "").strip()
        emby_auth = self.headers.get("X-Emby-Authorization", "").strip()
        emby_tok = self.headers.get("X-Emby-Token", "").strip()
        query_tok = self.headers.get("X-JF-Query-Token", "").strip()

        out_headers = {"Accept": "application/json"}
        if auth_hdr:
            out_headers["Authorization"] = auth_hdr
        elif emby_auth:
            out_headers["X-Emby-Authorization"] = emby_auth
            out_headers["Authorization"] = emby_auth
        elif emby_tok:
            out_headers["Authorization"] = f'MediaBrowser Token="{emby_tok}"'
            out_headers["X-Emby-Token"] = emby_tok
        elif query_tok:
            out_headers["Authorization"] = f'MediaBrowser Token="{query_tok}"'
        else:
            self._send(401)
            return

        # Step 1: Resolve authenticated principal via /Users/Me
        st_me, body_me = jf_get("/Users/Me", out_headers)

        item_obj = None
        if st_me == 200:
            try:
                user_obj = json.loads(body_me)
                user_id = norm_uuid(user_obj.get("Id", ""))
                policy = user_obj.get("Policy") or {}
                if not HEX32_RE.match(user_id) or policy.get("IsDisabled", False):
                    self._send(403)
                    return
            except Exception:
                self._send(502)
                return

            # Step 2 (User session token): Enforce per-user library & parental permissions
            st_item, body_item = jf_get(f"/Users/{user_id}/Items/{item_id}", out_headers)
            if st_item == 200:
                try:
                    item_obj = json.loads(body_item)
                except Exception:
                    self._send(502)
                    return
            elif st_item in (403, 404):
                self._send(403)
                return
            elif st_item == 401:
                self._send(401)
                return
            else:
                self._send(502)
                return

        elif st_me == 400:
            # Admin/server API key (not bound to a specific user)
            st_item, body_item = jf_get(
                f"/Items?Ids={item_id}&Fields=MediaSources,Etag", out_headers
            )
            if st_item == 200:
                try:
                    items = json.loads(body_item).get("Items") or []
                    if not items:
                        self._send(403)
                        return
                    item_obj = items[0]
                except Exception:
                    self._send(502)
                    return
            elif st_item in (401, 403):
                self._send(401)
                return
            else:
                self._send(502)
                return

        elif st_me in (401, 403):
            self._send(401)
            return
        else:
            self._send(502)
            return

        # Step 3: Resolve authoritative MediaSourceId & ETag version
        # Hardening: Never echo arbitrary client-supplied MediaSourceId into the cache key.
        # If req_ms is specified and does not match any source on this item, reject with 403
        # (NGINX auth_request treats 403 cleanly; 404 would trigger 500 Internal Server Error).
        sources = item_obj.get("MediaSources") or []
        chosen = None
        if req_ms:
            for s in sources:
                if norm_uuid(s.get("Id", "")) == req_ms:
                    chosen = s
                    break
            if chosen is None:
                self._send(403)
                return
        elif sources:
            chosen = sources[0]

        if chosen:
            resolved_ms = norm_uuid(chosen.get("Id", "")) or item_id
            raw_ver = chosen.get("ETag") or item_obj.get("Etag") or str(chosen.get("Size", "0"))
        else:
            resolved_ms = item_id
            raw_ver = item_obj.get("Etag") or "0"

        cache_ver = SAFE_VER_RE.sub("", str(raw_ver))[:64] or "0"

        self._send(
            200,
            {
                "X-JF-Item-Id": item_id,
                "X-JF-Media-Source": resolved_ms,
                "X-JF-Cache-Version": cache_ver,
                "Cache-Control": "private, max-age=300",
            },
        )


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    srv = ReusableThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), AuthGateHandler)
    sys.stderr.write(f"jf-auth-gate listening on {LISTEN_HOST}:{LISTEN_PORT} -> {ORIGIN}\n")
    sys.stderr.flush()
    srv.serve_forever()
