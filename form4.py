#!/usr/bin/env python3
"""
Weekly insider-purchase clusters from SEC Form 4 filings.

Reads EDGAR's daily form index, opens each Form 4, keeps open-market
purchases (transaction code P), groups them by issuer over a rolling window
(14 days by default) and flags issuers where two or more insiders bought.
Clusters are joined with market cap and the date of the last results filing.

    python form4.py              collect new index days, write, regenerate
    python form4.py --dry-run    collect and print, write nothing
    python form4.py --selftest   offline, against fixtures, no network

Outputs (all regenerated or appended every run):
    data/insider-purchases.csv   every code-P purchase seen, one row per transaction
    data/insider-clusters.csv    the current window's clusters
    data/insider-block.md        paste-ready table for the brief
    data/form4-state.json        the last EDGAR index day processed

Design rules:
  - PUBLIC DATA ONLY. Insider filings are public. Never add positions,
    holdings or account values to this repo.
  - SEC fair access: every request to sec.gov carries a User-Agent with the
    operator's contact details. It comes ONLY from the SEC_USER_AGENT
    environment variable (a GitHub Secret). There is no default: without it
    the script stops before making a single request. It is never printed.
  - At most 8 requests a second to SEC (its limit is 10).
  - Idempotent: purchases are keyed by accession number and line, and an
    index day is processed once. A rerun the same day adds nothing.
  - Form 4/A amendments are skipped (they restate earlier filings), and
    joint filers count as one insider: the first reporting owner listed.
  - v1.2 checks every purchase it records: the footnotes the transaction
    points to and the filing's remarks are read for distributions, gifts,
    private placements, purchases from the issuer, offerings and plan
    purchases (ESPP, 401(k), dividend reinvestment); a security title that
    is not common stock is flagged; the same trade filed again (same day,
    shares and price, another filing) is flagged. Flags never drop a row:
    every buy stays in the totals, and new columns give the clean view.
  - v1.2 optional private watch list: WATCH_LIST (a GitHub Secret, one
    ticker or company name per line). Matching clusters get watch = yes.
    The list is never stored in the repo or printed; only a match shows.
  - v1.2.1: a day without an index is passed only once a later day's index
    exists; a weekday passed this way is logged and named in the block. With
    nothing newer the walk stops there, however old the day is, and the next
    run asks again. Any early stop is named in the block too.
  - v1.2.2: two scheduled starts, because SEC can publish Friday's index
    after the first. Both use --if-new: a run with nothing to add (no new
    index day, no new purchase, no stop the block does not name already)
    leaves every file alone. A run started by hand always writes.
"""

import argparse
import csv
import html
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:          # the self-test does not need it
    requests = None

ROOT = Path(__file__).parent
DATA = ROOT / "data"
PURCHASES = DATA / "insider-purchases.csv"
CLUSTERS = DATA / "insider-clusters.csv"
BLOCK = DATA / "insider-block.md"
STATE = DATA / "form4-state.json"

WINDOW_DAYS = 14
MIN_INSIDERS = 2
FIRST_RUN_DAYS = 14          # how far back the very first run reaches
TIMEOUT = 30
MIN_INTERVAL = 0.125         # seconds between SEC requests -> 8 per second
YAHOO_UA = {"User-Agent": "brief-dataengine/2.1 (+github actions)"}

BKK = timezone(timedelta(hours=7), "Asia/Bangkok")

PURCHASE_FIELDS = [
    "accession", "line", "filed", "issuer_cik", "issuer_name", "ticker",
    "owner_cik", "owner_name", "role", "txn_date", "shares", "price",
    "value", "direct",
    # v1.2, appended at the end so older files and readers keep working
    "security", "flags",
]
CLUSTER_FIELDS = [
    "issuer_cik", "issuer_name", "ticker", "insiders", "purchases",
    "shares", "value", "first_buy", "last_buy", "roles", "market_cap",
    "last_results", "last_results_form",
    # v1.2, appended at the end
    "clean_insiders", "flagged_buys", "unchecked_buys", "flags", "watch",
]
RESULTS_FORMS = ("10-Q", "10-K", "20-F", "40-F")

# v1.2: what a footnote or remark can say that makes a code-P "purchase" not
# an open-market buy. Output order follows this list.
FLAG_PATTERNS = [
    ("distribution", r"\bdistribut(?:ion|ions|ed)\b|\bin[- ]kind\b|\bpro[- ]rata\b"),
    ("gift or transfer", r"\bgift(?:s|ed)?\b|\btransfer(?:red)? (?:from|by)\b"
                         r"|\bprivate(?:ly)? (?:transfer|transaction|sale)\b"),
    ("private placement", r"\bprivate(?:ly)?[- ](?:placement|negotiated|offering)\b"
                          r"|\bsubscription agreement\b|\bsecurities purchase agreement\b"),
    ("from the issuer", r"\b(?:directly )?from the (?:issuer|company)\b"),
    ("offering", r"\binitial public offering\b|\bIPO\b|\bdirected share program\b"
                 r"|\b(?:public|underwritten|registered direct|rights|follow-on|secondary) offering\b"),
    ("plan purchase", r"\bemployee stock purchase plan\b|\bESPP\b|\b401\(k\)"
                      r"|\bdividend reinvestment\b|\bDRIP\b|\bdeferred compensation\b"),
]
_FLAG_RES = [(label, re.compile(rx, re.I)) for label, rx in FLAG_PATTERNS]
# A title without "common" or "ordinary" that names one of these is not common stock.
NOT_COMMON = re.compile(r"\bpreferred\b|\bpfd\b|\bnotes?\b|\bdebentures?\b|\bwarrants?\b"
                        r"|\bunits?\b|\brights?\b", re.I)
REPEAT_FLAG = "possible repeat report"
NAME_SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd",
                 "limited", "plc", "llc", "lp", "sa", "ag", "nv", "se", "holdings",
                 "holding", "group", "the"}


class SecRefused(RuntimeError):
    """SEC answered 403 to the very first request: the User-Agent is missing
    or not accepted. Fatal - nothing is written."""


class SecThrottled(RuntimeError):
    """SEC answered 403 after earlier requests succeeded: its rate limit,
    which is per IP and shared with other users of the runner's address.
    Not fatal - the run saves what it finished and the next run continues."""


def _is_missing_file(url, resp):
    """True for S3's own 403 on an /Archives/ path: an XML error with
    <Code>AccessDenied</Code> or <Code>NoSuchKey</Code>. SEC's User-Agent
    refusal and its rate-limit page are HTML and do not match."""
    body = (getattr(resp, "text", "") or "")[:2000]
    return ("/Archives/" in url
            and re.search(r"<Code>\s*(AccessDenied|NoSuchKey)\s*</Code>", body) is not None)


