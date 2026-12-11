#!/usr/bin/env python3
"""Local proxy between the rtc-cpp test binaries and the credential vendor.

The test binaries need Twilio access tokens and a few Video REST calls (room
creation, subscribe rules). They don't get Twilio credentials: they POST their
JSON request to TWILIO_TEST_VENDOR_URL, which points here. This proxy attaches
a GitHub Actions OIDC token minted for the vendor's audience, forwards the body
unchanged to the vendor (a Twilio Serverless Function, see
twilio-internal/video-sdk-e2e-credential-vendor), and returns the vendor's
status and body unchanged. The vendor checks the OIDC token's repository,
workflow, ref and runner before it signs anything.

Inputs:
  - stdin: two lines, ACTIONS_ID_TOKEN_REQUEST_URL then
    ACTIONS_ID_TOKEN_REQUEST_TOKEN. They come on stdin, not in the environment
    or on the command line, so a test binary running as the same user can't
    read them from /proc/<pid>/environ or `ps`. With them anyone can request an
    OIDC token for any audience, the AWS role's included, for the rest of the
    job.
  - --upstream: the vendor endpoint, which is also the OIDC audience: the
    vendor only accepts tokens minted for its own URL.
  - --bind: the address to listen on; the port is picked by the OS.
  - --ready-file: once listening, the proxy writes its URL there.

Logging policy: this repo's Actions logs are public. The proxy logs one line
per request (method, status, duration), never a request or response body, a
header, or a token. OIDC failures log the exception type only.
"""

import argparse
import base64
import http.server
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# The vendor's requests are small JSON objects; this only stops a runaway client.
MAX_BODY_BYTES = 64 * 1024
OIDC_TIMEOUT_SECONDS = 15
UPSTREAM_TIMEOUT_SECONDS = 60
# A cached OIDC token is replaced this long before it expires.
OIDC_REFRESH_MARGIN_SECONDS = 60


def log(msg):
    print(f"vendor-proxy: {msg}", file=sys.stderr, flush=True)


def jwt_exp(token):
    """The token's `exp` claim, or 0 when it can't be read (then it isn't cached)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


class OidcTokenSource:
    """Requests GitHub OIDC tokens for one audience, reusing one until shortly before it expires."""

    def __init__(self, request_url, request_token, audience):
        sep = "&" if "?" in request_url else "?"
        self._url = request_url + sep + urllib.parse.urlencode({"audience": audience})
        self._request_token = request_token
        self._lock = threading.Lock()
        self._token = None
        self._exp = 0

    def get(self):
        with self._lock:
            if self._token and time.time() < self._exp - OIDC_REFRESH_MARGIN_SECONDS:
                return self._token
            req = urllib.request.Request(self._url, headers={
                "Authorization": f"bearer {self._request_token}",
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=OIDC_TIMEOUT_SECONDS) as resp:
                token = json.load(resp)["value"]
            self._token = token
            self._exp = jwt_exp(token)
            return token


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "vendor-proxy"
    sys_version = ""

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, b'{"ok":true}')
        else:
            self._send_error(404, "only POST is proxied")

    def do_POST(self):
        start = time.monotonic()
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            # Chunked bodies aren't supported: every client this serves sends a length.
            self._send_error(411, "Content-Length required")
            return
        length = int(length)
        if length > MAX_BODY_BYTES:
            self._send_error(413, "request body too large")
            return
        body = self.rfile.read(length)

        try:
            oidc_token = self.server.tokens.get()
        except Exception as e:  # noqa: BLE001 - any failure here is a proxy problem
            log(f"couldn't get a GitHub OIDC token ({type(e).__name__})")
            self._send_error(502, "proxy couldn't get a GitHub OIDC token")
            return

        req = urllib.request.Request(self.server.upstream, data=body, method="POST", headers={
            "Content-Type": self.headers.get("Content-Type", "application/json"),
            "Accept": "application/json",
            "Authorization": f"Bearer {oidc_token}",
        })
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT_SECONDS) as resp:
                status, ctype, data = resp.status, resp.headers.get("Content-Type"), resp.read()
        except urllib.error.HTTPError as e:
            status, ctype, data = e.code, e.headers.get("Content-Type"), e.read()
        except (urllib.error.URLError, OSError) as e:
            log(f"couldn't reach the vendor ({type(e).__name__})")
            self._send_error(502, "proxy couldn't reach the vendor")
            return
        self._send(status, data, ctype)
        log(f"POST -> {status} in {time.monotonic() - start:.2f}s")

    def _send(self, status, data, ctype="application/json"):
        self.send_response_only(status)
        self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, status, message):
        self._send(status, json.dumps({"error": message}).encode())
        log(f"{self.command} -> {status} ({message})")

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler's signature
        # Requests are logged by do_POST/_send_error, without the request line's details.
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--upstream", required=True, help="the vendor endpoint, also the OIDC audience")
    parser.add_argument("--bind", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--ready-file", required=True, help="where to write this proxy's URL once listening")
    args = parser.parse_args()

    if not args.upstream.startswith("https://"):
        sys.exit("vendor-proxy: --upstream must be an https:// URL")
    request_url = sys.stdin.readline().strip()
    request_token = sys.stdin.readline().strip()
    if not request_url or not request_token:
        sys.exit("vendor-proxy: expected ACTIONS_ID_TOKEN_REQUEST_URL and _TOKEN on stdin "
                 "(does the job have `id-token: write`?)")

    server = http.server.ThreadingHTTPServer((args.bind, 0), Handler)
    server.daemon_threads = True
    server.upstream = args.upstream
    server.tokens = OidcTokenSource(request_url, request_token, args.upstream)
    del request_url, request_token

    host, port = server.server_address[:2]
    tmp = f"{args.ready_file}.tmp"
    with open(tmp, "w") as f:
        f.write(f"http://{host}:{port}\n")
    os.replace(tmp, args.ready_file)
    log(f"listening on {host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
