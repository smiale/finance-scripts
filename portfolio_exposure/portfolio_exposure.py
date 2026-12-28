#!/usr/bin/env python3
"""Calculate portfolio-level security exposure from a markdown table of ETF/stock holdings.

Reads a markdown table (Account, Ticker, Shares, Value), queries FundLens for each
unique ETF/mutual fund's holdings (first page, 500 max), distributes each fund's
invested value across its underlying holdings by weightPercent, adds direct stock
positions, and prints a markdown table of total exposure per security sorted by
% of portfolio descending.

Rate limit: FundLens throttles to 10 calls/minute, so calls are paced with a
minimum interval and 429 responses are retried. Raw API responses are cached to
disk so re-runs do not consume monthly quota.

API key: set FUNDLENS_API_KEY env var, pass --api-key, or edit API_KEY_PLACEHOLDER.
"""

import argparse
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

BASE_URL = "https://api.fundlens.io/v1"
# Replace with your key or set the FUNDLENS_API_KEY environment variable.
API_KEY_PLACEHOLDER = "YOUR_FUNDLENS_API_KEY_HERE"

MIN_CALL_INTERVAL = 6.5  # seconds between calls (10/minute -> 6s; add margin)
HOLDINGS_LIMIT = 500     # first page only, per user request
DEFAULT_CACHE_DIR = "fundlens_cache"


class RateLimiter:
    def __init__(self, min_interval):
        self.min_interval = min_interval
        self.last_call = 0.0

    def wait(self):
        now = time.monotonic()
        elapsed = now - self.last_call
        if self.last_call != 0 and elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self.last_call = time.monotonic()


def api_request(method, path, api_key, limiter, body=None, retries=4):
    """Make an authenticated request, pacing calls and retrying on 429."""
    headers = {
        "x-api-key": api_key,
        "Accept": "application/json",
        "User-Agent": "portfolio-exposure/1.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error = None
    for _ in range(retries):
        req = Request(BASE_URL + path, data=data, headers=headers, method=method)
        limiter.wait()
        try:
            with urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except HTTPError as e:
            last_error = e
            if e.code == 429:
                retry_after = None
                if e.headers:
                    retry_after = e.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else 60.0
                time.sleep(min(wait, 120.0))
                continue
            if e.code in (401, 403, 404, 402):
                # 401: unauthorized (invalid key). 403: tier not available.
                # 404: ticker not a fund with holdings. 402: quota/payment required.
                return None
            raise
    if last_error is not None:
        raise last_error
    return None


def parse_money(text):
    text = text.strip().strip("* ").replace("$", "").replace(",", "").replace("%", "")
    if text in ("", "-", "—", "–"):
        return 0.0
    return float(text)


def parse_shares(text):
    text = text.strip().replace(",", "")
    if not text or text in ("-", "—", "–"):
        return None
    return float(text)


def looks_like_separator(cells):
    return cells and all(set(c) <= set("-: ") for c in cells if c.strip())


def parse_markdown_table(text):
    """Parse the markdown holdings table.

    Returns (rows, portfolio_total) where rows is a list of dicts and
    portfolio_total is taken from a Total row if present, else None.
    """
    rows = []
    portfolio_total = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if looks_like_separator(cells):
            continue
        if len(cells) < 4:
            continue
        account = cells[0].strip("* ").lower()
        ticker = cells[1].strip("* ")
        if ticker.lower() == "ticker":
            continue  # header row
        if account == "total" or ticker.lower() == "total":
            portfolio_total = parse_money(cells[3]) if len(cells) > 3 else None
            continue
        if not ticker:
            continue
        rows.append({
            "account": cells[0].strip("* "),
            "ticker": ticker.upper(),
            "shares": parse_shares(cells[2]) if len(cells) > 2 else None,
            "value": parse_money(cells[3]) if len(cells) > 3 else 0.0,
        })
    return rows, portfolio_total


def aggregate_by_ticker(rows):
    totals = {}
    for r in rows:
        totals[r["ticker"]] = totals.get(r["ticker"], 0.0) + r["value"]
    return totals


def load_ticker_map(path):
    """Load optional ticker overrides from a JSON file.

    Values:
      - "stock"   -> treat the ticker as a direct security holding, skip fund lookup
      - any other string -> remap to that ticker for the fund lookup
    Returns {} if path is None or the file is missing.
    """
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"WARNING: could not load ticker map '{path}': {e}", file=sys.stderr)
        return {}