def _refusal_excerpt(resp, ua, limit=400):
    """The start of SEC's 403 page as plain text, so the log shows why SEC
    refused (e.g. "Undeclared Automated Tool" vs an address block). The
    User-Agent (the secret) is blanked out if SEC echoes it."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", getattr(resp, "text", "") or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    if ua:
        text = text.replace(ua, "[User-Agent]")
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "[e-mail]", text)
    text = " ".join(text.split())[:limit]
    return f"\nSEC's reply: {text}" if text else "\nSEC's reply was empty."


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class SecClient:
    """Every sec.gov request goes through here: one User-Agent, one rate."""

    def __init__(self, user_agent, http=None, sleep=time.sleep, clock=time.monotonic):
        ua = (user_agent or "").strip()
        if "@" not in ua or len(ua) < 6:
            raise SystemExit(
                "SEC_USER_AGENT is not set (or has no contact e-mail). SEC's "
                "fair-access policy requires one. Add it as a repository secret: "
                "Settings -> Secrets and variables -> Actions -> SEC_USER_AGENT, "
                'for example "Weekly-Brief name@example.com". No request was made.')
        self.headers = {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}
        # One kept-alive connection. v1.0 opened a new TLS connection per
        # request, which made a 14-day first run slower than the job timeout.
        self.http = http or requests.Session()
        self.sleep, self.clock = sleep, clock
        self._last = None
        self.calls = 0
        self.answered = 0          # requests SEC answered with anything but 403

    def get(self, url):
        """Returns (status, text). 404 is a normal answer; 403 is fatal."""
        for attempt in range(3):
            if self._last is not None:
                wait = MIN_INTERVAL - (self.clock() - self._last)
                if wait > 0:
                    self.sleep(wait)
            self._last = self.clock()
            self.calls += 1
            r = self.http.get(url, headers=self.headers, timeout=TIMEOUT)
            if r.status_code == 403 and _is_missing_file(url, r):
                # SEC's archive sits on S3, which answers a file that does not
                # exist (a weekend's daily index) with an S3 "AccessDenied" 403
                # instead of 404. That is a normal "not there" answer.
                self.answered += 1
                return 404, r.text
            if r.status_code == 403:
                if self.answered == 0:
                    raise SecRefused(
                        "SEC returned 403 to the first request. The SEC_USER_AGENT "
                        "secret is missing or not accepted. Nothing was written."
                        + _refusal_excerpt(r, self.headers["User-Agent"]))
                raise SecThrottled("SEC returned 403 mid-run (rate limit)")
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                self.sleep(2 + 3 * attempt)
                continue
            self.answered += 1
            return r.status_code, r.text
        self.answered += 1
        return r.status_code, r.text


# ---------------------------------------------------------------------------
# EDGAR parsing
# ---------------------------------------------------------------------------
_IDX_LINE = re.compile(r"^(.*?)\s{2,}(.*?)\s+(\d{1,10})\s+(\d{8})\s+(edgar/\S+)\s*$")


def index_url(day):
    q = (day.month - 1) // 3 + 1
    return (f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{q}/"
            f"form.{day.strftime('%Y%m%d')}.idx")


def parse_form_index(text):
    """Form 4 entries from a daily form.idx, one per filing. A filing is
    listed once for the issuer and once for each reporting owner, each time
    under that filer's own folder (edgar/data/<cik>/<accession>.txt), so the
    paths differ and only the accession number identifies the filing."""
    out, seen, body = [], set(), False
    for line in text.splitlines():
        if not body:
            body = line.startswith("-----")
            continue
        m = _IDX_LINE.match(line)
        if not m or m.group(1).strip() != "4":
            continue
        path = m.group(5)
        accession = path.rsplit("/", 1)[-1].replace(".txt", "")
        if accession in seen:
            continue
        seen.add(accession)
        d = m.group(4)
        out.append({"path": path, "filed": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                    "accession": accession})
    return out


def _strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _val(node, path):
    """Text at path, looking through a <value> wrapper if there is one."""
    if node is None:
        return ""
    el = node.find(path)
    if el is None:
        return ""
    inner = el.find("value")
    text = inner.text if inner is not None else el.text
    return (text or "").strip()


def _flag(node, path):
    return _val(node, path).lower() in ("1", "true")


def _num(text):
    try:
        return float(text.replace(",", ""))
    except (AttributeError, ValueError):
        return None


def classify(texts, security):
    """v1.2: flag categories for one purchase, in FLAG_PATTERNS order, or
    "none" when nothing is found (checked and clean)."""
    blob = " ".join(t for t in texts if t)
    cats = [label for label, rx in _FLAG_RES if rx.search(blob)]
    title = security or ""
    if title and not re.search(r"common|ordinary", title, re.I) and NOT_COMMON.search(title):
        cats.append("not common stock")
    return "; ".join(cats) if cats else "none"


def _text(node):
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def parse_form4(text, accession, filed):
    """Code-P open-market purchases in one Form 4 submission (.txt with an
    embedded <XML> ownership document). Returns a list of purchase rows."""
    m = re.search(r"<XML>(.*?)</XML>", text, re.S | re.I)
    xml = (m.group(1) if m else text).strip()
    try:
        root = _strip_ns(ET.fromstring(xml))
    except ET.ParseError:
        return []
    if _val(root, "documentType") != "4":
        return []
    issuer = root.find("issuer")
    owner = root.find("reportingOwner")          # first listed = the insider
    if issuer is None or owner is None:
        return []
    rel = owner.find("reportingOwnerRelationship")
    roles = []
    if _flag(rel, "isDirector"):
        roles.append("Director")
    if _flag(rel, "isOfficer"):
        title = _val(rel, "officerTitle")
        roles.append(f"Officer ({title})" if title else "Officer")
    if _flag(rel, "isTenPercentOwner"):
        roles.append("10% owner")
    if _flag(rel, "isOther"):
        roles.append("Other")
    base = {
        "accession": accession, "filed": filed,
        "issuer_cik": _val(issuer, "issuerCik").lstrip("0"),
        "issuer_name": _val(issuer, "issuerName"),
        "ticker": _val(issuer, "issuerTradingSymbol").upper(),
        "owner_cik": _val(owner, "reportingOwnerId/rptOwnerCik").lstrip("0"),
        "owner_name": _val(owner, "reportingOwnerId/rptOwnerName"),
        "role": "; ".join(roles),
    }
    rows = []
    table = root.find("nonDerivativeTable")
    if table is None:
        return rows
    notes = {}                                    # v1.2: footnote id -> text
    fns = root.find("footnotes")
    if fns is not None:
        for fn in fns.findall("footnote"):
            notes[fn.get("id")] = _text(fn)
    remarks = _text(root.find("remarks"))
    for i, t in enumerate(table.findall("nonDerivativeTransaction"), start=1):
        if _val(t, "transactionCoding/transactionCode") != "P":
            continue
        if _val(t, "transactionAmounts/transactionAcquiredDisposedCode") != "A":
            continue
        shares = _num(_val(t, "transactionAmounts/transactionShares"))
        price = _num(_val(t, "transactionAmounts/transactionPricePerShare"))
        if not shares or not price:
            continue                              # no price = not a market trade
        refs = dict.fromkeys(f.get("id") for f in t.iter("footnoteId"))
        security = _val(t, "securityTitle")
        rows.append({**base, "line": i,
                     "txn_date": _val(t, "transactionDate")[:10],
                     "shares": shares, "price": price,
                     "value": round(shares * price, 2),
                     "direct": _val(t, "ownershipNature/directOrIndirectOwnership"),
                     "security": security,
                     "flags": classify([notes.get(x, "") for x in refs] + [remarks], security)})
    return rows


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def merge_purchases(existing, new):
    """Union keyed by (accession, line). Existing rows are never changed, and
    a transaction seen twice in one run is added once."""
    keys = {(r["accession"], str(r["line"])) for r in existing}
    added = []
    for r in new:
        k = (r["accession"], str(r["line"]))
        if k not in keys:
            keys.add(k)
            added.append(r)
    merged = existing + added
    merged.sort(key=lambda r: (r["txn_date"], r["accession"], int(r["line"])))
    return merged, added


# ---------------------------------------------------------------------------
# Clusters
# ---------------------------------------------------------------------------
def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _row_flags(r):
    f = (r.get("flags") or "").strip()
    return [] if f in ("", "none") else [x.strip() for x in f.split(";") if x.strip()]


def check_rows(rows):
    """v1.2: the clean view of one issuer's buys in the window. A buy is
    flagged if its own checks found something, or if the same trade (day,
    shares, price) already came in another filing. Buys recorded before
    v1.2 (flags blank) were never checked: counted, not judged."""
    seen, repeats = {}, set()
    for r in sorted(rows, key=lambda r: (r.get("filed") or "", r["accession"], int(r["line"]))):
        k = (r["txn_date"], round(_f(r["shares"]), 4), round(_f(r["price"]), 6))
        if k in seen and seen[k] != r["accession"]:
            repeats.add((r["accession"], str(r["line"])))
        else:
            seen.setdefault(k, r["accession"])
    cats, flagged, clean = [], 0, set()
    for r in rows:
        own = _row_flags(r)
        rep = (r["accession"], str(r["line"])) in repeats
        for x in own + ([REPEAT_FLAG] if rep else []):
            if x not in cats:
                cats.append(x)
        if own or rep:
            flagged += 1
        else:
            clean.add(r["owner_cik"])
    return {"clean_insiders": len(clean), "flagged_buys": flagged,
            "unchecked_buys": sum(1 for r in rows if not (r.get("flags") or "").strip()),
            "flags": "; ".join(cats), "watch": ""}


def find_clusters(purchases, as_of, days=WINDOW_DAYS, min_insiders=MIN_INSIDERS):
    start = (as_of - timedelta(days=days - 1)).isoformat()
    end = as_of.isoformat()
    by_issuer = {}
    for r in purchases:
        if not (start <= r["txn_date"] <= end):
            continue
        by_issuer.setdefault(r["issuer_cik"], []).append(r)
    out = []
    for cik, rows in by_issuer.items():
        owners = {r["owner_cik"] for r in rows}
        if len(owners) < min_insiders:
            continue
        roles = sorted({r["role"] or "n/a" for r in rows})
        out.append({
            "issuer_cik": cik,
            "issuer_name": rows[-1]["issuer_name"],
            "ticker": rows[-1]["ticker"],
            "insiders": len(owners),
            "purchases": len(rows),
            "shares": round(sum(_f(r["shares"]) for r in rows), 2),
            "value": round(sum(_f(r["value"]) for r in rows), 2),
            "first_buy": min(r["txn_date"] for r in rows),
            "last_buy": max(r["txn_date"] for r in rows),
            "roles": " / ".join(roles),
            "market_cap": "", "last_results": "", "last_results_form": "",
            **check_rows(rows),
        })
    out.sort(key=lambda c: (-c["insiders"], -c["value"]))
    return out


def norm_name(s):
    words = re.findall(r"[a-z0-9]+", (s or "").lower().replace("&", " and "))
    return " ".join(w for w in words if w not in NAME_SUFFIXES)


def load_watch_list(raw):
    """v1.2: the private watch list from the WATCH_LIST secret: one ticker or
    company name per line (commas and semicolons also separate). Returns
    (tickers, names). Never printed, never written."""
    tickers, names = set(), set()
    for e in re.split(r"[\n,;]+", raw or ""):
        e = e.strip()
        if not e:
            continue
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{0,6}", e):
            tickers.add(e.upper())
        n = norm_name(e)
        if n:
            names.add(n)
    return tickers, names


def mark_watch(clusters, watch):
    """Exact ticker or exact normalized name: "Acme Corp" matches "ACME, INC.",
    not "Acme Industries"."""
    tickers, names = watch
    for c in clusters:
        hit = ((c.get("ticker") or "").upper() in tickers
               or norm_name(c.get("issuer_name")) in names)
        c["watch"] = "yes" if hit else ""
    return clusters


def enrich(cluster, sec, http=None):
    """Market cap = Yahoo price x shares outstanding (SEC company facts);
    last results = newest 10-Q/10-K/20-F/40-F in SEC submissions. Blank
    when a source does not answer - a blank is a fact, a guess is not."""
    cik10 = cluster["issuer_cik"].zfill(10)
    shares = None
    try:
        st, text = sec.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json")
        if st == 200:
            facts = json.loads(text)["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
            shares = max(facts, key=lambda x: x.get("end", ""))["val"]
    except (KeyError, ValueError, TypeError):
        shares = None
    try:
        st, text = sec.get(f"https://data.sec.gov/submissions/CIK{cik10}.json")
        if st == 200:
            rec = json.loads(text)["filings"]["recent"]
            for form, day in zip(rec["form"], rec["filingDate"]):
                if form in RESULTS_FORMS:
                    cluster["last_results"], cluster["last_results_form"] = day, form
                    break
    except (KeyError, ValueError, TypeError):
        pass
    price = None
    if cluster["ticker"]:
        try:
            sym = cluster["ticker"].replace(".", "-")
            r = (http or requests).get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                params={"range": "5d", "interval": "1d"}, headers=YAHOO_UA, timeout=TIMEOUT)
            if r.status_code == 200:
                price = float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
        except Exception:
            price = None
    # Foreign issuers (20-F/40-F) usually trade in the US as ADRs: the Yahoo
    # price is per ADR, the share count is ordinary shares, and the product
    # can be off by the ADR ratio (Pampa showed $88bn). Blank beats wrong.
    foreign = cluster.get("last_results_form") in ("20-F", "40-F")
    if shares and price and not foreign:
        cluster["market_cap"] = round(shares * price)
    return cluster


def _money(v):
    x = _f(v)
    if not x:
        return "n/a"
    if x >= 1e9:
        return f"${x/1e9:,.2f}bn"
    if x >= 1e6:
        return f"${x/1e6:,.1f}m"
    return f"${x:,.0f}"


def _cell(v):
    """Table cell text: a "|" would split the Markdown row into extra columns."""
    return str(v).replace("|", "/").replace("\n", " ").strip()


def render_checks(clusters):
    """v1.2: one line on all clusters, plus a table of the clusters whose buys
    carry a flag or whose issuer is on the private watch list."""
    if not clusters or "flags" not in clusters[0]:
        return []
    n = len(clusters)
    n_flag = sum(1 for c in clusters if c.get("flags"))
    n_watch = sum(1 for c in clusters if c.get("watch"))
    n_old = sum(1 for c in clusters if _f(c.get("unchecked_buys")))
    line = (f"**Checks (v1.2):** {n} cluster{'' if n == 1 else 's'}; {n_flag} with flagged buys; "
            f"{n_watch} on the private watch list")
    if n_old:
        line += f"; {n_old} with buys recorded before v1.2 (not checked)"
    out = [line + ".", ""]
    rows = [c for c in clusters if c.get("flags") or c.get("watch")]
    if rows:
        out += ["| Issuer | Clean insiders | Flagged buys | Flags | Watch list |",
                "|---|---|---|---|---|"]
        for c in rows:
            name = f"{c['issuer_name']} ({c['ticker']})" if c["ticker"] else c["issuer_name"]
            cells = [name, f"{c['clean_insiders']} of {c['insiders']}",
                     f"{c['flagged_buys']} of {c['purchases']}",
                     c.get("flags") or "-", "yes" if c.get("watch") else "-"]
            out.append("| " + " | ".join(_cell(x) for x in cells) + " |")
        out.append("")
    return out


def render_block(clusters, as_of, days=WINDOW_DAYS, scanned=None, stopped=None, skipped=None):
    start = as_of - timedelta(days=days - 1)
    out = [
        "<!-- generated by form4.py - do not hand-edit -->",
        f"### Insider purchase clusters - {start.isoformat()} to {as_of.isoformat()}",
        "",
        f"Issuers where **{MIN_INSIDERS} or more insiders** bought in the open "
        f"market (Form 4 code P) within {days} days.",
        "",
    ]
    if not clusters:
        out += ["*No clusters in this window.*", ""]
    else:
        out += ["| Issuer | Insiders | Buys | Value | Market cap | Last results | Roles |",
                "|---|---|---|---|---|---|---|"]
        for c in clusters:
            name = f"{c['issuer_name']} ({c['ticker']})" if c["ticker"] else c["issuer_name"]
            res = (f"{c['last_results']} {c['last_results_form']}"
                   if c["last_results"] else "n/a")
            cells = [name, c["insiders"], c["purchases"], _money(c["value"]),
                     _money(c["market_cap"]), res, c["roles"]]
            out.append("| " + " | ".join(_cell(x) for x in cells) + " |")
        out.append("")
        out += render_checks(clusters)
    note = f"{scanned} Form 4 filings read this run. " if scanned is not None else ""
    if stopped:
        out.append(f"*Catching up: {stopped}. Filings are complete through "
                   f"{as_of.isoformat()}; the next run continues.*")
        out.append("")
    if skipped:
        out.append(f"*No SEC index for {', '.join(skipped)}, although a later day has one: "
                   f"a US holiday, or a gap at SEC to check. Nothing was read for "
                   f"{'that day' if len(skipped) == 1 else 'those days'}.*")
        out.append("")
    out.append(f"*{note}Code P only; 4/A amendments skipped; joint filers count once. "
               f"A cluster is a lead for the terminal's insider-first rule, not a signal by itself.*")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
def days_to_process(state, today):
    last = state.get("last_index_day")
    start = (date.fromisoformat(last) + timedelta(days=1)) if last else today - timedelta(days=FIRST_RUN_DAYS)
    d, out = start, []
    while d <= today:
        out.append(d)
        d += timedelta(days=1)
    return out


def collect(sec, state, today, log=print, budget_s=None, clock=time.monotonic, skipped=None):
    """Walk index days in order. SEC publishes one index per business day, at
    night. v1.2.1: a day without an index is passed only once a later day's
    index exists; it was a weekend, a US holiday or a gap at SEC. With nothing
    newer the walk stops there, however old the day is, and the next run asks
    again. Until v1.2 any missing day more than two days old was taken for a
    holiday: the run of 2026-12-12, when SEC had no index for the 7th to the
    10th, passed the 7th to the 9th unread. Weekdays passed without an index
    are logged and appended to `skipped`, when the caller gives a list.

    v1.1: the walk also stops at a day boundary when the time budget is spent,
    or mid-day when SEC throttles. Only COMPLETE days advance the state, so
    an interrupted day is read again next run; purchases are keyed by
    accession, so reading it twice adds nothing twice. Returns
    (rows, last_done, scanned, stopped) - stopped is None or the reason."""
    new_rows, last_done, scanned, stopped = [], state.get("last_index_day"), 0, None
    days, answers = days_to_process(state, today), {}

    def index(d):
        """(status, text) of one daily index, requested at most once a run."""
        if d not in answers:
            answers[d] = sec.get(index_url(d))
        return answers[d]

    t0 = clock()
    for i, day in enumerate(days):
        if budget_s is not None and clock() - t0 > budget_s:
            stopped = f"time budget reached before {day}"
            log(f"  - {stopped}; the next run continues from here")
            break
        newer = None
        try:
            st, text = index(day)
            if st == 404:                         # is there any later index?
                newer = next((d for d in days[i + 1:] if index(d)[0] == 200), None)
        except SecThrottled:
            stopped = f"SEC rate limit at {day}"
            log(f"  ! {stopped}; saved what was finished")
            break
        if st == 404 and newer is None:
            due = next((d for d in days[i:] if d.weekday() < 5), None)
            log(f"  - {due or day}: index not published yet; stopping here")
            if due:                               # only a weekend left: up to date
                stopped = f"SEC has no index for {due} yet"
            break
        if st == 404:
            if day.weekday() < 5:
                log(f"  - {day}: no index, but {newer} has one; passed "
                    f"(a US holiday, or a gap at SEC)")
                if skipped is not None:
                    skipped.append(day.isoformat())
            last_done = day.isoformat()
            continue
        if st != 200:
            stopped = f"SEC answered {st} for the index of {day}"
            log(f"  ! {day}: index answered {st}; stopping here")
            break
        entries = parse_form_index(text)
        try:
            for e in entries:
                st2, doc = sec.get("https://www.sec.gov/Archives/" + e["path"])
                if st2 == 200:
                    new_rows += parse_form4(doc, e["accession"], e["filed"])
                    scanned += 1
        except SecThrottled:
            stopped = f"SEC rate limit during {day}"
            log(f"  ! {stopped}; this day is read again next run")
            break
        log(f"  - {day}: {len(entries)} Form 4 filings")
        last_done = day.isoformat()
    return new_rows, last_done, scanned, stopped


def main(argv=None, sec=None, today=None):
    """One run. sec and today are passed in by the self-test only."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--if-new", action="store_true",
                    help="leave the files alone when this run has nothing to add")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    sec = sec or SecClient(os.environ.get("SEC_USER_AGENT"))
    today = today or datetime.now(timezone.utc).date()
    state = read_state()
    budget_min = float(os.environ.get("FORM4_BUDGET_MIN") or 40)
    skipped = []
    try:
        new_rows, last_done, scanned, stopped = collect(sec, state, today, budget_s=budget_min * 60,
                                                        skipped=skipped)
    except SecRefused as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    existing = read_csv(PURCHASES)
    merged, added = merge_purchases(existing, new_rows)
    on_record = BLOCK.read_text(encoding="utf-8") if BLOCK.exists() else ""
    if (args.if_new and last_done == state.get("last_index_day") and not added
            and (stopped is None or stopped in on_record)):
        print(f"Nothing new since {last_done}" + (f" ({stopped})" if stopped else "")
              + ". Files left as they are.")
        return 0
    as_of = date.fromisoformat(last_done) if last_done else today
    clusters = []
    for c in find_clusters(merged, as_of):
        try:
            clusters.append(enrich(c, sec))
        except SecThrottled:
            clusters.append(c)           # blank market cap beats a lost run
    clusters = mark_watch(clusters, load_watch_list(os.environ.get("WATCH_LIST", "")))
    block = render_block(clusters, as_of, scanned=scanned, stopped=stopped, skipped=skipped)
    print(f"{scanned} filings read, {len(added)} new purchases, "
          f"{len(clusters)} clusters, {sec.calls} SEC requests.")
    if args.dry_run:
        print(block)
        print("dry run - nothing written.")
        return 0
    write_csv(PURCHASES, PURCHASE_FIELDS, merged)
    write_csv(CLUSTERS, CLUSTER_FIELDS, clusters)
    BLOCK.write_text(block, encoding="utf-8")
    STATE.write_text(json.dumps({"last_index_day": last_done}, indent=2) + "\n", encoding="utf-8")
    return 0


