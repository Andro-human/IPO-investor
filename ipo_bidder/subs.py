"""Subscription figures: how many times each investor category has bid for its share of an IPO.

Sources, both carrying the exchanges' consolidated numbers:
- nseindia.com, the exchange's own site: category-wise bids per symbol (primary)
- chittorgarh.com JSON report (backup, and the only one for an issue NSE doesn't list)

The figures are cumulative through the issue, so when the two sources differ the larger one is the more
recent snapshot.
"""
import html
import logging
import re
from datetime import date, datetime

import requests

from .net import new_session, session
from .state import IST

log = logging.getLogger(__name__)
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")
NSE = "https://www.nseindia.com"
NSE_PAGE = NSE + "/market-data/all-upcoming-issues-ipo"
CHITTORGARH = ("https://webnodejs.chittorgarh.com/cloud/report/data-read/21/{page}/11/{year}/{fy}/0/mainboard/0"
               "?search=&v=11-50")
STOP = {"ipo", "ltd", "limited", "india", "bse", "nse", "sme", "listed", "closed", "open", "upcoming", "the",
        "and", "of", "co", "company", "pvt", "private", "fpo", "l", "c", "o", "u"}
FIELDS = ("qib", "nii", "retail", "total", "as_on")


def clean(c: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()


def normalize(name: str) -> set:
    toks = re.findall(r"[a-z0-9]+", name.lower().replace("&", " and "))
    return {t for t in toks if t not in STOP}


def similarity(a: str, b: str) -> float:
    ta, tb = normalize(a), normalize(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return inter / min(len(ta), len(tb)) * (0.5 + 0.5 * inter / len(ta | tb))


def best_match(name: str, candidates: list, key=lambda c: c["name"], threshold=0.6):
    best, score = None, 0.0
    for c in candidates:
        s = similarity(name, key(c))
        if s > score:
            best, score = c, s
    return (best, score) if score >= threshold else (None, score)


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _day(s) -> date | None:
    """'24-Dec-2026' or '2026-12-24' -> date."""
    for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s)[:11].strip(), fmt).date()
        except ValueError:
            continue
    return None


def _as_on(s) -> datetime | None:
    """'Updated as on 23-Dec-2026 17:00:00' or '23-Oct-2026 19:28' -> IST datetime."""
    m = re.search(r"(\d{1,2}-[A-Za-z]{3}-\d{4})\s+(\d{1,2}:\d{2})", str(s or ""))
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%d-%b-%Y %H:%M").replace(tzinfo=IST)
    except ValueError:
        return None


# ---------------- NSE ----------------
def _nse_json(s: requests.Session, path: str, **params):
    r = s.get(NSE + path, params=params or None, timeout=20)
    r.raise_for_status()
    return r.json()  # a block page is HTML: raises ValueError, handled by callers


def fetch_nse(only=None) -> dict:
    """{SYMBOL: record} for main-board issues open on NSE now. `only` (a set of symbols) limits the per-issue calls."""
    s = new_session(connect=2, read=1, backoff=2)
    s.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                      "Accept-Language": "en-US,en;q=0.9", "Referer": NSE_PAGE})
    s.get(NSE_PAGE, timeout=20, headers={"Accept": "text/html"}).raise_for_status()  # sets the cookies the API wants
    out = {}
    for it in _nse_json(s, "/api/ipo-current-issue"):
        sym = (it.get("symbol") or "").upper()
        if not sym or (it.get("series") or "").upper() != "EQ":  # EQ = main board; SME issues have their own series
            continue
        if only is not None and sym not in only:
            continue
        rec = {"source": "nse", "symbol": sym, "name": clean(it.get("companyName") or sym),
               "close_date": _day(it.get("issueEndDate")), "qib": None, "nii": None, "retail": None,
               "total": _f(it.get("noOfTotalMeantcons")), "as_on": None}
        try:
            j = _nse_json(s, "/api/ipo-active-category", symbol=sym)
        except (requests.RequestException, ValueError) as e:
            log.warning("nse category data for %s failed: %s", sym, e)
        else:
            rec["as_on"] = _as_on(j.get("updateTime"))
            for row in j.get("dataList") or []:
                cat, x = (row.get("category") or "").strip().lower(), _f(row.get("noOfTotalMeant"))
                if x is None:
                    continue
                if cat.startswith("qualified institutional"):
                    rec["qib"] = x
                elif cat == "non institutional investors":
                    rec["nii"] = x
                elif cat.startswith("retail individual"):
                    rec["retail"] = x
                elif cat == "total":
                    rec["total"] = x
        out[sym] = rec
    log.info("nse: %d main-board issues", len(out))
    return out


# ---------------- chittorgarh ----------------
def fetch_chittorgarh(year: int | None = None) -> list:
    """This year's main-board IPOs with their latest subscription figures."""
    year = year or date.today().year
    fy = f"{year}-{str(year + 1)[2:]}" if date.today().month >= 4 else f"{year - 1}-{str(year)[2:]}"
    recs, seen = [], set()
    for page in range(1, 40):
        try:
            j = session.get(CHITTORGARH.format(page=page, year=year, fy=fy),
                            headers={"User-Agent": UA, "Referer": "https://www.chittorgarh.com/"}, timeout=30).json()
        except Exception as e:  # noqa
            log.warning("chittorgarh fetch failed: %s", e)
            break
        rows = j.get("reportTableData") or []
        new = [r for r in rows if r.get("~id") not in seen]
        if not new:
            break
        recs.extend(new)
        seen.update(r.get("~id") for r in new)
        if j.get("totalRecords", 0) > 5:
            break
    out = [{"source": "chittorgarh", "name": clean(r.get("Company", "")), "symbol": (r.get("~nse_symbol") or "").upper(),
            "close_date": _day(r.get("~Issue_Close_Date")), "qib": _f(r.get("QIB (x)")), "nii": _f(r.get("NII (x)")),
            "retail": _f(r.get("Retail (x)")), "total": _f(r.get("Total (x)")),
            "as_on": _as_on(r.get("Subscription as on")), "isin": r.get("~isin")} for r in recs]
    log.info("chittorgarh: %d subscription rows", len(out))
    return out


# ---------------- combine ----------------
def subscription_for(symbol: str, name: str, close, nse: dict, chit: list):
    """Latest figures for one IPO from whichever source is ahead, or None if neither has it."""
    recs = []
    if symbol and symbol in nse:
        recs.append(nse[symbol])
    c = next((r for r in chit if symbol and r["symbol"] == symbol), None)
    if c is None:
        c, _ = best_match(name, chit)
    if c and not (close and c["close_date"] and c["close_date"] != close):  # same name, different issue: ignore
        recs.append(c)
    recs = [r for r in recs if r["qib"] is not None or r["total"] is not None]
    if not recs:
        return None
    best = max(recs, key=lambda r: (r["qib"] if r["qib"] is not None else -1.0, r["total"] or -1.0))
    return {**{k: best[k] for k in FIELDS}, "source": best["source"],
            "sources": {r["source"]: {k: r[k] for k in FIELDS} for r in recs}}
