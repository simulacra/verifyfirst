#!/usr/bin/env python3
"""traffic — who actually fetched verifyfirst.dev.

GA4 counts humans: it needs a JS runtime, and almost no agent fetch has one.
This reads Caddy's access log instead, which counts every request including
the ones GA is structurally blind to. Using only GA on a site written for
agents would be NS-004 in miniature — a plausible reading of the wrong thing.

Usage:
  traffic.py              last 7 days
  traffic.py --days 30
  traffic.py --paths      break down by URL instead of by client
"""
import argparse
import collections
import gzip
import json
import re
import time
from pathlib import Path

LOG_DIR = Path("/var/log/caddy")
LOG_GLOB = "verifyfirst.access.log*"

# Declared AI agents. Matched case-insensitively against the User-Agent.
AI_AGENTS = {
    "GPTBot": "OpenAI (training)",
    "OAI-SearchBot": "OpenAI (search)",
    "ChatGPT-User": "ChatGPT (user-initiated fetch)",
    "ClaudeBot": "Anthropic (training)",
    "Claude-User": "Claude (user-initiated fetch)",
    "Claude-SearchBot": "Anthropic (search)",
    "anthropic-ai": "Anthropic (legacy)",
    "PerplexityBot": "Perplexity",
    "Perplexity-User": "Perplexity (user-initiated)",
    "Google-Extended": "Google (AI training)",
    "GoogleOther": "Google (other)",
    "Applebot-Extended": "Apple (AI training)",
    "meta-externalagent": "Meta",
    "Bytespider": "ByteDance",
    "CCBot": "Common Crawl",
    "cohere-ai": "Cohere",
    "Amazonbot": "Amazon",
    "DuckAssistBot": "DuckDuckGo",
    "MistralAI-User": "Mistral",
}
# Generic automation: not identifiably an AI agent, but not a browser either.
TOOLING = ["curl", "wget", "python-requests", "httpx", "aiohttp", "node-fetch",
           "Go-http-client", "okhttp", "libwww-perl", "PostmanRuntime", "undici"]
SEARCH = ["Googlebot", "bingbot", "DuckDuckBot", "YandexBot", "Baiduspider",
          "Applebot", "facebookexternalhit", "Slackbot", "Twitterbot"]


# Paths that only exist on a marketing site. A client asking for these on a
# reference with nine pages is enumerating, not reading.
SCANNER_PATHS = {
    "/contact", "/contact-us", "/about", "/about-us", "/support", "/help",
    "/team", "/pricing", "/get-in-touch", "/reach-us", "/careers", "/blog",
    "/login", "/signup", "/admin", "/wp-admin", "/wp-login.php", "/.env",
    "/privacy", "/terms", "/services", "/products", "/faq",
}
# Credential and CMS probes come in hundreds of spellings (/.env.local,
# /api/.env, /.aws/credentials, /wp-admin/install.php?step=1). An exact-match
# set catches almost none of them, which is how a month of secret-hunting once
# showed up here as 73% browser traffic.
SCANNER_MARKERS = (
    "/.env", ".env", "/.git", "/.aws", "/.docker", "/.npmrc", "/.ssh",
    "credentials", "/wp-", "phpinfo", ".php", "/vendor/", "/cgi-bin",
    "/actuator", "/server-status", "/config.json", "/.ds_store",
)
# Our own monitors. Counted, then left out of every share, so the box polling
# its own front page does not read as an audience.
SELF = ["geosim-command"]


def is_probe(uri: str) -> bool:
    low = uri.split("?")[0].rstrip("/").lower()
    return low in SCANNER_PATHS or any(m in low for m in SCANNER_MARKERS)


def classify(ua: str) -> tuple[str, str]:
    """Return (bucket, label). Order matters: declared AI agents win over the
    generic tooling strings that some of them also contain."""
    low = ua.lower()
    for token in SELF:
        if token.lower() in low:
            return "self", token
    for token, label in AI_AGENTS.items():
        if token.lower() in low:
            return "ai", label
    for token in SEARCH:
        if token.lower() in low:
            return "search", token
    for token in TOOLING:
        if token.lower() in low:
            return "tooling", token
    if "mozilla" in low or "safari" in low:
        return "browser", "browser"
    if not ua or ua == "-":
        return "unknown", "(no user-agent)"
    return "unknown", ua[:48]


def real_client_ip(req: dict) -> str:
    """The address that actually made the request.

    Behind a proxy, Caddy's client_ip is the edge that connected, so counting
    it would show a handful of Cloudflare addresses making every request and
    the scanner detection would never fire. Cloudflare sets CF-Connecting-IP,
    and Caddy already records it — no server configuration needed.

    This is only safe because the log is written by our own origin: a forged
    CF-Connecting-IP from a direct connection would be recorded too. Requests
    that did not arrive through Cloudflare are identified by the absence of
    Cf-Ray, and fall back to the connection address.
    """
    h = req.get("headers", {})
    via_cloudflare = bool(h.get("Cf-Ray") or h.get("CF-Ray"))
    if via_cloudflare:
        cf = h.get("Cf-Connecting-Ip") or h.get("CF-Connecting-IP")
        if cf:
            return cf[0]
    return req.get("client_ip", "?")


