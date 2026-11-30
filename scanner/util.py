"""HTTP helpers: one checked fetch path for every scanner request (ingestion and evidence checks).
- robots.txt checked for every URL, including each redirect hop (RFC 9309 handling, conservative on errors).
- At most 1 request every 2 s per host; a per-host daily request budget, persisted across runs on the same day.
- A 403/429 stops that host for the rest of the day (persisted), for every later step.
- Hosts on the blocklist (X/Twitter, Instagram and their link shorteners/mirrors) are never requested.
No credentials are read here."""
import time, urllib.robotparser, urllib.parse, re, html, json, datetime as dt
from pathlib import Path
import requests

UA = "ContextPillScanner/0.1 (+https://github.com/agnostify/context-pill; takedown: see TAKEDOWN.md)"
MIN_GAP = 2.0                 # seconds between requests to the same host
HOST_DAILY_BUDGET = 30        # requests per host per day (1-3 feeds + <=20 page snapshots + evidence checks)
STOP_CODES = {403, 429}
MAX_REDIRECTS = 5
BLOCKED_DOMAINS = ("x.com", "twitter.com", "t.co", "instagram.com", "instagr.am", "fxtwitter.com", "vxtwitter.com",
                   "fixupx.com", "nitter.net", "threads.net")

_last, _robots = {}, {}
_run_limit = {}               # host -> request count ceiling for this run (set by a caller; empty for the daily drop)
_state = {"path": None, "date": None, "stopped": {}, "count": {}, "feeds": [], "pages": {}}


class Stop(Exception):
    """The host answered 403/429 (or is stopped/over budget today): no more requests to it today."""


def host_of(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")


def blocked(url):
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in BLOCKED_DOMAINS)


def init_state(work, date):
    """Load today's per-host stop list, request counts, fetched feeds and page-snapshot counts (WORK/state/hosts-<date>.json)."""
    p = Path(work) / "state" / f"hosts-{date}.json"; p.parent.mkdir(parents=True, exist_ok=True)
    d = json.loads(p.read_text()) if p.exists() else {}
    _state.update(path=p, date=date, stopped=d.get("stopped", {}), count=d.get("count", {}),
                  feeds=d.get("feeds", []), pages=d.get("pages", {}))


def _save():
    if _state["path"]:
        _state["path"].write_text(json.dumps({k: _state[k] for k in ("stopped", "count", "feeds", "pages")}, indent=1))


def feed_fetched_today(url):
    return url in _state.get("feeds", [])


def mark_feed_fetched(url):
    _state.setdefault("feeds", []).append(url); _save()


def page_count(host):
    return _state.get("pages", {}).get(host, 0)


def add_page(host):
    _state.setdefault("pages", {})[host] = page_count(host) + 1; _save()


def set_run_limit(host, ceiling):
    """Cap this host at `ceiling` requests counted today, checked before every request and redirect hop.
    None clears it. Never persisted, so other runs and HOST_DAILY_BUDGET are unaffected."""
    if ceiling is None:
        _run_limit.pop(host, None)
    else:
        _run_limit[host] = ceiling


def _over(host):
    n = _state["count"].get(host, 0)
    return n >= HOST_DAILY_BUDGET or (host in _run_limit and n >= _run_limit[host])


def host_count(host):
    """Requests made to this host today (all runs sharing today's state file)."""
    return _state["count"].get(host, 0)


def robots_cached(url):
    """True once this process has robots.txt for the URL's site, so the next get() to it costs exactly one request."""
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}" in _robots


def stopped_hosts():
    return dict(_state["stopped"])


def _stop(host, why):
    _state["stopped"][host] = why; _save()
    raise Stop(f"{why} from {host}")


def _robots_for(url):
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        allow_all = disallow_all = False
        try:
            r = _robots_request(base + "/robots.txt")
            if r is None:
                disallow_all = True       # redirected to a blocked/stopped/over-budget host, or too many hops
            elif r.status_code in (401, 403, 429) or r.status_code >= 500:
                disallow_all = True       # conservative: treat as "do not crawl" (stricter than RFC 9309 for 401/403)
            elif r.status_code >= 400:
                allow_all = True          # 404/410 etc.: no robots file
            else:
                rp.parse(r.text.splitlines())
        except requests.RequestException:
            disallow_all = True           # unreachable robots.txt: don't crawl
        if allow_all:
            rp.parse([])
        elif disallow_all:
            rp.parse(["User-agent: *", "Disallow: /"])
        _robots[base] = rp
    return _robots[base]


