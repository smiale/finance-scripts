# Portfolio Exposure

`portfolio_exposure.py` calculates portfolio-level security exposure from a
markdown table of ETF/stock holdings. It queries FundLens for each fund's
underlying holdings, distributes each fund's invested value across its
holdings by `weightPercent`, adds direct stock positions, and prints a
markdown table of total exposure per security sorted by % of portfolio
descending.

## Input format

Provide a markdown table with columns `Account`, `Ticker`, `Shares`, `Value`.
Optionally include a `Total` row; its value is used as the portfolio total,
otherwise the total is the sum of parsed row values.

Example (`sample_holdings.md`):

```markdown
| Account | Ticker | Shares | Value |
|---|---|---:|---:|
| Taxable | ITOT | 1,000 | $161,550.00 |
| Taxable | IXUS | 1,000 | $88,690.00 |
| Taxable | MSFT | 100 | $46,681.00 |
| IRA | ITOT | 500 | $80,775.00 |
| IRA | NVDA | 50 | $22,000.00 |
| **Total** | | | **$400,000.00** |
```

## Requirements

Python 3 only. No external dependencies (uses the standard library).

## API key

FundLens API key required - get it at https://fundlens.io/. Provide it one of:

- `FUNDLENS_API_KEY` environment variable
- `--api-key` command-line option
- Edit `API_KEY_PLACEHOLDER` in the script

Without a key, the script runs with a warning and will fail on authenticated
calls.

## Usage

Read from a file, write to stdout:

```
python3 portfolio_exposure.py sample_holdings.md
```

Read from stdin:

```
cat sample_holdings.md | python3 portfolio_exposure.py
```

Write report to a file:

```
FUNDLENS_API_KEY=[apikey] python3 portfolio_exposure.py sample_holdings.md -o report.md
```

Read from stdin and write to a file:

```
cat sample_holdings.md | python3 portfolio_exposure.py -o report.md
```

## Options

| Option | Description |
|---|---|
| `infile` | Input markdown file (default: stdin) |
| `-o, --output` | Output markdown file (default: stdout) |
| `--api-key` | FundLens API key (or set `FUNDLENS_API_KEY`) |
| `--cache-dir` | Directory for cached raw API responses (default: `fundlens_cache`) |
| `--no-cache` | Ignore on-disk cache and refetch from the API |
| `--refresh-cache` | Refetch from the API and overwrite the cache |
| `--ticker-map` | JSON file mapping tickers to overrides |

## Ticker map

A JSON file mapping tickers to overrides. Values:

- `"stock"` — treat the ticker as a direct security holding, skip fund lookup
- any other string — remap to that ticker for the fund lookup

Example:

```json
{
  "OLDTICKER": "stock",
  "LEGACY-FUND": "VTI"
}
```

Usage:

```
python3 portfolio_exposure.py holdings.md --ticker-map tickers.json
```

## Output

The report prints:

- **Security Exposure** — each underlying security, total $ exposure, % of
  portfolio, and which funds own it (sorted by % desc).
- **Sector / Industry / Country Exposure** — aggregated exposure buckets.

A `Total identified` row sums all identified exposures, and a `Portfolio total`
row shows the portfolio total (100.00%).

## Rate limiting & caching

FundLens throttles to 10 calls/minute. Calls are paced with a minimum interval,
and `429` responses are retried. Raw API responses are cached to disk under
`--cache-dir` (default `fundlens_cache`) so re-runs do not consume monthly
quota. Use `--no-cache` to refetch, or `--refresh-cache` to refetch and
overwrite the cache.

Tickers that cannot be mapped (no holdings, not a fund) are listed as
`unresolved` warnings on stderr and treated as direct holdings.

## Exit codes

- `0` — success
- `1` — no holdings rows parsed from input