# ---------------------------------------------------------------------------
# Self-test - offline
# ---------------------------------------------------------------------------
def _form4_xml(issuer_cik, ticker, owner_cik, owner, txns, doc="4", director=True,
               officer_title="", ten=False, ns=False, footnotes=None, remarks="",
               security="Common Stock"):
    rows = ""
    for t in txns:
        code, ad, shares, price, d = t[:5]
        refs = "".join(f'<footnoteId id="{x}"/>' for x in (t[5] if len(t) > 5 else ()))
        rows += f"""
    <nonDerivativeTransaction>
      <securityTitle><value>{security}</value></securityTitle>
      <transactionDate><value>{d}</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>{code}</transactionCode>{refs}</transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value></transactionShares>
        <transactionPricePerShare><value>{price}</value><footnoteId id="F1"/></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>"""
    xmlns = ' xmlns="http://www.sec.gov/edgar/ownership"' if ns else ""
    extra = ""
    if footnotes:
        extra += "<footnotes>" + "".join(f'<footnote id="{k}">{v}</footnote>'
                                         for k, v in footnotes.items()) + "</footnotes>"
    if remarks:
        extra += f"<remarks>{remarks}</remarks>"
    return f"""<SEC-DOCUMENT>
<DOCUMENT><TYPE>4<TEXT>
<XML>
<?xml version="1.0"?>
<ownershipDocument{xmlns}>
  <schemaVersion>X0508</schemaVersion>
  <documentType>{doc}</documentType>
  <issuer><issuerCik>{issuer_cik.zfill(10)}</issuerCik><issuerName>Issuer {ticker}</issuerName><issuerTradingSymbol>{ticker.lower()}</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>{owner_cik.zfill(10)}</rptOwnerCik><rptOwnerName>{owner}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>{'1' if director else '0'}</isDirector><isOfficer>{'true' if officer_title else 'false'}</isOfficer><officerTitle>{officer_title}</officerTitle><isTenPercentOwner>{'1' if ten else '0'}</isTenPercentOwner></reportingOwnerRelationship>
  </reportingOwner>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0000999999</rptOwnerCik><rptOwnerName>Joint Filer LLC</rptOwnerName></reportingOwnerId>
  </reportingOwner>
  <nonDerivativeTable>{rows}
  </nonDerivativeTable>
  <derivativeTable><derivativeTransaction><transactionCoding><transactionCode>P</transactionCode></transactionCoding></derivativeTransaction></derivativeTable>
  {extra}
</ownershipDocument>
</XML>
</TEXT></DOCUMENT></SEC-DOCUMENT>"""


