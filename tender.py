#!/usr/bin/env python3
"""Tender offer tracker.

Polls SEC EDGAR's "latest filings" feed for tender-offer filings and sends an
ntfy push for every one whose SUBJECT company (the stock being bought) has an
exchange ticker:

  SC TO-C            pre-commencement announcement
  SC TO-I / TO-I/A   issuer tender offer (company buying back its own stock)
  SC TO-T / TO-T/A   third-party tender offer (takeover / outside buyer)
  SC 14D9 / 14D9/A   target company's response to a third-party offer
  SC14D9C            target company's pre-commencement communication

Each alert shows what could be read from the filing text: offer price (fixed
or Dutch-auction range), shares sought, expiration date, odd-lot priority,
final-results / extension / termination flags. Anything that could not be read
is shown as "not found - check filing" (never guessed).

No stock prices are fetched (owner's decision, to avoid data-licence issues).
An open offer with an odd-lot priority clause, for part of the company's shares,
is flagged as an ODD-LOT TRADE; whether the stock trades below the offer price
must be checked by hand (Chart button). A reminder is sent 3 business days
before such an offer expires.

Standard library only. Environment variables:
  NTFY_TOPIC       ntfy topic for tender alerts (required to send)
  SEC_USER_AGENT   "AppName email@example.com" (required by SEC)
"""
from __future__ import annotations

import argparse
import html as htmlmod
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
SEEN_FILE = STATE_DIR / "tender_seen.json"
OFFERS_FILE = STATE_DIR / "tender_offers.json"
HEALTH_FILE = STATE_DIR / "tender_health.json"
ALERT_LOG = STATE_DIR / "tender_alerts.jsonl"

ET_TZ = ZoneInfo("America/New_York")
ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}
FEED_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
            "&type={type}&owner=include&count=100&start={start}&output=atom")
# The feed's type filter is a prefix match, so "SC TO" returns TO-C/TO-I/TO-T
# and their amendments, and "SC 14D9" returns SC 14D9 and SC 14D9/A.
FEED_TYPES = ["SC TO", "SC 14D9", "SC14D9C"]
FEED_PAGES = 2
FORMS = {"SC TO-C", "SC TO-I", "SC TO-I/A", "SC TO-T", "SC TO-T/A",
         "SC 14D9", "SC 14D9/A", "SC14D9C"}
SEEN_KEEP_DAYS = 45
REMIND_BUSINESS_DAYS = 3

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()

_last_request = 0.0
_tickers: dict[int, str] | None = None