def read_lines(days: int):
    cutoff = time.time() - days * 86400
    files = sorted(LOG_DIR.glob(LOG_GLOB))
    if not files:
        raise SystemExit(f"no log yet at {LOG_DIR}/{LOG_GLOB} — has the site had traffic?")
    for f in files:
        opener = gzip.open if f.suffix == ".gz" else open
        try:
            with opener(f, "rt", errors="replace") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("ts", 0) < cutoff:
                        continue
                    yield r
        except PermissionError:
            raise SystemExit(f"cannot read {f} — run with sudo, or add yourself to the "
                             f"group that owns it")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--paths", action="store_true")
    a = ap.parse_args()

    # A user-agent is a claim the client makes about itself, not evidence.
    # Anything spoofing a browser lands in the browser bucket, so track what
    # each client asked for, then move the ones that probe for pages this site
    # has never had into their own bucket before anything is counted.
    rows = []
    per_ip_scanner = collections.Counter()
    referrers = collections.Counter()
    via_cf = 0
    for r in read_lines(a.days):
        req = r.get("request", {})
        h = req.get("headers", {})
        ua = (h.get("User-Agent") or ["-"])[0]
        uri = req.get("uri", "-")
        client = real_client_ip(req)
        if is_probe(uri):
            per_ip_scanner[client] += 1
        referer = (h.get("Referer") or [""])[0]
        if referer and "verifyfirst.dev" not in referer:
            referrers[referer.split("?")[0][:60]] += 1
        if h.get("Cf-Ray"):
            via_cf += 1
        rows.append((client, *classify(ua), uri, r.get("status", 0)))

    scanners = {ip for ip, n in per_ip_scanner.items() if n >= 3}
    buckets = collections.Counter()
    labels = collections.Counter()
    paths = collections.Counter()
    ai_paths = collections.Counter()
    status = collections.Counter()
    for client, bucket, label, uri, code in rows:
        # Declared crawlers keep their bucket, but a probe path is a probe
        # whoever asks for it, and never counts as reading.
        if bucket == "self" or is_probe(uri) or (
                client in scanners and bucket not in ("ai", "search")):
            if bucket != "self":
                bucket, label = "scanner", bucket
        buckets[bucket] += 1
        labels[(bucket, label)] += 1
        if bucket in ("scanner", "self"):
            continue
        paths[uri] += 1
        status[code] += 1
        if bucket == "ai":
            ai_paths[uri] += 1

    total = len(rows)
    if not total:
        print(f"no requests in the last {a.days} days")
        return
    audience = total - buckets["scanner"] - buckets["self"]

    print(f"verifyfirst.dev — last {a.days} days — {total:,} requests, "
          f"{audience:,} after scanners and our own monitors\n")
    for b in ["ai", "tooling", "search", "browser", "unknown"]:
        if buckets[b]:
            print(f"  {b:<9} {buckets[b]:>7,}  {buckets[b]/audience*100:5.1f}%")
    print(f"  {'scanner':<9} {buckets['scanner']:>7,}  excluded "
          f"({len(scanners)} clients probing for secrets and CMS paths)")
    if buckets["self"]:
        print(f"  {'self':<9} {buckets['self']:>7,}  excluded (our own monitors)")

    if a.paths:
        print("\ntop paths (scanners and monitors excluded)")
        for u, n in paths.most_common(20):
            print(f"  {n:>6,}  {u}")
        print("\ntop paths — AI agents only")
        for u, n in ai_paths.most_common(20):
            print(f"  {n:>6,}  {u}")
    else:
        print("\nAI agents")
        ai = [(n, l) for (b, l), n in labels.items() if b == "ai"]
        if not ai:
            print("  none yet")
        for n, l in sorted(ai, reverse=True):
            print(f"  {n:>6,}  {l}")
        print("\nother clients")
        other = [(n, f"{b}/{l}") for (b, l), n in labels.items()
                 if b not in ("ai", "scanner", "self")]
        for n, l in sorted(other, reverse=True)[:12]:
            print(f"  {n:>6,}  {l}")

    if via_cf:
        print(f"\n  {via_cf:,} of {total:,} requests arrived through Cloudflare; "
              f"client addresses for those come from CF-Connecting-IP")

    if referrers:
        print("\nreferrers (real discovery)")
        for u, n in referrers.most_common(8):
            print(f"  {n:>6,}  {u}")

    bad = {k: v for k, v in status.items() if k >= 400}
    if bad:
        print("\nerrors (scanners and monitors excluded)")
        for k, v in sorted(bad.items()):
            print(f"  {k}: {v:,}")


if __name__ == "__main__":
    main()