class _R:
    def __init__(self, status, text="", payload=None):
        self.status_code, self.text, self._p = status, text, payload

    def json(self):
        return self._p


class _FakeHTTP:
    def __init__(self, docs, indexes, refuse=False, refuse_text=""):
        self.docs, self.indexes, self.refuse = docs, indexes, refuse
        self.refuse_text = refuse_text
        self.seen_headers = []
        self.urls = []

    def get(self, url, headers=None, timeout=None, params=None):
        self.seen_headers.append(headers or {})
        self.urls.append(url)
        if self.refuse:
            return _R(403, self.refuse_text)
        if "daily-index" in url:
            key = url.rsplit("form.", 1)[1][:8]
            return _R(200, self.indexes[key]) if key in self.indexes else _R(404)
        if "/Archives/edgar/data/" in url:
            path = url.split("/Archives/", 1)[1]
            return _R(200, self.docs[path]) if path in self.docs else _R(404)
        if "companyfacts" in url:
            return _R(200, json.dumps({"facts": {"dei": {"EntityCommonStockSharesOutstanding": {
                "units": {"shares": [{"end": "2026-06-30", "val": 10_000_000},
                                     {"end": "2026-09-30", "val": 12_000_000}]}}}}}))
        if "submissions" in url:
            return _R(200, json.dumps({"filings": {"recent": {
                "form": ["4", "8-K", "10-Q", "10-K"],
                "filingDate": ["2026-10-29", "2026-10-28", "2026-10-27", "2026-03-01"]}}}))
        if "finance.yahoo.com" in url:
            return _R(200, payload={"chart": {"result": [{"meta": {"regularMarketPrice": 5.0}}]}})
        return _R(404)