def log(msg: str) -> None:
    print(f"[{datetime.now(ET_TZ):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


# --------------------------------------------------------------------------- HTTP
def sec_get(url: str, retries: int = 4) -> bytes:
    """GET from SEC with the required User-Agent, <=8 req/s, and retries."""
    global _last_request
    if not USER_AGENT:
        raise SystemExit("SEC_USER_AGENT is not set (SEC requires 'Name email').")
    err = None
    for attempt in range(retries):
        wait = 0.125 - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(2 ** attempt)
    raise RuntimeError(f"SEC request failed after {retries} tries: {url} ({err})")


def ntfy_send(title: str, message: str, priority: int = 3, tags=None,
              click: str | None = None, actions=None) -> None:
    if not NTFY_TOPIC:
        log("NTFY_TOPIC not set; would have sent:\n" + title + "\n" + message)
        return
    body = {"topic": NTFY_TOPIC, "title": title, "message": message,
            "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
                return
        except Exception as e:  # noqa: BLE001
            log(f"ntfy send failed (attempt {attempt + 1}): {e}")
            time.sleep(2 ** attempt)
    raise RuntimeError("ntfy send failed")


def tickers() -> dict[int, str]:
    """CIK -> ticker, from SEC's company_tickers.json (exchange-listed only)."""
    global _tickers
    if _tickers is None:
        data = json.loads(sec_get("https://www.sec.gov/files/company_tickers.json"))
        _tickers = {}
        for v in data.values():
            _tickers.setdefault(int(v["cik_str"]), v["ticker"])
    return _tickers




# --------------------------------------------------------------------------- feed
def poll_feed() -> list[dict]:
    """Return recent tender filings from the live feed, grouped by accession."""
    by_acc: dict[str, dict] = {}
    for ftype in FEED_TYPES:
        for page in range(FEED_PAGES):
            url = FEED_URL.format(type=urllib.parse.quote(ftype), start=page * 100)
            root = ET.fromstring(sec_get(url))
            entries = root.findall("a:entry", ATOM_NS)
            for e in entries:
                title = e.findtext("a:title", "", ATOM_NS)
                m = re.match(r"^(.*?) - (.*) \((\d{10})\) \((.*?)\)\s*$", title)
                if not m:
                    continue
                form, name, cik, role = m.groups()
                if form not in FORMS:
                    continue
                link = e.find("a:link", ATOM_NS).get("href")
                am = re.search(r"(\d{10}-\d{2}-\d{6})", link)
                if not am:
                    continue
                acc = am.group(1)
                f = by_acc.setdefault(acc, {"acc": acc, "form": form,
                                            "index": link, "companies": []})
                f["companies"].append({"name": name, "cik": int(cik), "role": role})
                f["updated"] = e.findtext("a:updated", "", ATOM_NS)
            if len(entries) < 100:
                break
    return list(by_acc.values())


# --------------------------------------------------------------------------- filing
def html_text(raw: bytes) -> str:
    t = raw.decode("utf-8", errors="ignore")
    if "<" in t[:2000] and ">" in t[:2000]:
        t = re.sub(r"(?is)<(script|style).*?</\1>", " ", t)
        t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", t)
        t = re.sub(r"<[^>]+>", " ", t)
    t = htmlmod.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t)


def parse_index(index_url: str) -> dict:
    """Read an EDGAR -index.htm page: form, accepted time, companies, documents."""
    page = sec_get(index_url).decode("utf-8", errors="ignore")
    form = re.search(r'<div id="formName">\s*<strong>Form (.*?)</strong>', page)
    acc_t = re.search(r'Accepted</div>\s*<div class="info">([^<]+)<', page)
    companies = []
    for m in re.finditer(r'companyName">(.*?)\s*\((Subject|Filed by|Filer)\)'
                         r'.*?CIK=(\d+)', page, re.S):
        companies.append({"name": htmlmod.unescape(m.group(1)).strip(),
                          "role": m.group(2), "cik": int(m.group(3))})
    docs = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 4:
            continue
        href = re.search(r'href="([^"]+)"', cells[2])
        if not href:
            continue
        docs.append({"desc": htmlmod.unescape(re.sub("<[^>]+>", "", cells[1])).strip(),
                     "url": urllib.parse.urljoin("https://www.sec.gov", href.group(1)),
                     "type": htmlmod.unescape(re.sub("<[^>]+>", "", cells[3])).strip()})
    accepted = None
    if acc_t:
        accepted = datetime.strptime(acc_t.group(1).strip(), "%Y-%m-%d %H:%M:%S"
                                     ).replace(tzinfo=ET_TZ)
    return {"form": form.group(1).strip() if form else "", "accepted": accepted,
            "companies": companies, "docs": docs, "index": index_url}


def _is_offer_doc(d: dict) -> bool:
    ty, desc = d["type"].upper(), d["desc"].upper()
    if "OFFER TO PURCHASE" in desc or "OFFER TO EXCHANGE" in desc:
        return True
    return bool(re.match(r"EX-99\.?\(?A\)?\(?1\)?\(?\(?(A|I)\)?$", ty.replace(" ", ""))
                or ty.replace(" ", "") in {"EX-99.A1I", "EX-99.(A)(1)((I)"})


def _is_press_release(d: dict) -> bool:
    ty, desc = d["type"].upper(), d["desc"].upper()
    return "PRESS RELEASE" in desc or "(A)(5)" in ty or ty.startswith("EX-99.A5")


def filing_texts(idx: dict) -> dict:
    """Fetch the main document, the Offer to Purchase and press releases."""
    docs = [d for d in idx["docs"] if re.search(r"\.(htm|html|txt)$", d["url"], re.I)
            and "complete submission" not in d["desc"].lower()]
    out = {"main": "", "offer": "", "press": ""}
    if not docs:
        return out
    out["main"] = html_text(sec_get(docs[0]["url"]))
    offer = next((d for d in docs[1:] if _is_offer_doc(d)), None)
    if offer:
        out["offer"] = html_text(sec_get(offer["url"]))
    for d in [d for d in docs[1:] if _is_press_release(d)][:2]:
        out["press"] += "\n" + html_text(sec_get(d["url"]))
    # Small amendments sometimes put everything in unlabeled EX-99 exhibits.
    if not out["offer"] and not out["press"]:
        for d in docs[1:3]:
            if d["type"].upper().startswith("EX-99"):
                out["press"] += "\n" + html_text(sec_get(d["url"]))
    return out


# --------------------------------------------------------------------------- extraction
MONTHS = ("January|February|March|April|May|June|July|August|September|"
          "October|November|December")
DATE_RE = rf"(?i:{MONTHS})\s+\d{{1,2}},?\s+\d{{4}}"
MONEY = r"(?:US)?\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?)"
PER_SH = r"per (?:(?:Common|Ordinary|common|ordinary|Class [A-Z]|American Depositary) )?(?:[Ss]hares?|ADS|[Uu]nit)"


def _money(s: str) -> float:
    return float(s.replace(",", ""))


def _date(s: str) -> date | None:
    s = re.sub(r"\s+", " ", s.replace(",", ", ")).replace(" ,", ",")
    s = re.sub(r",\s+", ", ", s)
    for fmt in ("%B %d, %Y",):
        try:
            return datetime.strptime(s.title(), fmt).date()
        except ValueError:
            pass
    return None


def extract(texts: dict, form: str) -> dict:
    main, offer, press = texts["main"], texts["offer"], texts["press"]
    allt = "\n".join([main, offer, press])
    flat = re.sub(r"\s+", " ", allt)
    mflat = re.sub(r"\s+", " ", main)
    info: dict = {}

    # Class of securities (from the cover page)
    m = re.search(r"([^()]{2,160}?)\s*[_\-\s]*\(\s*Title of Class(?:es)? of Securities",
                  mflat, re.I)
    if m:
        sec = re.sub(r"[_\-]{2,}", " ", m.group(1))
        sec = re.split(r"\(Name of (?:Filing )?Persons?.*?\)|\)\s", sec)[-1]
        sec = re.sub(r"\s+", " ", sec).strip(" ,;:.\u200b")
        # Garbled cover pages (several classes run together) -> drop.
        if len(sec) <= 110 and sec.lower().count("stock") <= 1 and not sec[:1].islower():
            info["security"] = sec[:90]

    sec_l = info.get("security", "").lower()
    if re.search(r"option|warrant|restricted stock unit|\brsu", sec_l):
        info["kind"] = "EMPLOYEE OPTIONS/WARRANTS (not tradable stock)"
    elif re.search(r"preferred|depositary shares|notes?\b|debentures?|bonds?", sec_l):
        info["kind"] = "PREFERRED / DEBT (not common stock)"

    # Offer price: Dutch auction range first, then fixed price.
    dutch = [
        rf"not (?:greater|more) than {MONEY}\s*(?:per [Ss]hare)?\s*(?:nor|or|and not) less than {MONEY}",
        rf"not less than {MONEY}\s*(?:per [Ss]hare)?\s*(?:nor|and not|or) (?:greater|more) than {MONEY}",
        rf"price range of {MONEY}\s*to {MONEY}",
        rf"prices? (?:specified by [^.]{{0,60}}?)?(?:of )?not less than {MONEY}\s*and not (?:greater|more) than {MONEY}",
    ]
    for pat in dutch:
        m = re.search(pat, flat, re.I)
        if m:
            a, b = sorted([_money(m.group(1)), _money(m.group(2))])
            info["price_low"], info["price_high"] = a, b
            info["dutch"] = True
            break
    if "dutch" not in info:
        fixed = [
            rf"(?:at|for) a (?:purchase |cash |offer )?price (?:of|equal to) (?:\(i\) )?{MONEY}\s*(?:in cash )?{PER_SH}",
            rf"(?:at|for) {MONEY}\s*(?:in cash )?{PER_SH}",
            rf"(?:purchase|offer) price (?:of|is) (?:\(i\) )?{MONEY}\s*{PER_SH}",
            rf"{MONEY}\s*{PER_SH}[^.]{{0,40}}net to the seller",
            rf"for {MONEY}\s*(?:in cash )?{PER_SH}",
        ]
        for src in (mflat, flat):
            for pat in fixed:
                m = re.search(pat, src)
                if m:
                    info["price"] = _money(m.group(1))
                    break
            if "price" in info:
                break
    if "price" not in info and "dutch" not in info:
        # Closed-end / interval funds: price set at (a % of) net asset value.
        m = re.search(r"(?:price|cash) (?:equal to|at) (?:(\d{2,3}(?:\.\d+)?)% of )?(?:the )?"
                      r"net asset value", flat, re.I)
        if m:
            info["nav_pct"] = float(m.group(1)) if m.group(1) else 100.0
            n = re.search(rf"(?:net asset value|NAV) per (?:Common )?[Ss]hare[^.]{{0,60}}?"
                          rf"(?:was|of) {MONEY}", flat, re.I)
            if n:
                info["nav"] = _money(n.group(1))
    if "price" not in info and "dutch" not in info and "nav_pct" not in info and \
            re.search(r"\bexchange offer\b|offers? to exchange", mflat[:20000], re.I):
        info["exchange"] = True
    if "price" in info or "dutch" in info:
        # Flag non-cash or contingent consideration (e.g. CVRs, stock).
        around = flat[:20000]
        if re.search(r"contingent value right|\bCVR\b", around, re.I):
            info["cvr"] = True
        if re.search(r"per (?:share|Share)[^.]{0,80}\b(?:plus|and)\b[^.]{0,40}"
                     r"(?:ordinary shares|shares of common stock|American Depositary)",
                     around):
            info["stock_part"] = True

    # Shares sought
    m = re.search(r"(?:offers?|offering|tender offer|Offer) (?:by [^.]{0,80}?)?to "
                  r"(?:purchase|acquire|buy) (?:for cash )?all (?:of )?(?:the )?"
                  r"(?:issued and )?outstanding (?:shares|ordinary shares|common|"
                  r"American Depositary|Shares)", flat[:30000], re.I)
    if m:
        info["all_shares"] = True
    m = re.search(r"(?:purchase|repurchase|buy|acquire)\s+(?:up to\s+)?"
                  r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)? million)\s+"
                  r"(?:of (?:its|the Company's|our) )?(?:outstanding )?"
                  r"(?:shares|[Ss]hares|common shares|ordinary shares|units)",
                  flat[:40000])
    if m:
        s = m.group(1)
        info["shares"] = int(float(s.split()[0]) * 1e6) if "million" in s \
            else int(s.replace(",", ""))
    m = re.search(rf"(?:up to|aggregate purchase price (?:of|not exceeding) (?:up to )?)\s*{MONEY}\s*"
                  r"(million|billion)?\s*(?:in value|of (?:its|our|the Company's) |of [Ss]hares)",
                  flat[:40000], re.I)
    if m:
        mult = {"million": 1e6, "billion": 1e9}.get((m.group(2) or "").lower(), 1)
        info["dollar_cap"] = _money(m.group(1)) * mult
    m = re.search(r"there were\s+(\d{1,3}(?:,\d{3})+)\s+(?:shares|[Ss]hares|ordinary)"
                  r"[^.]{0,80}?(?:issued and )?outstanding", flat, re.I) or \
        re.search(r"(\d{1,3}(?:,\d{3})+)\s+(?:shares|[Ss]hares)[^.]{0,60}?"
                  r"(?:were )?(?:issued and )?outstanding", flat[:60000])
    if m:
        info["outstanding"] = int(m.group(1).replace(",", ""))

    # Expiration date: an extension in this filing wins over the original date.
    # Gaps allow periods: times are written "5:00 p.m.".
    ext = re.search(rf"(?:extend\w*|extension)(?:(?!\. [A-Z]).){{0,250}}?"
                    rf"(?:to|until|through|on)(?:(?!\. [A-Z]).){{0,90}}?({DATE_RE})", flat, re.I)
    if ext and "/A" in form:
        info["expires"] = _date(ext.group(1))
        info["extended"] = True
    if not info.get("expires"):
        # Offer to Purchase cover first (most reliable), then press, then main.
        # The gap allows periods because times are written "5:00 P.M.".
        for src in (offer, press, main):
            src = re.sub(r"\s+", " ", src)
            m = re.search(rf"expire[sd]?\b.{{0,140}}?({DATE_RE})", src, re.I) or \
                re.search(rf"Expiration (?:Date|Time).{{0,120}}?({DATE_RE})", src, re.I)
            if m:
                info["expires"] = _date(m.group(1))
                break

    # Odd-lot priority: holders of fewer than 100 shares bought first.
    if re.search(r"odd[ -]?lot", flat, re.I) and \
            re.search(r"fewer than (?:100|one hundred) [Ss]hares", flat):
        info["odd_lot"] = True
    elif re.search(r"fewer than (?:100|one hundred) [Ss]hares[^.]{0,200}"
                   r"(?:first|priority|before|without regard to (?:the )?pro ?ration)",
                   flat, re.I):
        info["odd_lot"] = True

    # Final results / termination
    m = re.search(r"final amendment reporting the results of the tender offer"
                  r"[\s:.]*(.{0,8})", mflat, re.I)
    if m and re.search(r"☒|\[\s*[xX]\s*\]|ý|þ|■|☑|✔|✓|\bx\b|\bX\b", m.group(1)):
        info["final"] = True
    if re.search(r"(?:expired|terminated)[^.]{0,200}(?:accepted for (?:purchase|payment)|"
                 r"purchased|validly tendered)", flat, re.I) and "/A" in form:
        info["final"] = True
    if "/A" in form:
        for m in re.finditer(r"(?:terminated|withdrew) (?:the|its) (?:tender |exchange )?offer"
                             r"|\b(?:the )?(?:tender |exchange )?offer (?:was|has been|had been|is) "
                             r"(?:terminated|withdrawn)", flat, re.I):
            before = flat[max(0, m.start() - 60):m.start()].lower()
            if not re.search(r"period|right|may|might|could|would|if |to |agreement", before):
                info["terminated"] = True
                break
    if "/A" in form:
        m = re.search(r"(\d{1,3}(?:,\d{3})+)\s+(?:shares|[Ss]hares)[^.]{0,80}?"
                      r"(?:were|have been|had been) (?:purchased|accepted for "
                      r"(?:purchase|payment)|(?:validly |properly )?tendered)", flat) or \
            re.search(r"(?:accepted for (?:purchase|payment)|purchased)[^.]{0,40}?"
                      r"(?:a total of |an aggregate of )(\d{1,3}(?:,\d{3})+)\s+[Ss]hares", flat)
        if m:
            info["result_shares"] = int(m.group(1).replace(",", ""))
        if re.search(r"\b(?:was|were|is) over-?subscribed|oversubscription", flat, re.I):
            info["oversubscribed"] = True
        if re.search(r"\b(?:offer|Offer|tender offer) (?:has )?expired", flat):
            info["expired"] = True
    if "/A" in form:
        m = re.search(rf"(?:increas|decreas|amend|chang)\w* the (?:offer |purchase |cash )?price"
                      rf"[^.]{{0,100}}?to {MONEY}", flat, re.I)
        if m:
            info["price_change"] = _money(m.group(1))
    if re.search(r"mini[- ]tender", flat, re.I):
        info["mini_hint"] = True
    if info.get("shares") and info.get("outstanding") and \
            info["shares"] < 0.05 * info["outstanding"]:
        info["under_5pct"] = True
    return info