def _robots_request(url):
    """Fetch robots.txt following redirects by hand: every hop is blocklist-checked, rate-limited, counted against
    the host budget, and skipped if the host is stopped today. Returns None if any hop is not allowed."""
    for _ in range(MAX_REDIRECTS + 1):
        host = host_of(url)
        if blocked(url) or host in _state["stopped"] or _over(host):
            return None
        gap = time.time() - _last.get(host, 0)
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
        _last[host] = time.time()
        _state["count"][host] = _state["count"].get(host, 0) + 1; _save()
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15, allow_redirects=False)
        if r.status_code in STOP_CODES:
            _state["stopped"][host] = f"{r.status_code} on robots.txt"; _save()
            return r
        if r.is_redirect and r.headers.get("location"):
            url = urllib.parse.urljoin(url, r.headers["location"]); continue
        return r
    return None


def robots_ok(url):
    return _robots_for(url).can_fetch(UA, url)


def get(url, timeout=25, **kw):
    """The only way the scanner requests a page. Follows redirects manually so each hop is checked."""
    kw.pop("allow_redirects", None); kw.pop("check_robots", None)
    for _ in range(MAX_REDIRECTS + 1):
        if blocked(url):
            raise PermissionError(f"blocked host: {host_of(url)}")
        host = host_of(url)
        if host in _state["stopped"]:
            raise Stop(f"{host} stopped for today ({_state['stopped'][host]})")
        if _over(host):
            raise Stop(f"{host} over daily request budget" if host not in _run_limit else f"{host} over budget (run cap)")
        if not robots_ok(url):
            raise PermissionError(f"robots.txt disallows {url}")
        if host in _state["stopped"]:                     # re-check after the robots.txt request(s)
            raise Stop(f"{host} stopped for today ({_state['stopped'][host]})")
        if _over(host):
            raise Stop(f"{host} over daily request budget" if host not in _run_limit else f"{host} over budget (run cap)")
        gap = time.time() - _last.get(host, 0)
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
        _last[host] = time.time()
        _state["count"][host] = _state["count"].get(host, 0) + 1; _save()
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout, allow_redirects=False, **kw)
        if r.status_code in STOP_CODES:
            _stop(host, str(r.status_code))
        if r.is_redirect and r.headers.get("location"):
            url = urllib.parse.urljoin(url, r.headers["location"]); continue
        return r
    raise RuntimeError("too many redirects")


def url_alive(url):
    """Evidence check: does the cited page exist? Returns (ok, status). ok=None means inconclusive
    (robots disallow, host stopped/over budget, network error); only a definite HTTP 4xx/5xx counts as dead."""
    try:
        r = get(url, timeout=20)
        return r.status_code < 400, r.status_code
    except (Stop, PermissionError) as e:
        return None, str(e)
    except Exception as e:
        return None, type(e).__name__


UNKNOWN_SPEAKER = "\u00a7"      # a line no speaker label can match: it ends the current turn and credits nobody


def _heading_line(m):
    """One unknown-speaker line per heading, whatever line breaks or entities its text carries."""
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m[1])).split())
    return f"\n{UNKNOWN_SPEAKER} {html.escape(text, quote=False)}\n"


