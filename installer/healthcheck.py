#!/usr/bin/env python3
"""Bounded, credential-safe HTTP health check for the WinUpdate installer.

Environment (never command-line secrets):
  OCS_HEALTH_URL             http(s) URL to GET; userinfo/query secrets are refused/redacted
  OCS_HEALTH_TOKEN           Authorization: Token <token>
  OCS_HEALTH_TOKEN_FILE      alternative file containing the token
  OCS_HEALTH_ALLOW_UNAUTHENTICATED=1  explicit opt-out when no token is available
  OCS_HEALTH_TIMEOUT         TOTAL deadline seconds (default 60)
  OCS_HEALTH_INTERVAL        retry interval seconds (default 2)
  OCS_HEALTH_REQUEST_TIMEOUT per-request socket timeout (default 5)
  OCS_HEALTH_EXPECT          exact expected status (default any 2xx)

Redirects are never followed, so Authorization cannot leak cross-origin.
Output contains only status codes and a URL with query/fragment removed.
Exit codes: 0 healthy, 1 unhealthy/timeout, 2 usage error.
"""

import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


class HealthTimeout(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def env_int(name, default):
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"FAIL {name} must be an integer", file=sys.stderr)
        raise SystemExit(2)
    if value <= 0:
        print(f"FAIL {name} must be positive", file=sys.stderr)
        raise SystemExit(2)
    return value


def load_token():
    token = os.environ.get("OCS_HEALTH_TOKEN", "")
    token_file = os.environ.get("OCS_HEALTH_TOKEN_FILE", "")
    if token and token_file:
        print("FAIL set either OCS_HEALTH_TOKEN or OCS_HEALTH_TOKEN_FILE, not both", file=sys.stderr)
        raise SystemExit(2)
    if token_file:
        try:
            with open(token_file, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError as exc:
            print(f"FAIL cannot read OCS_HEALTH_TOKEN_FILE: {exc}", file=sys.stderr)
            raise SystemExit(2)
    return token


def parse_url(raw):
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        raise ValueError("invalid health URL")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("health URL must be absolute http(s)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("health URL contains embedded credentials")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    # Deliberately omit query and fragment: signed URLs must not enter logs.
    safe = urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    return raw, safe


def main():
    raw_url = os.environ.get("OCS_HEALTH_URL", "").strip()
    if not raw_url:
        print("FAIL OCS_HEALTH_URL is not set", file=sys.stderr)
        return 2
    try:
        url, safe_url = parse_url(raw_url)
    except ValueError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 2

    token = load_token()
    allow_unauthenticated = os.environ.get("OCS_HEALTH_ALLOW_UNAUTHENTICATED") == "1"
    if not token and not allow_unauthenticated:
        print(
            "FAIL health check requires OCS_HEALTH_TOKEN or OCS_HEALTH_TOKEN_FILE "
            "(or explicit OCS_HEALTH_ALLOW_UNAUTHENTICATED=1)",
            file=sys.stderr,
        )
        return 2
    mode = "authenticated" if token else "unauthenticated"
    timeout = env_int("OCS_HEALTH_TIMEOUT", 60)
    interval = env_int("OCS_HEALTH_INTERVAL", 2)
    request_timeout = env_int("OCS_HEALTH_REQUEST_TIMEOUT", 5)
    expect_raw = os.environ.get("OCS_HEALTH_EXPECT", "").strip()
    try:
        expect = int(expect_raw) if expect_raw else None
    except ValueError:
        print("FAIL OCS_HEALTH_EXPECT must be an integer", file=sys.stderr)
        return 2

    def alarm_handler(_signum, _frame):
        raise HealthTimeout()

    previous_handler = signal.signal(signal.SIGALRM, alarm_handler)
    if hasattr(signal, "setitimer"):
        signal.setitimer(signal.ITIMER_REAL, timeout)
    else:
        signal.alarm(timeout)
    opener = urllib.request.build_opener(NoRedirect())
    deadline = time.monotonic() + timeout
    attempt = 0
    last_problem = "no attempt made"
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt += 1
            headers = {"Authorization": f"Token {token}"} if token else {}
            request = urllib.request.Request(url, headers=headers, method="GET")
            status = None
            try:
                with opener.open(
                    request, timeout=max(0.1, min(request_timeout, remaining))
                ) as response:
                    status = response.status
                problem = None
            except urllib.error.HTTPError as exc:
                # Includes redirects: NoRedirect never forwards credentials.
                status = exc.code
                problem = None
            except (urllib.error.URLError, OSError) as exc:
                # Do not print exception text: it can contain a signed URL.
                status = None
                problem = f"connection failed ({type(exc).__name__})"

            if status is not None:
                healthy = status == expect if expect is not None else 200 <= status < 300
                if healthy:
                    print(f"OK HTTP {status} from {safe_url} ({mode}, attempt {attempt})")
                    return 0
                last_problem = f"HTTP {status}"
                if 400 <= status < 500 and status != 429:
                    break
            else:
                last_problem = problem
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
    except HealthTimeout:
        last_problem = "total deadline exceeded"
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)
        else:
            signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)

    print(
        f"FAIL health check of {safe_url} did not pass within {timeout}s "
        f"({attempt} attempt(s); {last_problem})",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