# --------------------------------------------------------------------------- alert
FORM_LABEL = {
    "SC TO-C": "ANNOUNCED (offer not open yet)",
    "SC TO-I": "NEW BUYBACK TENDER",
    "SC TO-T": "NEW TAKEOVER TENDER",
    "SC TO-I/A": "BUYBACK UPDATE",
    "SC TO-T/A": "TAKEOVER UPDATE",
    "SC 14D9": "TARGET'S RESPONSE",
    "SC 14D9/A": "TARGET UPDATE",
    "SC14D9C": "TARGET COMMUNICATION",
}


def money(v: float) -> str:
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.2f}M"
    if v != round(v, 2):
        return f"${v:,.4f}".rstrip("0")
    return f"${v:,.2f}"


def business_days_until(d: date, today: date) -> int:
    n, cur = 0, today
    while cur < d:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def build_alert(f: dict, idx: dict, info: dict,
                test_prefix: str = "", prior: dict | None = None) -> dict:
    prior = prior or {}
    form = idx["form"] or f["form"]
    subj = f["subject"]
    ticker = f["ticker"]
    buyer = next((c for c in idx["companies"] if c["role"] in ("Filed by", "Filer")),
                 None)
    issuer_offer = form.startswith("SC TO-I") or (buyer and buyer["cik"] == subj["cik"])

    lines = [f"{ticker} · {subj['name']}"]
    if form.startswith("SC TO-T") or form.startswith("SC 14D9") or form == "SC14D9C":
        if buyer and buyer["cik"] != subj["cik"]:
            lines.append(f"Buyer: {buyer['name']}")
    elif issuer_offer:
        lines.append("Buyer: the company itself (buyback)")
    if info.get("security"):
        lines.append(f"Security: {info['security']}")
    if info.get("kind"):
        lines.append(f"⚠ {info['kind']}")

    offer_px = None
    if info.get("dutch"):
        offer_px = info["price_low"]
        lines.append(f"Offer: Dutch auction {money(info['price_low'])}–"
                     f"{money(info['price_high'])}/sh")
    elif info.get("price"):
        offer_px = info["price"]
        lines.append(f"Offer: {money(info['price'])}/sh")
    elif info.get("nav_pct"):
        s = f"Offer: {info['nav_pct']:g}% of NAV (fund)"
        if info.get("nav"):
            s += f"; NAV was {money(info['nav'])}"
            offer_px = round(info["nav"] * info["nav_pct"] / 100, 4)
            s += f" → ≈{money(offer_px)}"
        lines.append(s)
    elif info.get("exchange"):
        lines.append("Offer: EXCHANGE for other securities (not cash) – check filing")
    else:
        lines.append("Offer price: not found in filing – check filing")
    if info.get("cvr"):
        lines.append("  + contingent value right (CVR) mentioned")
    if info.get("stock_part"):
        lines.append("  + part paid in stock (check filing)")

    if info.get("kind"):
        pass  # share counts for options/preferred programs aren't useful here
    elif info.get("all_shares"):
        lines.append("Seeking: ALL outstanding shares")
    elif info.get("dollar_cap"):
        s = f"Seeking: up to {money(info['dollar_cap'])} of shares"
        if info.get("shares"):
            s += f" (≈{info['shares']:,} sh"
            if info.get("outstanding"):
                s += f", {info['shares'] / info['outstanding'] * 100:.1f}% of {info['outstanding']:,}"
            s += ")"
        lines.append(s)
    elif info.get("shares"):
        s = f"Seeking: up to {info['shares']:,} sh"
        if info.get("outstanding"):
            s += f" ({info['shares'] / info['outstanding'] * 100:.1f}% of " \
                 f"{info['outstanding']:,})"
        lines.append(s)

    if info.get("expires"):
        e = info["expires"]
        tag = " (EXTENDED)" if info.get("extended") else ""
        lines.append(f"Expires: {e:%a %b %-d, %Y}{tag}")

    partial = not info.get("all_shares")
    odd = info.get("odd_lot") and partial
    if odd:
        lines.append("Odd-lot priority: YES (<100 sh bought in full)")
    elif info.get("all_shares"):
        lines.append("Odd-lot priority: n/a (offer for all shares)")
    elif "/A" in form and prior.get("odd_lot"):
        odd = True
        lines.append("Odd-lot priority: YES (per original offer)")
    elif "/A" in form:
        lines.append("Odd-lot priority: not restated in this update")
    else:
        lines.append("Odd-lot priority: not found")


    if info.get("under_5pct") or info.get("mini_hint"):
        lines.append("Possible MINI-TENDER (<5%) – often priced BELOW market")
    if info.get("result_shares"):
        acc_t = idx.get("accepted")
        done = info.get("final") or info.get("expired") or bool(
            acc_t and info.get("expires") and info["expires"] < acc_t.date())
        s = (f"Result: {info['result_shares']:,} sh tendered" if done
             else f"Tendered so far: {info['result_shares']:,} sh")
        if info.get("shares") and not info.get("all_shares"):
            pct = info["result_shares"] / info["shares"] * 100
            s += f" ({pct:.0f}% of sought)"
        lines.append(s)
    if info.get("oversubscribed"):
        lines.append("OVERSUBSCRIBED → prorated (odd lots bought in full if offered)")
    if info.get("final"):
        lines.append("FINAL RESULTS filed")
    if info.get("terminated"):
        lines.append("Offer TERMINATED/withdrawn")

    acc_t = idx.get("accepted")
    if acc_t:
        lines.append(f"Filed: {acc_t:%a %b %-d %-I:%M %p} ET")

    oddlot_trade = bool(odd and not info.get("final") and not info.get("terminated")
                        and not info.get("expired")
                        and offer_px)
    label = FORM_LABEL.get(form, form)
    if info.get("final"):
        label = "RESULTS"
    elif info.get("terminated"):
        label = "TERMINATED"
    elif info.get("price_change"):
        label = "PRICE CHANGE"
    elif info.get("extended"):
        label = "EXTENDED"
    title = f"{test_prefix}{label}: {ticker}"
    if offer_px:
        title += f" @ {money(offer_px)}" + ("+" if info.get("dutch") else "")
    if oddlot_trade:
        title = f"{test_prefix}ODD-LOT TRADE · " + title[len(test_prefix):]

    if info.get("kind"):
        oddlot_trade = False
    if info.get("kind") or info.get("exchange"):
        prio = 2
    elif oddlot_trade and form in ("SC TO-I", "SC TO-T"):
        prio = 5   # new odd-lot offer (rare: 4 in all of Q3 2026)
    elif oddlot_trade or form in ("SC TO-I", "SC TO-T"):
        prio = 4
    elif info.get("final"):
        prio = 2
    else:
        prio = 3
    tags = ["moneybag"] if oddlot_trade else ["page_facing_up"]
    chart = f"https://finance.yahoo.com/quote/{urllib.parse.quote(ticker)}"
    return {
        "title": title, "message": "\n".join(lines), "priority": prio,
        "tags": tags, "click": idx["index"],
        "actions": [{"action": "view", "label": "Filing", "url": idx["index"]},
                    {"action": "view", "label": "Chart", "url": chart}],
        "odd_lot_trade": oddlot_trade, "offer_price": offer_px,
    }