def classify_tickers(api_key, limiter, tickers):
    """Classify tickers via POST /securities/classify. Returns {ticker: type}.

    The classify endpoint may require a paid tier; if it is unavailable (403/402),
    return empty so every ticker is treated as unknown and we fall back to a
    per-ticker holdings lookup instead.
    """
    if not tickers:
        return {}
    try:
        data = api_request("POST", "/securities/classify", api_key, limiter,
                           body={"tickers": sorted(tickers)})
    except HTTPError:
        return {}
    result = {}
    if data:
        for entry in data.get("classifications", []):
            result[entry.get("ticker", "").upper()] = entry.get("type", "unknown")
    return result


def cache_path(cache_dir, ticker):
    return os.path.join(cache_dir, f"{ticker}.json")


def load_cache(cache_dir, ticker):
    path = cache_path(cache_dir, ticker)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_cache(cache_dir, ticker, data):
    os.makedirs(cache_dir, exist_ok=True)
    with open(cache_path(cache_dir, ticker), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def fetch_holdings(api_key, limiter, cache_dir, use_cache, ticker):
    """Return holdings list for a fund ticker (None if unavailable)."""
    if use_cache:
        cached = load_cache(cache_dir, ticker)
        if cached is not None:
            return cached
    data = api_request("GET", f"/funds/{quote(ticker)}/holdings?limit={HOLDINGS_LIMIT}&offset=0",
                       api_key, limiter)
    if data is not None:
        save_cache(cache_dir, ticker, data)
    return data


def fetch_security(api_key, limiter, cache_dir, use_cache, ticker):
    """Return security metadata for a ticker (None if unavailable)."""
    cache_key = f"sec_{ticker}"
    if use_cache:
        cached = load_cache(cache_dir, cache_key)
        if cached is not None:
            return cached
    data = api_request("GET", f"/securities/{quote(ticker)}", api_key, limiter)
    if data is not None:
        save_cache(cache_dir, cache_key, data)
    return data


def holdings_from(data):
    if not data:
        return []
    return data.get("holdings", []) or []


def compute_exposures(api_key, limiter, cache_dir, use_cache, totals, classifications,
                      ticker_map=None):
    """Distribute invested value across underlying securities, sectors, industries,
    and countries.
    """
    ticker_map = ticker_map or {}
    exposures = {}
    sector_exposure = {}
    industry_exposure = {}
    country_exposure = {}
    security_funds = {}
    sector_funds = {}
    industry_funds = {}
    country_funds = {}
    fund_meta = {}
    unresolved = []

    def add_bucket(bucket_dict, fund_map_dict, key, fund, usd):
        if not key:
            return
        bucket_dict[key] = bucket_dict.get(key, 0.0) + usd
        fund_map_dict.setdefault(key, {}).setdefault(fund, 0.0)
        fund_map_dict[key][fund] += usd

    for ticker, value in totals.items():
        override = ticker_map.get(ticker)
        if override == "stock":
            exposures[ticker] = exposures.get(ticker, 0.0) + value
            security_funds.setdefault(ticker, {}).setdefault("direct", 0.0)
            security_funds[ticker]["direct"] += value
            # Fetch security metadata for sector/industry/country.
            sec = fetch_security(api_key, limiter, cache_dir, use_cache, ticker)
            sector = (sec or {}).get("sector")
            industry = (sec or {}).get("industry")
            country = (sec or {}).get("country")
            add_bucket(sector_exposure, sector_funds, sector, "direct", value)
            add_bucket(industry_exposure, industry_funds, industry, "direct", value)
            add_bucket(country_exposure, country_funds, country, "direct", value)
            continue

        lookup_ticker = override if isinstance(override, str) else ticker
        ctype = classifications.get(ticker, "unknown")

        def distribute(fund_ticker, fund_value, data, security_info=None):
            for h in holdings_from(data):
                sticker = (h.get("ticker") or "").upper()
                if not sticker:
                    continue
                weight = h.get("weightPercent")
                if weight is None:
                    continue
                usd = fund_value * (float(weight) / 100.0)
                exposures[sticker] = exposures.get(sticker, 0.0) + usd
                security_funds.setdefault(sticker, {}).setdefault(fund_ticker, 0.0)
                security_funds[sticker][fund_ticker] += usd
                sector = h.get("sector")
                industry = h.get("industry")
                country = h.get("country")
                add_bucket(sector_exposure, sector_funds, sector, fund_ticker, usd)
                add_bucket(industry_exposure, industry_funds, industry, fund_ticker, usd)
                add_bucket(country_exposure, country_funds, country, fund_ticker, usd)

        if ctype == "security":
            exposures[ticker] = exposures.get(ticker, 0.0) + value
            security_funds.setdefault(ticker, {}).setdefault("direct", 0.0)
            security_funds[ticker]["direct"] += value
            sec = fetch_security(api_key, limiter, cache_dir, use_cache, ticker)
            sector = (sec or {}).get("sector")
            industry = (sec or {}).get("industry")
            country = (sec or {}).get("country")
            add_bucket(sector_exposure, sector_funds, sector, "direct", value)
            add_bucket(industry_exposure, industry_funds, industry, "direct", value)
            add_bucket(country_exposure, country_funds, country, "direct", value)
        elif ctype == "fund":
            data = fetch_holdings(api_key, limiter, cache_dir, use_cache, lookup_ticker)
            if data:
                fund_meta[ticker] = {
                    "asOfDate": data.get("asOfDate"),
                    "filingDate": data.get("filingDate"),
                    "totalHoldings": data.get("totalHoldings"),
                }
                distribute(ticker, value, data)
            else:
                unresolved.append(ticker)
        else:  # unknown: attempt holdings once as a safety net
            data = fetch_holdings(api_key, limiter, cache_dir, use_cache, lookup_ticker)
            if data and holdings_from(data):
                fund_meta[ticker] = {
                    "asOfDate": data.get("asOfDate"),
                    "filingDate": data.get("filingDate"),
                    "totalHoldings": data.get("totalHoldings"),
                }
                distribute(ticker, value, data)
            else:
                exposures[ticker] = exposures.get(ticker, 0.0) + value
                security_funds.setdefault(ticker, {}).setdefault("direct", 0.0)
                security_funds[ticker]["direct"] += value
                sec = fetch_security(api_key, limiter, cache_dir, use_cache, ticker)
                sector = (sec or {}).get("sector")
                industry = (sec or {}).get("industry")
                country = (sec or {}).get("country")
                add_bucket(sector_exposure, sector_funds, sector, "direct", value)
                add_bucket(industry_exposure, industry_funds, industry, "direct", value)
                add_bucket(country_exposure, country_funds, country, "direct", value)
    
    return {
        "exposures": exposures,
        "sector_exposure": sector_exposure,
        "industry_exposure": industry_exposure,
        "country_exposure": country_exposure,
        "security_funds": security_funds,
        "sector_funds": sector_funds,
        "industry_funds": industry_funds,
        "country_funds": country_funds,
        "fund_meta": fund_meta,
        "unresolved": unresolved,
    }


def fund_pct_str(fund_map, total):
    """Format fund ownership as 'TICKER (X.XX%)' sorted by % desc."""
    if not fund_map or not total:
        return "-"
    items = sorted(fund_map.items(), key=lambda kv: kv[1], reverse=True)
    parts = []
    for fund, usd in items:
        pct = usd / total * 100.0
        parts.append(f"{fund} ({pct:.2f}%)")
    return ", ".join(parts)


def build_report(result, portfolio_total):
    """Build a structured report with multiple exposure tables."""
    exposures = result["exposures"]
    security_funds = result["security_funds"]
    sector_exposure = result["sector_exposure"]
    sector_funds = result["sector_funds"]
    industry_exposure = result["industry_exposure"]
    industry_funds = result["industry_funds"]
    country_exposure = result["country_exposure"]
    country_funds = result["country_funds"]

    def sort_rows(d):
        rows = []
        for key, usd in d.items():
            pct = (usd / portfolio_total * 100.0) if portfolio_total else 0.0
            rows.append({"key": key, "usd": usd, "pct": pct})
        rows.sort(key=lambda r: r["pct"], reverse=True)
        return rows

    return {
        "portfolio_total": portfolio_total,
        "security_rows": sort_rows(exposures),
        "security_funds": security_funds,
        "sector_rows": sort_rows(sector_exposure),
        "sector_funds": sector_funds,
        "industry_rows": sort_rows(industry_exposure),
        "industry_funds": industry_funds,
        "country_rows": sort_rows(country_exposure),
        "country_funds": country_funds,
    }


def render_markdown(report, portfolio_total):
    lines = []
    pt = report["portfolio_total"]

    def table(title, rows, funds_map):
        lines.append(f"## {title}")
        lines.append("")
        lines.append("| Category | Exposure ($) | % of Portfolio | Owned By |")
        lines.append("|---|---:|---:|---|")
        for r in rows:
            owners = fund_pct_str(funds_map.get(r["key"], {}), r["usd"])
            lines.append(f"| {r['key']} | {r['usd']:,.2f} | {r['pct']:.2f} | {owners} |")
        lines.append("")

    lines.append("# Portfolio Exposure Report")
    lines.append("")

    # Security table (sorted by % desc)
    lines.append("## Security Exposure")
    lines.append("")
    lines.append("| Security | Exposure ($) | % of Portfolio | Owned By |")
    lines.append("|---|---:|---:|---|")
    for r in report["security_rows"]:
        owners = fund_pct_str(report["security_funds"].get(r["key"], {}), r["usd"])
        lines.append(f"| {r['key']} | {r['usd']:,.2f} | {r['pct']:.2f} | {owners} |")
    total_usd = sum(r["usd"] for r in report["security_rows"])
    total_pct = (total_usd / pt * 100.0) if pt else 0.0
    lines.append(f"| **Total identified** | **{total_usd:,.2f}** | **{total_pct:.2f}** | |")
    lines.append(f"| **Portfolio total** | **{pt:,.2f}** | **100.00** | |")
    lines.append("")

    table("Sector Exposure", report["sector_rows"], report["sector_funds"])
    table("Industry Exposure", report["industry_rows"], report["industry_funds"])
    table("Country Exposure", report["country_rows"], report["country_funds"])
    return "\n".join(lines) + "\n"


def write_raw_dump(cache_dir, fund_meta):
    """Write a combined record of all raw responses fetched this run."""
    os.makedirs(cache_dir, exist_ok=True)
    snapshot = {"funds": fund_meta}
    with open(os.path.join(cache_dir, "_raw_holdings_index.json"), "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compute portfolio security exposure from ETF/stock holdings via FundLens.")
    parser.add_argument("infile", nargs="?", help="Input markdown file (default: stdin)")
    parser.add_argument("--output", "-o", help="Output markdown file (default: stdout)")
    parser.add_argument("--api-key", help="FundLens API key (or set FUNDLENS_API_KEY)")
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR,
                        help=f"Directory for cached raw API responses (default: {DEFAULT_CACHE_DIR})")
    parser.add_argument("--no-cache", action="store_true",
                        help="Ignore on-disk cache and refetch from the API")
    parser.add_argument("--refresh-cache", action="store_true",
                        help="Refetch from the API and overwrite the cache")
    parser.add_argument("--ticker-map", default=None,
                        help="JSON file mapping tickers to overrides (e.g. {\"OLDTICKER\": \"stock\"})")
    args = parser.parse_args(argv)

    api_key = args.api_key or os.environ.get("FUNDLENS_API_KEY") or API_KEY_PLACEHOLDER
    if api_key == API_KEY_PLACEHOLDER:
        print("WARNING: no FundLens API key provided (set FUNDLENS_API_KEY or --api-key).",
              file=sys.stderr)

    if args.infile:
        with open(args.infile, "r", encoding="utf-8") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    rows, portfolio_total = parse_markdown_table(text)
    if not rows:
        print("No holdings rows parsed from input.", file=sys.stderr)
        return 1

    totals = aggregate_by_ticker(rows)
    if portfolio_total is None:
        portfolio_total = sum(totals.values())

    limiter = RateLimiter(MIN_CALL_INTERVAL)
    use_cache = not args.no_cache
    ticker_map = load_ticker_map(args.ticker_map)

    classifications = classify_tickers(api_key, limiter, totals.keys())
    result = compute_exposures(
        api_key, limiter, args.cache_dir, use_cache, totals, classifications,
        ticker_map)

    report = build_report(result, portfolio_total)
    out = render_markdown(report, portfolio_total)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(out)
    else:
        sys.stdout.write(out)

    if result["unresolved"]:
        print(f"WARNING: could not map {len(result['unresolved'])} ticker(s): {', '.join(result['unresolved'])}",
              file=sys.stderr)

    # Record raw data pointers so the user can inspect cached responses later.
    write_raw_dump(args.cache_dir, result["fund_meta"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
