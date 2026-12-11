#!/usr/bin/env python3
"""Local proxy from the rtc-cpp test binaries to the credential vendor.

Each POST is forwarded unchanged to --upstream with a GitHub OIDC token for
that audience; the vendor's status and body come back unchanged. Callers must
send the per-job key in X-Vendor-Proxy-Key.

stdin carries three lines: ACTIONS_ID_TOKEN_REQUEST_URL,
ACTIONS_ID_TOKEN_REQUEST_TOKEN and the key. Passing them this way keeps them
out of `ps` and /proc/<pid>/environ. It doesn't stop code that has root.

The logs are public: one status line per request, never bodies, headers or tokens.
"""

import argparse
import base64
import hmac
import http.client
import http.server
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

KEY_HEADER = "X-Vendor-Proxy-Key"
MAX_BODY_BYTES = 64 * 1024
CLIENT_TIMEOUT = 30
OIDC_TIMEOUT = 15
UPSTREAM_TIMEOUT = 60
OIDC_REFRESH_MARGIN = 60  # seconds before expiry to fetch a new token
UPSTREAM_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)


def log(msg):
    print(f"vendor-proxy: {msg}", file=sys.stderr, flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx as-is: following one would send the OIDC token elsewhere."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def jwt_exp(token):
    """The token's `exp`, or 0 (don't cache) if it can't be read."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


class OidcTokenSource:
    """GitHub OIDC tokens for one audience, each reused until near expiry."""

    def __init__(self, request_url, request_token, audience):
        sep = "&" if "?" in request_url else "?"
        self._url = request_url + sep + urllib.parse.urlencode({"audience": audience})
        self._request_token = request_token
        self._lock = threading.Lock()
        self._token = None
        self._exp = 0

    def get(self):
        with self._lock:
            if self._token and time.time() < self._exp - OIDC_REFRESH_MARGIN:
                return self._token
            req = urllib.request.Request(self._url, headers={
                "Authorization": f"bearer {self._request_token}",
                "Accept": "application/json",
            })
            with OPENER.open(req, timeout=OIDC_TIMEOUT) as resp:
                self._token = json.load(resp)["value"]
            self._exp = jwt_exp(self._token)
            return self._token


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "vendor-proxy"
    sys_version = ""
    timeout = CLIENT_TIMEOUT  # a stalled client can't hold a thread forever

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, b'{"ok":true}')
        else:
            self._fail(404, "only POST is proxied")

    def do_POST(self):
        start = time.monotonic()
        if not hmac.compare_digest(self.headers.get(KEY_HEADER, "").encode(), self.server.key):
            self._fail(403, f"missing or wrong {KEY_HEADER}")
            return
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdigit()):
            self._fail(411, "Content-Length required")
            return
        if int(length) > MAX_BODY_BYTES:
            self._fail(413, "request body too large")
            return
        try:
            body = self.rfile.read(int(length))
        except OSError:
            log("POST -> dropped (client stalled or gone mid-body)")
            return
        if len(body) != int(length):
            self._fail(400, "body shorter than Content-Length")
            return

        try:
            oidc_token = self.server.tokens.get()
        except Exception as e:  # noqa: BLE001 - every failure here is the proxy's
            self._fail(502, f"couldn't get a GitHub OIDC token ({type(e).__name__})")
            return

        req = urllib.request.Request(self.server.upstream, data=body, method="POST", headers={
            "Content-Type": self.headers.get("Content-Type", "application/json"),
            "Accept": "application/json",
            "Authorization": f"Bearer {oidc_token}",
        })
        try:
            try:
                resp = OPENER.open(req, timeout=UPSTREAM_TIMEOUT)
            except urllib.error.HTTPError as e:
                resp = e  # 4xx/5xx/3xx: pass through
            with resp:
                status, ctype, data = resp.getcode(), resp.headers.get("Content-Type"), resp.read()
        except UPSTREAM_ERRORS as e:
            self._fail(502, f"couldn't reach the vendor ({type(e).__name__})")
            return
        if self._send(status, data, ctype):
            log(f"POST -> {status} in {time.monotonic() - start:.2f}s")

    def _send(self, status, data, ctype=None):
        """Reply; False if the client has already gone."""
        try:
            self.send_response_only(status)
            self.send_header("Content-Type", ctype or "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            return True
        except OSError:
            log(f"{self.command} -> client gone before the {status} reply")
            return False

    def _fail(self, status, message):
        self._send(status, json.dumps({"error": message}).encode())
        log(f"{self.command} -> {status} ({message})")

    def log_message(self, format, *args):  # noqa: A002 - base class signature
        pass  # do_POST/_fail log instead, without request details


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--upstream", required=True, help="vendor endpoint, also the OIDC audience")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--ready-file", required=True, help="gets this proxy's URL once listening")
    args = parser.parse_args()

    if not args.upstream.startswith("https://"):
        sys.exit("vendor-proxy: --upstream must be https://")
    request_url, request_token, key = (sys.stdin.readline().strip() for _ in range(3))
    if not (request_url and request_token and key):
        sys.exit("vendor-proxy: expected 3 lines on stdin (does the job have `id-token: write`?)")

    server = http.server.ThreadingHTTPServer((args.bind, 0), Handler)
    server.daemon_threads = True
    server.upstream = args.upstream
    server.key = key.encode()
    server.tokens = OidcTokenSource(request_url, request_token, args.upstream)
    del request_url, request_token, key

    host, port = server.server_address[:2]
    tmp = f"{args.ready_file}.tmp"
    with open(tmp, "w") as f:
        f.write(f"http://{host}:{port}\n")
    os.replace(tmp, args.ready_file)
    log(f"listening on {host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