# --------------------------------------------------------------------------- state
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True, default=str))
    tmp.replace(path)


def subject_of(f: dict) -> dict | None:
    """The subject company (the stock being tendered for), if it has a ticker."""
    subs = [c for c in f["companies"] if c["role"] == "Subject"] or f["companies"]
    for c in subs:
        t = tickers().get(c["cik"])
        if t:
            return {**c, "ticker": t}
    return None


TERM_KEYS = ("price", "price_low", "price_high", "dutch", "shares", "exchange",
             "outstanding", "all_shares", "nav_pct", "nav", "dollar_cap")


def seed_from_original(subject_cik: int, form: str, before: date) -> dict:
    """For an update to an offer we never saw (e.g. the tracker started while
    it was open), read the original SC TO-I / SC TO-T from EDGAR."""
    base = "SC TO-I" if form.startswith("SC TO-I") else "SC TO-T"
    try:
        sub = json.loads(sec_get(
            f"https://data.sec.gov/submissions/CIK{subject_cik:010d}.json"))
    except Exception as e:  # noqa: BLE001
        log(f"could not read submissions for {subject_cik}: {e}")
        return {}
    r = sub["filings"]["recent"]
    forms = [base] if not form.startswith("SC 14D9") else ["SC TO-T", "SC TO-I"]
    for i in range(len(r["form"])):
        if r["form"][i] in forms and r["filingDate"][i] <= before.isoformat() and \
                r["filingDate"][i] >= (before - timedelta(days=180)).isoformat():
            acc = r["accessionNumber"][i]
            url = (f"https://www.sec.gov/Archives/edgar/data/{subject_cik}/"
                   f"{acc.replace('-', '')}/{acc}-index.htm")
            try:
                idx = parse_index(url)
                info = extract(filing_texts(idx), idx["form"])
            except Exception as e:  # noqa: BLE001
                log(f"could not read original offer {url}: {e}")
                return {}
            seed = {k: info[k] for k in TERM_KEYS if k in info}
            seed["odd_lot"] = bool(info.get("odd_lot") and not info.get("all_shares"))
            if info.get("expires"):
                seed["expires"] = str(info["expires"])
            seed["original"] = url
            log(f"seeded terms from original offer {url}: {seed}")
            return seed
    return {}