def _index(day, entries):
    head = ("Description:           Daily Index of EDGAR Dissemination Feed by Form Type\n"
            "Last Data Received:    Oct 30, 2026\n\n"
            "Form Type   Company Name                                                  CIK         Date Filed  File Name\n"
            + "-" * 140 + "\n")
    lines = [f"{f:<12}{name:<62}{cik:<12}{day:<12}{path}" for f, name, cik, path in entries]
    return head + "\n".join(lines) + "\n"


def selftest():
    global DATA, PURCHASES, CLUSTERS, BLOCK, STATE
    import contextlib
    import tempfile
    checks, problems = 0, []

    def check(label, cond):
        nonlocal checks
        checks += 1
        print(("  ok   " if cond else "  FAIL ") + label)
        if not cond:
            problems.append(label)

    print("Self-test: guard rails")
    try:
        SecClient("")
        check("no User-Agent stops the run before any request", False)
    except SystemExit:
        check("no User-Agent stops the run before any request", True)
    try:
        SecClient("Weekly-Brief bot")
        check("a User-Agent without contact e-mail is refused", False)
    except SystemExit:
        check("a User-Agent without contact e-mail is refused", True)
    t = [0.0]
    slept = []
    fake_clock = lambda: t[0]
    def fake_sleep(s):
        slept.append(s)
        t[0] += s
    c = SecClient("Test Bot test@example.com", http=_FakeHTTP({}, {}), sleep=fake_sleep, clock=fake_clock)
    for _ in range(5):
        c.get("https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261031.idx")
    check("rate limit: never two requests closer than 0.125 s",
          len(slept) == 4 and all(abs(s - MIN_INTERVAL) < 1e-9 for s in slept))
    check("the User-Agent comes from the secret, on every request",
          all(h.get("User-Agent") == "Test Bot test@example.com" for h in c.http.seen_headers))
    r = SecClient("Test Bot test@example.com", http=_FakeHTTP({}, {}, refuse=True), sleep=lambda s: None)
    try:
        r.get("https://www.sec.gov/x")
        check("403 from SEC is fatal", False)
    except SecRefused:
        check("403 from SEC is fatal", True)
    check("index URL uses the right quarter",
          index_url(date(2026, 10, 30)).endswith("/2026/QTR4/form.20261030.idx")
          and "/QTR1/" in index_url(date(2026, 3, 31)))

    print("Self-test: parsing")
    p_a1 = "edgar/data/111/0000111-26-000001.txt"
    p_a2 = "edgar/data/111/0000111-26-000002.txt"
    p_b1 = "edgar/data/222/0000222-26-000001.txt"
    p_c1 = "edgar/data/333/0000333-26-000001.txt"
    p_amend = "edgar/data/111/0000111-26-000003.txt"
    docs = {
        # issuer 111 (ACME): two insiders buy -> cluster
        p_a1: _form4_xml("111", "ACME", "5001", "Doe Jane", [
            ("P", "A", "1,000", "4.50", "2026-10-27"),
            ("S", "D", "500", "4.60", "2026-10-27"),        # sale: ignored
            ("P", "A", "500", "4.40", "2026-10-28")], officer_title="CFO", director=False),
        p_a2: _form4_xml("111", "ACME", "5002", "Roe Rick", [
            ("P", "A", "2000", "4.45", "2026-10-29"),
            ("M", "A", "3000", "1.00", "2026-10-29")], ns=True),   # option exercise: ignored
        # issuer 222: one insider, two buys -> not a cluster
        p_b1: _form4_xml("222", "BETA", "6001", "Solo Sam", [
            ("P", "A", "100", "10", "2026-10-28"), ("P", "A", "100", "11", "2026-10-29")]),
        # issuer 333: gift at zero price -> no purchase
        p_c1: _form4_xml("333", "GAMA", "7001", "Gift Gus", [("P", "A", "100", "0", "2026-10-28")]),
        p_amend: _form4_xml("111", "ACME", "5003", "Late Lou", [("P", "A", "1", "4", "2026-10-28")], doc="4/A"),
    }
    idx = {
        "20261029": _index("20261029", [
            ("4", "ACME CORP", "111", p_a1),
            ("4", "DOE JANE", "5001", "edgar/data/5001/0000111-26-000001.txt"),
            ("4", "ACME CORP", "111", p_a2), ("4/A", "ACME CORP", "111", p_amend),
            ("8-K", "ACME CORP", "111", "edgar/data/111/0000111-26-000009.txt")]),
        "20261030": _index("20261030", [
            ("4", "BETA INC", "222", p_b1), ("4", "GAMA LTD", "333", p_c1),
            ("SC 13D/A", "SOME FUND LP", "444", "edgar/data/444/0000444-26-000001.txt")]),
    }
    entries = parse_form_index(idx["20261029"])
    check("index: Form 4 only, each filing once (issuer + owner lines deduped)",
          [e["path"] for e in entries] == [p_a1, p_a2])
    check("index: 4/A, 8-K and multi-word form types are skipped",
          all(e["path"] not in (p_amend,) for e in entries)
          and parse_form_index(idx["20261030"])[0]["path"] == p_b1
          and len(parse_form_index(idx["20261030"])) == 2)
    check("index: filing date and accession parsed",
          entries[0]["filed"] == "2026-10-29" and entries[0]["accession"] == "0000111-26-000001")
    rows = parse_form4(docs[p_a1], "0000111-26-000001", "2026-10-29")
    check("form 4: only code P with A, sale ignored", [r["line"] for r in rows] == [1, 3])
    check("form 4: shares with thousands separator, price behind a footnote",
          rows[0]["shares"] == 1000 and rows[0]["price"] == 4.5 and rows[0]["value"] == 4500)
    check("form 4: CIKs without leading zeros, ticker upper case",
          rows[0]["issuer_cik"] == "111" and rows[0]["owner_cik"] == "5001" and rows[0]["ticker"] == "ACME")
    check("form 4: officer title in the role", rows[0]["role"] == "Officer (CFO)")
    check("form 4: joint filer ignored (first owner is the insider)",
          all(r["owner_cik"] == "5001" for r in rows))
    rows2 = parse_form4(docs[p_a2], "0000111-26-000002", "2026-10-29")
    check("form 4: namespaced XML parsed; option exercise (M) ignored",
          len(rows2) == 1 and rows2[0]["owner_cik"] == "5002" and rows2[0]["role"] == "Director")
    check("form 4: zero-price acquisition is not a purchase",
          parse_form4(docs[p_c1], "x", "2026-10-30") == [])
    check("form 4: 4/A document is skipped", parse_form4(docs[p_amend], "x", "2026-10-29") == [])
    check("form 4: derivative-table code P is ignored",
          len(parse_form4(docs[p_b1], "x", "2026-10-30")) == 2)
    check("form 4: garbage does not crash", parse_form4("<XML>not xml</XML>", "x", "2026-10-30") == [])

    print("Self-test: full run, incremental state, idempotence")
    tmp = Path(tempfile.mkdtemp())
    DATA, PURCHASES = tmp / "data", tmp / "data" / "insider-purchases.csv"
    CLUSTERS, BLOCK, STATE = DATA / "insider-clusters.csv", DATA / "insider-block.md", DATA / "form4-state.json"
    http = _FakeHTTP(docs, idx)
    sec = SecClient("Test Bot test@example.com", http=http, sleep=lambda s: None)
    today = date(2026, 10, 31)
    state = {"last_index_day": "2026-10-28"}
    logs = []
    new_rows, last_done, scanned, stopped = collect(sec, state, today, log=logs.append)
    check("walk: stops at the unpublished recent day, keeps the last good one",
          last_done == "2026-10-30" and any("not published" in l for l in logs))
    check("walk: four filings read, five purchases found", scanned == 4 and len(new_rows) == 5)
    old = days_to_process({"last_index_day": "2026-10-20"}, date(2026, 10, 31))
    http_gap = _FakeHTTP(docs, idx)
    sec_gap = SecClient("Test Bot test@example.com", http=http_gap, sleep=lambda s: None)
    _, last_gap, _, _ = collect(sec_gap, {"last_index_day": "2026-10-20"}, date(2026, 10, 31), log=lambda m: None)
    check("walk: old missing days (weekends, holidays) are passed",
          len(old) == 11 and last_gap == "2026-10-30")
    check("walk: the first run reaches back 14 days",
          days_to_process({}, today)[0] == today - timedelta(days=14))
    merged, added = merge_purchases([], new_rows)
    as_of = date.fromisoformat(last_done)
    clusters = find_clusters(merged, as_of)
    check("cluster: two insiders at ACME, one at BETA is not a cluster",
          [c["ticker"] for c in clusters] == ["ACME"] and clusters[0]["insiders"] == 2)
    check("cluster: purchases and value summed",
          clusters[0]["purchases"] == 3 and abs(clusters[0]["value"] - (4500 + 2200 + 8900)) < 0.01)
    check("cluster: buys outside the window drop out",
          find_clusters(merged, date(2026, 11, 20)) == [])
    c0 = enrich(dict(clusters[0]), sec, http=http)
    check("enrich: market cap = latest shares outstanding x price",
          c0["market_cap"] == 12_000_000 * 5)
    check("enrich: last results is the newest 10-Q/10-K, not the 8-K",
          c0["last_results"] == "2026-10-27" and c0["last_results_form"] == "10-Q")
    write_csv(PURCHASES, PURCHASE_FIELDS, merged)
    again, added2 = merge_purchases(read_csv(PURCHASES), new_rows)
    check("idempotent: the same filings add nothing on a rerun",
          added2 == [] and len(again) == len(merged))
    twice, added3 = merge_purchases([], new_rows + new_rows)
    check("a transaction read twice in one run is counted once",
          len(twice) == len(new_rows) and len(added3) == len(new_rows))
    many = dict(c0, roles=" / ".join(["Director", "Officer (CFO)"]), issuer_name="A|B Corp")
    row = [l for l in render_block([many], as_of).splitlines() if l.startswith("| A")][0]
    check("block: several roles and a '|' in a name keep the row at 7 columns",
          row.count("|") == 8 and "Director / Officer (CFO)" in row)

    class _Foreign(_FakeHTTP):
        def get(self, url, **k):
            if "submissions" in url:
                self.seen_headers.append(k.get("headers") or {})
                return _R(200, json.dumps({"filings": {"recent": {
                    "form": ["6-K", "20-F"], "filingDate": ["2026-10-29", "2026-04-30"]}}}))
            return super().get(url, **k)

    fh = _Foreign(docs, idx)
    cf = enrich(dict(clusters[0]), SecClient("Test Bot test@example.com", http=fh, sleep=lambda s: None), http=fh)
    check("enrich: a 20-F filer (likely ADR) gets no market cap, results date kept",
          cf["market_cap"] == "" and cf["last_results_form"] == "20-F")
    blk = render_block([c0], as_of, scanned=scanned)
    check("block: names the window", "2026-10-17 to 2026-10-30" in blk)
    check("block: cluster row with money formats",
          "| Issuer ACME (ACME) | 2 | 3 | $15,600 | $60.0m | 2026-10-27 10-Q |" in blk)
    check("block: empty window says so", "No clusters in this window" in render_block([], as_of))
    print("Self-test: v1.1 throttling and time budget")

    class _Throttle(_FakeHTTP):
        def __init__(self, *a, after=0, **k):
            super().__init__(*a, **k)
            self.after, self.n = after, 0

        def get(self, url, **k):
            self.n += 1
            if self.n > self.after:
                return _R(403)
            return super().get(url, **k)

    th = SecClient("Test Bot test@example.com", http=_Throttle(docs, idx, after=2), sleep=lambda s: None)
    rows_t, last_t, _, stop_t = collect(th, {"last_index_day": "2026-10-28"}, today, log=lambda m: None)
    check("mid-run 403 is a throttle, not a crash: the run stops and reports it",
          stop_t is not None and "rate limit" in stop_t)
    check("throttle mid-day: that day is not marked done, finished rows are kept",
          last_t == "2026-10-28" and len(rows_t) == 2)
    first = SecClient("Test Bot test@example.com", http=_Throttle(docs, idx, after=0), sleep=lambda s: None)
    try:
        collect(first, {"last_index_day": "2026-10-28"}, today, log=lambda m: None)
        check("403 on the very first request is still fatal (bad User-Agent)", False)
    except SecRefused:
        check("403 on the very first request is still fatal (bad User-Agent)", True)
    page = ("<html><head><style>p{}</style></head><body><h1>Your Request Originates from "
            "an Undeclared Automated Tool</h1><p>UA seen: Test Bot test@example.com &amp; more</p></body></html>")
    why = SecClient("Test Bot test@example.com", http=_FakeHTTP({}, {}, refuse=True, refuse_text=page),
                    sleep=lambda s: None)
    try:
        why.get("https://www.sec.gov/x")
        msg = ""
    except SecRefused as e:
        msg = str(e)
    check("first-request 403 prints SEC's reason, never the User-Agent",
          "Undeclared Automated Tool" in msg and "test@example.com" not in msg
          and "<h1>" not in msg and "p{}" not in msg)
    s3_missing = ('<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code>'
                  '<Message>Access Denied</Message><RequestId>X</RequestId><HostId>Y</HostId></Error>')

    class _WeekendS3(_FakeHTTP):
        def get(self, url, **k):
            if "daily-index" in url and url.rsplit("form.", 1)[1][:8] not in self.indexes:
                self.seen_headers.append(k.get("headers") or {})
                return _R(403, s3_missing)
            return super().get(url, **k)

    wk = SecClient("Test Bot test@example.com", http=_WeekendS3(docs, idx), sleep=lambda s: None)
    rows_w, last_w, _, stop_w = collect(wk, {"last_index_day": "2026-10-24"}, today, log=lambda m: None)
    check("S3 'AccessDenied' for a missing weekend index is a missing day, not a refusal",
          stop_w is None and last_w is not None and last_w >= "2026-10-30" and len(rows_w) == 5)
    ua_page = SecClient("Test Bot test@example.com",
                        http=_FakeHTTP({}, {}, refuse=True, refuse_text=page), sleep=lambda s: None)
    try:
        ua_page.get(index_url(date(2026, 11, 2)))
        check("SEC's HTML refusal page on an index URL is still fatal", False)
    except SecRefused:
        check("SEC's HTML refusal page on an index URL is still fatal", True)
    tick = [0.0]
    def slow_clock():
        tick[0] += 1000.0
        return tick[0]
    bud = SecClient("Test Bot test@example.com", http=_FakeHTTP(docs, idx), sleep=lambda s: None)
    _, last_b, _, stop_b = collect(bud, {"last_index_day": "2026-10-28"}, today,
                                   log=lambda m: None, budget_s=1500, clock=slow_clock)
    check("time budget stops at a day boundary and keeps finished days",
          last_b == "2026-10-29" and "time budget" in stop_b)
    check("a catching-up run says so in the block",
          "Catching up" in render_block([], as_of, stopped="time budget reached before 2026-10-30"))
    if requests is not None:
        check("default client keeps one connection alive (Session)",
              isinstance(SecClient("Test Bot test@example.com").http, requests.Session))

    check("no request ever left without the secret User-Agent",
          all(h.get("User-Agent") == "Test Bot test@example.com"
              for h in http.seen_headers if h is not YAHOO_UA))

    print("Self-test: v1.2 checks and the watch list")
    fn = {"F1": "The price reported is a weighted average price. These shares were purchased in "
                "multiple transactions at prices ranging from $4.40 to $4.60, inclusive.",
          "F2": "Shares purchased directly from the Issuer in a private placement.",
          "F3": "Represents a pro rata distribution from the Family Trust to its beneficiaries.",
          "F4": "Shares acquired under the Issuer's Employee Stock Purchase Plan."}
    d12 = _form4_xml("888", "FLAG", "8001", "Flag Fay", [
        ("P", "A", "100", "4.50", "2026-10-28"),
        ("P", "A", "200", "4.00", "2026-10-28", ["F2"]),
        ("P", "A", "300", "4.10", "2026-10-28", ["F3"]),
        ("P", "A", "50", "4.20", "2026-10-28", ["F4"])], footnotes=fn)
    r12 = parse_form4(d12, "0000888-26-000001", "2026-10-29")
    check("v1.2: a weighted-average-price footnote is a clean open-market buy",
          len(r12) == 4 and r12[0]["flags"] == "none" and r12[0]["security"] == "Common Stock")
    check("v1.2: a purchase from the issuer in a private placement is flagged",
          r12[1]["flags"] == "private placement; from the issuer")
    check("v1.2: a trust distribution is flagged; a footnote counts only where referenced",
          r12[2]["flags"] == "distribution" and "distribution" not in r12[1]["flags"])
    check("v1.2: an ESPP purchase booked as code P is flagged",
          r12[3]["flags"] == "plan purchase")
    dpref = _form4_xml("889", "PRF", "8002", "Pref Pat", [("P", "A", "10", "25.00", "2026-10-28")],
                       security="8.25% Series E Preferred Stock")
    dunit = _form4_xml("890", "MLP", "8003", "Unit Uma", [("P", "A", "10", "20.00", "2026-10-28")],
                       security="Common Units")
    check("v1.2: preferred stock is flagged, an MLP's common units are not",
          parse_form4(dpref, "a", "2026-10-29")[0]["flags"] == "not common stock"
          and parse_form4(dunit, "b", "2026-10-29")[0]["flags"] == "none")
    dipo = _form4_xml("891", "NEWC", "8004", "Ipo Ian", [("P", "A", "1000", "17.00", "2026-10-28")],
                      remarks="Shares purchased in the Issuer's initial public offering.")
    check("v1.2: the filing's remarks are read too (an IPO allocation)",
          parse_form4(dipo, "c", "2026-10-29")[0]["flags"] == "offering")
    base = {"filed": "2026-11-03", "issuer_cik": "900", "issuer_name": "Dup Co", "ticker": "DUPC",
            "role": "Director", "direct": "D", "security": "Common Stock"}
    rr = [dict(base, accession="A1", line="1", owner_cik="1", owner_name="One", txn_date="2026-11-02",
               shares="22000", price="3.10", value="68200", flags="none"),
          dict(base, accession="A2", line="1", owner_cik="2", owner_name="Two", txn_date="2026-11-02",
               shares="22000.0", price="3.1", value="68200", flags="none", filed="2026-11-04"),
          dict(base, accession="A3", line="1", owner_cik="3", owner_name="Three", txn_date="2026-11-03",
               shares="5000", price="3.20", value="16000", flags="none"),
          dict(base, accession="A4", line="1", owner_cik="4", owner_name="Four", txn_date="2026-11-03",
               shares="300", price="2.72", value="816", flags="plan purchase"),
          dict(base, accession="A5", line="1", owner_cik="5", owner_name="Five", txn_date="2026-11-04",
               shares="1000", price="3.30", value="3300", flags="")]
    cd = find_clusters(rr, date(2026, 11, 5))[0]
    check("v1.2: the same trade filed again by a second filer is a possible repeat",
          cd["flags"] == "possible repeat report; plan purchase" and cd["flagged_buys"] == 2)
    check("v1.2: clean insiders leave out flagged and repeated buys, keep unchecked ones",
          cd["insiders"] == 5 and cd["clean_insiders"] == 3 and cd["unchecked_buys"] == 1)
    check("v1.2: flags never drop a buy from the cluster's totals",
          cd["purchases"] == 5 and abs(cd["value"] - (68200 * 2 + 16000 + 816 + 3300)) < 0.01)
    w = load_watch_list("DUPC\nNayax Ltd.;  acme corporation ,")
    marked = mark_watch([{"ticker": "DUPC", "issuer_name": "Dup Co"},
                         {"ticker": "NYAX", "issuer_name": "NAYAX LTD"},
                         {"ticker": "ACMX", "issuer_name": "Acme Industries Inc"},
                         {"ticker": "", "issuer_name": "ACME, INC."}], w)
    check("v1.2: the watch list matches a ticker or an exact company name, not a partial one",
          [c["watch"] for c in marked] == ["yes", "yes", "", "yes"])
    check("v1.2: no watch list, no matches",
          mark_watch([{"ticker": "DUPC", "issuer_name": "Dup Co"}], load_watch_list(""))[0]["watch"] == "")
    cd["watch"] = "yes"
    blk12 = render_block([cd], date(2026, 11, 5))
    check("v1.2: the block lists a flagged cluster with its clean view",
          "| Dup Co (DUPC) | 3 of 5 | 2 of 5 | possible repeat report; plan purchase | yes |" in blk12)
    check("v1.2: the block counts flagged, watched and unchecked clusters",
          "1 cluster; 1 with flagged buys; 1 on the private watch list; "
          "1 with buys recorded before v1.2 (not checked)." in blk12)
    blk_clean = render_block([c0], as_of)
    check("v1.2: a clean cluster gets the checks line but no checks table",
          "0 with flagged buys; 0 on the private watch list." in blk_clean
          and "Clean insiders" not in blk_clean)
    old_p = ["accession", "line", "filed", "issuer_cik", "issuer_name", "ticker", "owner_cik",
             "owner_name", "role", "txn_date", "shares", "price", "value", "direct"]
    old_c = ["issuer_cik", "issuer_name", "ticker", "insiders", "purchases", "shares", "value",
             "first_buy", "last_buy", "roles", "market_cap", "last_results", "last_results_form"]
    check("v1.2: new columns are appended at the end; the old ones keep their order",
          PURCHASE_FIELDS[:14] == old_p and PURCHASE_FIELDS[14:] == ["security", "flags"]
          and CLUSTER_FIELDS[:13] == old_c
          and CLUSTER_FIELDS[13:] == ["clean_insiders", "flagged_buys", "unchecked_buys", "flags", "watch"])
    with tempfile.TemporaryDirectory() as td:
        pth = Path(td) / "insider-purchases.csv"
        write_csv(pth, old_p, [rr[0]])                       # a v1.1 file
        merged12, _ = merge_purchases(read_csv(pth), [dict(rr[2])])
        write_csv(pth, PURCHASE_FIELDS, merged12)
        back = read_csv(pth)
        check("v1.2: a v1.1 file upgrades in place; old rows stay unchecked (blank flags)",
              pth.read_text(encoding="utf-8").splitlines()[0].endswith(",security,flags")
              and [b["accession"] for b in back] == ["A1", "A3"]
              and back[0]["flags"] == "" and back[1]["flags"] == "none")

    print("Self-test: v1.2.1 days without an index")
    asked = []                                    # index URLs per walk below

    def walk(index_days, last, run_day, cls=_FakeHTTP, **kw):
        h = cls({}, {d: _index(d, []) for d in index_days}, **kw)
        lines, gaps = [], []
        _, done, _, why_stopped = collect(
            SecClient("Test Bot test@example.com", http=h, sleep=lambda s: None),
            {"last_index_day": last}, run_day, log=lines.append, skipped=gaps)
        asked.append(h.urls)
        return done, why_stopped, gaps, lines

    done, stop_o, gaps, lines = walk([], "2026-12-04", date(2026, 12, 12))
    check("v1.2.1: with nothing newer the walk stops at the first missing weekday, however old "
          "(the run of 2026-12-12)",
          done == "2026-12-04" and stop_o == "SEC has no index for 2026-12-07 yet" and gaps == []
          and any("2026-12-07: index not published yet" in l for l in lines))
    two_weeks = ["20261207", "20261208", "20261209", "20261210", "20261211",
                 "20261214", "20261215", "20261216", "20261217", "20261218"]
    done, stop_n, gaps, lines = walk(two_weeks, "2026-12-04", date(2026, 12, 19))
    check("v1.2.1: once they are published, the next run reads every one; weekends pass unreported",
          done == "2026-12-18" and stop_n is None and gaps == []
          and [l[4:14].replace("-", "") for l in lines if "Form 4 filings" in l] == two_weeks)
    done, stop_h, gaps, lines = walk(["20261125", "20261127"], "2026-11-24", date(2026, 11, 28))
    check("v1.2.1: a holiday is passed as soon as the next index exists, and logged (Thanksgiving 2026)",
          done == "2026-11-27" and stop_h is None and gaps == ["2026-11-26"]
          and sum("2026-11-26" in l and "2026-11-27 has one; passed" in l for l in lines) == 1)
    check("v1.2.1: looking ahead never requests an index twice",
          [len(u) for u in asked] == [8, 15, 4] and all(len(u) == len(set(u)) for u in asked))
    done, stop_r, gaps, _ = walk([], "2026-12-04", date(2026, 12, 12), cls=_Throttle, after=1)
    check("v1.2.1: a rate limit while looking ahead leaves the day unread, not passed",
          done == "2026-12-04" and "rate limit" in stop_r and gaps == [])

    class _Down(_FakeHTTP):
        def get(self, url, **k):
            return _R(503) if "form.20261208" in url else super().get(url, **k)

    done, stop_d, gaps, _ = walk(["20261207", "20261209"], "2026-12-04", date(2026, 12, 12), cls=_Down)
    check("v1.2.1: a server error on an index stops the walk too, and is never passed",
          done == "2026-12-07" and stop_d == "SEC answered 503 for the index of 2026-12-08" and gaps == [])
    late = render_block([], date(2026, 12, 4), scanned=0, stopped=stop_o)
    gap = render_block([], date(2026, 11, 27), scanned=0, skipped=["2026-11-26"])
    check("v1.2.1: the block says how far the filings are complete, and names a passed weekday",
          "SEC has no index for 2026-12-07 yet. Filings are complete through 2026-12-04;" in late
          and "No SEC index for 2026-11-26, although" in gap and "No SEC index" not in late
          and "Catching up" not in gap)

    print("Self-test: v1.2.2 the second Saturday start")
    with tempfile.TemporaryDirectory() as td:
        DATA = Path(td)
        PURCHASES, CLUSTERS = DATA / "insider-purchases.csv", DATA / "insider-clusters.csv"
        BLOCK, STATE = DATA / "insider-block.md", DATA / "form4-state.json"

        def start(index_days, run_day, *flags, docs=None, entries=(), **kw):
            """One whole run against an offline SEC: its log and its requests."""
            h = (_Throttle if kw else _FakeHTTP)(
                docs or {}, {d: _index(d, list(entries)) for d in index_days}, **kw)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(list(flags), today=run_day,
                     sec=SecClient("Test Bot test@example.com", http=h, sleep=lambda s: None))
            return out.getvalue(), h.urls

        def files():
            return {p.name: p.read_bytes() for p in DATA.iterdir()}

        STATE.write_text('{"last_index_day": "2026-12-16"}', encoding="utf-8")
        start(["20261217"], date(2026, 12, 18), "--if-new")
        check("v1.2.2: a first start before Friday's index exists keeps Thursday and says so",
              read_state() == {"last_index_day": "2026-12-17"}
              and "no index for 2026-12-18 yet" in BLOCK.read_text(encoding="utf-8"))
        start(["20261217", "20261218"], date(2026, 12, 19), "--if-new")
        check("v1.2.2: the second start then reads Friday, and the warning is gone",
              read_state() == {"last_index_day": "2026-12-18"}
              and "to 2026-12-18" in BLOCK.read_text(encoding="utf-8")
              and "Catching up" not in BLOCK.read_text(encoding="utf-8"))
        BLOCK.write_text("as the first start left it", encoding="utf-8")
        kept = files()
        out, urls = start(["20261218"], date(2026, 12, 19), "--if-new")
        check("v1.2.2: with Friday already in, it asks SEC once and leaves every file alone",
              files() == kept and len(urls) == 1 and "Nothing new since 2026-12-18. Files left" in out)
        start(["20261218"], date(2026, 12, 19))
        check("v1.2.2: a run started by hand always rebuilds the block",
              "### Insider purchase clusters" in BLOCK.read_text(encoding="utf-8"))
        start([], date(2026, 12, 26), "--if-new")
        kept = files()
        out, _ = start([], date(2026, 12, 26), "--if-new")
        check("v1.2.2: an outage is written to the block once, then left as it is",
              b"no index for 2026-12-21 yet" in kept["insider-block.md"] and files() == kept
              and "(SEC has no index for 2026-12-21 yet)" in out)
        part = {f"edgar/data/{n}/0000000{n}-26-000001.txt":
                _form4_xml(str(n), f"T{n}", str(n + 50), f"Buyer {n}",
                           [("P", "A", "10", "5.00", "2026-12-21")]) for n in (701, 702, 703)}
        rows = [("4", f"T{p.split('/')[2]} INC", p.split("/")[2], p) for p in part]
        seen = []
        STATE.write_text('{"last_index_day": "2026-12-20"}', encoding="utf-8")
        for after in (2, 3):              # the index, then one or two of three filings
            start(["20261221"], date(2026, 12, 22), "--if-new", docs=part, entries=rows, after=after)
            seen.append(len(read_csv(PURCHASES)))
        check("v1.2.2: purchases found before a rate limit are saved, also the second time",
              seen == [1, 2] and read_state() == {"last_index_day": "2026-12-20"})

    print(f"\n{checks - len(problems)}/{checks} checks passed.")
    if problems:
        print("FAILED: " + "; ".join(problems), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