def _strip_comments(s):
    """Remove HTML comments in one pass, closing them where a browser does ("-->", "--!>", or "<!-->" and "<!--->"
    as empty comments). An unclosed comment runs to the end. Returns the text and whether any removed comment held
    markup ("<" or ">"), which means it may sit inside a tag or have hidden a speaker label."""
    out, pos, marker, spans_markup = [], 0, " ", False
    next_end = {"-->": -2, "--!>": -2}             # cached next position of each closer (-2: not searched yet)

    def find_end(closer, at):
        if next_end[closer] == -1 or (next_end[closer] >= at):
            return next_end[closer]
        next_end[closer] = s.find(closer, at)
        return next_end[closer]

    while (start := s.find("<!--", pos)) != -1:
        out.append(s[pos:start])
        body = start + 4
        if s.startswith(">", body) or s.startswith("->", body):
            out.append(marker)
            pos = s.index(">", body) + 1
            continue
        ends = [i for i in (find_end("-->", body), find_end("--!>", body)) if i != -1]
        end = min(ends) if ends else len(s)
        spans_markup = spans_markup or "<" in s[body:end] or ">" in s[body:end]
        if not ends:
            return "".join(out) + marker, spans_markup
        out.append(marker)
        pos = end + (3 if s.startswith("-->", end) else 4)
    return "".join(out) + s[pos:], spans_markup


def html_to_text(s, limit=20000, keep_lines=False, *, summary=False):
    # Comments go the way browsers drop them. One that held markup may have sat inside a tag and hidden a label,
    # so transcript mode then marks every line (below); other modes accept that rare crafted case.
    s, comment_spans_markup = _strip_comments(s)
    s = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header)[^>]*>.*?</\1>", " ", s)
    if keep_lines:
        tags = "br|p|div|li|h[1-6]|tr|blockquote|section|article|dt|dd"
        if not summary:
            tags += "|td|th|figcaption|hr|pre|table|ul|ol|dl"
            # A heading is never a speaker label (essays use name headings), so it becomes an unknown-speaker line.
            # Bounded patterns that never scan past the next heading tag, so a hostile page can't make this slow.
            s = re.sub(r"(?is)<h[1-6]\b[^<>]{0,500}>((?:(?!</?h[1-6]\b).){0,2000}?)</h[1-6]\s*>", _heading_line, s)
            s = re.sub(r"(?i)<h[1-6]\b[^<>]{0,500}>\s*", f"\n{UNKNOWN_SPEAKER} ", s)     # an unclosed heading
            # A caption is editorial text, never speech: it becomes an unknown-speaker line like a heading.
            s = re.sub(r"(?is)<figcaption\b[^<>]{0,500}>((?:(?!</?figcaption\b).){0,2000}?)</figcaption\s*>", _heading_line, s)
            # A paragraph whose first text is bold or emphasised may be an inline label ("<p><b>Sam Lee</b> words"): end the turn
            # first, so its words are credited to nobody. A whole-paragraph bold name still reads as that label.
            s = re.sub(r"(?i)(<(?:p|div|li|blockquote|dd|td|br|section|article)\b[^<>]{0,500}>)((?:\s|&nbsp;|&#160;|&#xa0;|"
                       r"<(?!/?(?:b|strong|em|i|u|mark)\b)[^<>]{0,500}>){0,20}<(?:b|strong|em|i|u|mark)\b)", rf"\1\n{UNKNOWN_SPEAKER}\n\2", s)
        else:
            tags += "|/b|/strong"   # summaries: a bold name also starts a line, so labelled summaries are detected
        s = re.sub(rf"(?i)</?(?:{tags})(?=[\s/>])[^<>]{{0,500}}>", "\n", s)
    s = re.sub(r"<[^<>]*>", " ", s)          # never spans a "<", so runs of unclosed tags stay fast
    broken = [("<" in line) for line in s.split("\n")] if keep_lines and not summary else None
    if broken is not None:
        # A raw "<" left here is broken markup (real text arrives escaped). Each source line is unescaped on its own,
        # so an encoded line break inside it inherits its mark. A comment that held markup may have hidden a speaker
        # label, so then no line on the page can be a label.
        parts = []
        for bad, line in zip(broken, s.split("\n")):
            for piece in html.unescape(line).splitlines() or [""]:
                parts.append(f"{UNKNOWN_SPEAKER} {piece}" if bad or comment_spans_markup else piece)
        s = "\n".join(parts)
    else:
        s = html.unescape(s)
    if keep_lines:
        s = "\n".join(re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in s.splitlines())
        return re.sub(r"\n{3,}", "\n\n", s).strip()[:limit]
    return re.sub(r"\s+", " ", s).strip()[:limit]