def process(f: dict, offers: dict, send: bool, test_prefix: str = "") -> dict | None:
    subj = subject_of(f)
    if not subj:
        log(f"skip {f['acc']} {f['form']}: subject has no ticker "
            f"({', '.join(c['name'] for c in f['companies'])})")
        return None
    f["subject"], f["ticker"] = subj, subj["ticker"]
    idx = parse_index(f["index"])
    # Prefer the index page's company list (has roles for every party).
    if idx["companies"]:
        f["companies"] = idx["companies"]
        s2 = subject_of(f)
        if s2:
            f["subject"], f["ticker"] = s2, s2["ticker"]
    form = idx["form"] or f["form"]
    info = extract(filing_texts(idx), form)
    if "-P" in f["ticker"] and "prefer" not in info.get("security", "").lower():
        log(f"skip {f['acc']}: only listed security is preferred ({f['ticker']}); "
            "the tendered shares are not exchange-traded")
        return None
    key = f"{f['subject']['cik']}"
    filed = (idx.get("accepted") or datetime.now(ET_TZ)).date()
    if key not in offers and ("/A" in form or form.startswith("SC 14D9")):
        seed = seed_from_original(f["subject"]["cik"], form, filed)
        if seed:
            offers[key] = {**seed, "ticker": f["ticker"], "name": f["subject"]["name"],
                           "index": seed["original"], "seen": str(filed)}
    prior = offers.get(key, {})
    # A date before the filing is stale (an earlier offer quoted in the text),
    # except in final results, which report an expiry that has passed.
    if info.get("expires") and not info.get("final") and \
            info["expires"] < filed - timedelta(days=1):
        info.pop("expires")
        info.pop("extended", None)
    if info.get("expires") and info.get("final") and \
            not (filed - timedelta(days=30) <= info["expires"] <= filed + timedelta(days=1)):
        info.pop("expires")
    if "/A" in form or form.startswith("SC 14D9") or form == "SC14D9C":
        # Updates often quote numbers that aren't the offer terms; prefer the
        # terms read from the original offer, unless a price change is stated.
        for k in TERM_KEYS:
            if k in prior:
                if k == "price" and "exchange" in info:
                    info.pop("exchange")
                info[k] = prior[k]
            elif k in ("shares", "outstanding") and "/A" in form:
                info.pop(k, None)
        if not info.get("expires") and prior.get("expires"):
            info["expires"] = date.fromisoformat(prior["expires"])
        if info.get("price_change"):
            info["price"] = info["price_change"]
            for k in ("price_low", "price_high", "dutch"):
                info.pop(k, None)
    alert = build_alert(f, idx, info, test_prefix, prior)
    terms = {k: info[k] for k in TERM_KEYS if k in info}
    log(f"ALERT {f['acc']}: {alert['title']}\n{alert['message']}")
    if send:
        ntfy_send(alert["title"], alert["message"], alert["priority"], alert["tags"],
                  alert["click"], alert["actions"])

    # Remember open offers (odd-lot flag, price, expiry) for later updates and
    # the expiry reminder (reminders only for odd-lot offers).
    o = offers.get(key, {})
    if info.get("final") or info.get("terminated"):
        offers.pop(key, None)
    else:
        o.update(terms)
        o.update({"ticker": f["ticker"], "name": f["subject"]["name"],
                  "index": idx["index"],
                  "odd_lot": bool(o.get("odd_lot") or alert["odd_lot_trade"]),
                  "seen": datetime.now(ET_TZ).date().isoformat()})
        if alert["offer_price"]:
            o["offer_price"] = alert["offer_price"]
        if info.get("expires"):
            if o.get("expires") != str(info["expires"]):
                o["reminded"] = False
            o["expires"] = str(info["expires"])
        offers[key] = o
    return {"acc": f["acc"], "ticker": f["ticker"], "form": idx["form"],
            "title": alert["title"], "priority": alert["priority"],
            "info": {k: str(v) for k, v in info.items()},
            "time": datetime.now(ET_TZ).isoformat()}


