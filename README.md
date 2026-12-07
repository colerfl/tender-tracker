# Tender Offer Tracker

Watches SEC EDGAR for tender-offer filings where the stock being bought trades on
an exchange, and pushes each one to your phone through **ntfy**: new offers
(company buybacks and takeovers), announcements, extensions, price changes, the
target company's response, results and terminations.

Each alert shows, when the filing states it:
- offer price (fixed, Dutch-auction range, or % of NAV for funds)
- how many shares or dollars are sought, and what % of the company that is
- expiry date (updated when an offer is extended)
- whether there's an **odd-lot priority** (holders of under 100 shares bought in full)
- results (shares tendered, oversubscribed), terminations, possible mini-tenders
- buttons to open the filing and a chart

**ODD-LOT TRADE** in the title means the offer is still open, is for only part of
the shares, and has an odd-lot priority clause. The tracker does **not** check the
stock price: tap **Chart** to see if the stock is below the offer price. A reminder
arrives 3 business days before such an offer expires.

## Honest limitations
- **Mini-tenders (<5% of a company) usually aren't filed on EDGAR**, so most are missed.
- Terms are read from free-form legal text by pattern matching. Anything not found
  says "not found". **Always open the filing before trading.**
- GitHub runs the schedule roughly hourly. Tender offers stay open at least 20
  business days, so a delay of up to about an hour matters little here.
- Companies without a stock ticker (non-traded funds) are skipped on purpose.

## Run locally / test
```
SEC_USER_AGENT="TenderTracker you@example.com" python3 tender.py --no-send \
  --test-filing https://www.sec.gov/Archives/edgar/data/706698/000109690626001428/0001096906-26-001428-index.htm
```
