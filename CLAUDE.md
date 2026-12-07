# Tender offer tracker: rules for every Claude session

This repo is separate from the owner's Form 4 tracker (github.com/colerfl/form4-tracker).
Keep the two apart: don't add Form 4 code here or tender code there.

## Non-negotiable rules (from the owner)
1. **Never lie or make anything up.** Use only verified, real data pulled from
   SEC EDGAR (or another primary source). If something wasn't checked, say so.
2. **Say plainly** when you're unsure, when something won't work, or when the data
   has gaps or delays. Don't play down limitations.
3. **Test against real past tender filings** and send the owner a sample alert
   (title prefixed `[TEST]`) before switching on any change that affects alerts.
4. The owner is new to GitHub: give click-by-click instructions for anything they
   have to do in the GitHub website or app.
5. Times shown to the owner are **US Eastern**.

## What the tracker does (`tender.py`, standard library only)
- Polls EDGAR's live "latest filings" Atom feed for `SC TO-C`, `SC TO-I(/A)`,
  `SC TO-T(/A)`, `SC 14D9(/A)`, `SC14D9C`. The feed's type filter is a prefix match,
  so exact form types are checked in code.
- Alerts only when the **Subject** company (the stock being bought) has a ticker in
  SEC's company_tickers.json. Non-traded funds are skipped (owner's decision), and so
  are subjects whose only listed ticker is a preferred class (e.g. PRIF-PD).
- Reads the main document, the Offer to Purchase exhibit and press-release exhibits.
  Extracts: price (fixed / Dutch range / % of NAV / exchange), shares or $ sought,
  expiry (extensions override), odd-lot priority clause, results, oversubscribed,
  terminated, possible mini-tender (<5%). Anything not found is shown as
  "not found" — never guessed.
- Updates (/A, 14D9) reuse the terms of the original offer (state/tender_offers.json).
  If the original was never seen, it is looked up via data.sec.gov submissions.
- Option/warrant programs and preferred/debt tenders are labelled and low priority.
- **No stock prices** (owner's decision 2026-12-07, to avoid data-licence trouble;
  Finnhub's free plan is personal-use only). The Chart button opens Yahoo Finance.
- ODD-LOT TRADE = odd-lot clause + offer for part of the shares + offer price known
  + offer still open. Reminder 3 business days before such an offer expires.
- Priorities: 5 new odd-lot offer; 4 other new offers and odd-lot updates;
  3 updates; 2 results and non-common-stock offers.
- First run with no state = baseline only, no alerts. A "having trouble" alert
  after 3 failed runs in a row (at most once per 6 hours).

## Secrets (GitHub Actions; never commit them, the repo is public)
- `NTFY_TENDER_TOPIC` (the tender ntfy topic), `SEC_USER_AGENT` ("Name email").
- State files (committed by the workflow): state/tender_seen.json,
  tender_offers.json, tender_health.json, tender_alerts.jsonl.

## Testing
```
SEC_USER_AGENT="Name email" python3 tender.py --no-send --test-filing <EDGAR -index.htm URL>
```
Reference offer (UTMD, $75, 650,000 sh, odd-lot clause, extended to Oct 27, 2026;
327,740 sh bought): https://www.sec.gov/Archives/edgar/data/706698/000109690626001428/0001096906-26-001428-index.htm
Backtest 2026-12-07: all 88 unique Q3-2026 tender filings with a ticker-listed party,
0 errors; extraction mistakes found by reading the output were fixed. Spot-checked:
odd-lot "not found" (6 offers, full text searched), result counts (4 filings).

## Known limitations (tell the owner, don't hide them)
- **Mini-tenders (<5%) usually are NOT filed on EDGAR**; only voluntarily filed ones are caught.
- Text extraction from free-form filings is pattern matching: always check the filing.
- EDGAR's live feed covers only the last few business days; if the workflow stops
  for longer, filings in the gap are missed.
- GitHub runs the 10-minute schedule roughly hourly. Tender offers stay open at
  least 20 business days, so this matters less than for Form 4s.
- Going-private (SC 13E3) filings are not watched.

## Owner's decisions (2026-12-07)
- Both issuer buybacks and third-party takeovers; all updates; mini-tenders that are on EDGAR.
- Skip non-traded funds. Label non-stock tenders, low priority. Expiry reminder: yes.
- Separate ntfy topic and separate repo from the Form 4 tracker.

## Owner's other builds (overview, 2026-12-07)
The owner runs three separate alert builds. Each has its own ntfy topic. **Don't change
one build while working on another.**
| Build | Where it lives | Schedule |
|---|---|---|
| RMT (Reverse Morris Trust) monitor | Claude scheduled task "RMT filing monitor (weekdays 7:15 AM ET)"; backup copy of its prompt + script in repo `colerfl/rmt-monitor` | Weekdays 7:15 AM ET |
| Form 4 insider-buying tracker | GitHub repo `colerfl/form4-tracker` (GitHub Actions) | ~hourly (cron every 5 min) |
| Tender offer tracker | GitHub repo `colerfl/tender-tracker` (GitHub Actions) | ~hourly (cron every 10 min) |

**ntfy topic names act like passwords: never write them into any repo file**
(these repos are public). They live only in GitHub Actions secrets and the scheduled task.