def send_reminders(offers: dict, send: bool) -> None:
    today = datetime.now(ET_TZ).date()
    for key, o in list(offers.items()):
        if not o.get("expires"):
            # forget offers with no known expiry after 90 days
            if o.get("seen", "9999") < str(today - timedelta(days=90)):
                offers.pop(key)
            continue
        exp = date.fromisoformat(o["expires"])
        if exp < today:
            offers.pop(key)
            continue
        days = business_days_until(exp, today)
        if o.get("odd_lot") and days <= REMIND_BUSINESS_DAYS and not o.get("reminded"):
            lines = [f"{o['ticker']} · {o['name']}",
                     f"Offer expires {exp:%a %b %-d} ({days} business day(s) left).",
                     "Brokers usually need instructions BEFORE the official deadline."]
            if o.get("offer_price"):
                lines.append(f"Offer: {money(o['offer_price'])}/sh")
            lines.append("Check the current price vs. the offer, and the latest filing.")
            if send:
                ntfy_send(f"REMINDER odd-lot deadline: {o['ticker']}", "\n".join(lines),
                          4, ["alarm_clock"], o["index"],
                          [{"action": "view", "label": "Filing", "url": o["index"]}])
            log("REMINDER " + " | ".join(lines))
            o["reminded"] = True


def run_once(send: bool) -> None:
    seen = load_json(SEEN_FILE, None)
    offers = load_json(OFFERS_FILE, {})
    filings = poll_feed()
    now = datetime.now(timezone.utc)
    if seen is None:
        save_json(SEEN_FILE, {f["acc"]: now.isoformat() for f in filings})
        log(f"First run: recorded {len(filings)} existing filings as baseline; "
            "no alerts sent.")
        return
    new = [f for f in filings if f["acc"] not in seen]
    new.sort(key=lambda f: f.get("updated", ""))
    log(f"{len(filings)} filings in feed, {len(new)} new")
    for f in new:
        try:
            rec = process(f, offers, send)
            if rec:
                with ALERT_LOG.open("a") as fh:
                    fh.write(json.dumps(rec) + "\n")
        except urllib.error.HTTPError as e:
            if e.code == 404:  # index not published yet; retry next run
                log(f"{f['acc']} not available yet (404); will retry")
                continue
            raise
        seen[f["acc"]] = now.isoformat()
        save_json(SEEN_FILE, seen)  # save as we go: no double alerts on crash
    send_reminders(offers, send)
    cutoff = now - timedelta(days=SEEN_KEEP_DAYS)
    seen = {k: v for k, v in seen.items() if datetime.fromisoformat(v) >= cutoff}
    save_json(SEEN_FILE, seen)
    save_json(OFFERS_FILE, offers)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-send", action="store_true", help="print alerts only")
    ap.add_argument("--test-filing", metavar="INDEX_URL",
                    help="process one past filing (-index.htm URL) as a [TEST] alert")
    args = ap.parse_args()
    send = not args.no_send

    if args.test_filing:
        acc = re.search(r"(\d{10}-\d{2}-\d{6})", args.test_filing).group(1)
        idx = parse_index(args.test_filing)
        f = {"acc": acc, "form": idx["form"], "index": args.test_filing,
             "companies": idx["companies"]}
        rec = process(f, {}, send, test_prefix="[TEST] ")
        print(json.dumps(rec, indent=1, default=str))
        return

    health = load_json(HEALTH_FILE, {"fails": 0, "last_trouble_alert": None})
    try:
        run_once(send)
        health["fails"] = 0
    except Exception as e:  # noqa: BLE001
        health["fails"] = health.get("fails", 0) + 1
        log(f"run failed ({health['fails']} in a row): {e}\n{traceback.format_exc()}")
        last = health.get("last_trouble_alert")
        recent = last and datetime.now(timezone.utc) - datetime.fromisoformat(last) \
            < timedelta(hours=6)
        if health["fails"] >= 3 and not recent and send:
            try:
                ntfy_send("Tender tracker having trouble",
                          f"{health['fails']} failed checks in a row. Last error: "
                          f"{str(e)[:200]}", 3, ["warning"])
                health["last_trouble_alert"] = datetime.now(timezone.utc).isoformat()
            except Exception:  # noqa: BLE001
                pass
        save_json(HEALTH_FILE, health)
        sys.exit(1)
    save_json(HEALTH_FILE, health)


if __name__ == "__main__":
    main()
