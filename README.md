# Vietnam Fuel Prices -> Email (runs on GitHub Actions)

Emails you Petrolimex's retail fuel prices **whenever they are adjusted**,
with the change for every product in both zones (Vùng 1 and Vùng 2).
Nothing runs on your own computer.

Status page: https://tuongphanbase.github.io/fuel-price-emailer/

## How it works

- Every 30 minutes the workflow reads Petrolimex's retail price table.
- If any price differs from the **last email that went out**, it emails the
  new table with a ± column per zone (▲ red for a rise, ▼ green for a cut).
- Below the table is a chart of every product's Vùng 1 price over the last 180
  days, from `history.csv`. It needs 2 days of history. It is an inline PNG from
  `botchart.py` (shared with the other bots, original in `emailer-dashboard`),
  since Gmail removes SVG.
- The very first run sends the current table once as a starting point
  (turn this off with `SEND_ON_FIRST_RUN: "false"` in the workflow).
- If an email can't be sent (missing secrets, Gmail error), the prices are
  not marked as sent, so the next run tries again.

Fuel prices in Vietnam are adjusted on a fixed schedule (usually Thursday
afternoon), so expect roughly one email a week.

### Sources

1. **Petrolimex's own feed**: the JSON the petrolimex.com.vn home page
   loads its price table from.
2. **webgia.com's Petrolimex page** (fallback): a plain HTML copy of the
   same table.

If both fail, the run stays green and `docs/latest.json` (and the status page
and the emailer dashboard) shows "Không đọc được giá" until a later run
succeeds. Check `parse_plx_payload()` / `parse_webgia_html()` in
`fuel_price_emailer.py` if that lasts.

## Files the bot keeps

| File | What |
|---|---|
| `state/last_sent.json` | Prices in the last email that went out |
| `state/last_seen.json` | Prices seen on the last run |
| `history.csv` | `timestamp,product,price,price_zone2`, one block per change |
| `latest.json` | Subject, preview and time of the last email (read by emailer-dashboard) |
| `docs/latest.json` | Status and current prices (read by the status page and the dashboard) |

These are committed to `main` by the workflow (with `[skip ci]`) only when
they change.

## Setup

1. **Gmail App Password**: turn on 2-Step Verification, then create one at
   https://myaccount.google.com/apppasswords.
2. **Repository secrets** (Settings -> Secrets and variables -> Actions ->
   New repository secret):
   - `GMAIL_ADDRESS`: the Gmail address that sends the email
   - `GMAIL_APP_PASSWORD`: the 16-character app password
   - `FUEL_RECIPIENT`: who gets the email (several addresses: comma-separated)

   Until all three are set, runs still read and record prices but skip the
   send step with a warning.
3. **Status page** (optional): Settings -> Pages -> Source: **GitHub Actions**,
   then run the "Deploy Pages" workflow once.

## Schedule

```
- cron: "*/30 * * * *"
```

## Tests

```
pip install -r requirements.txt
python -m unittest discover tests
```

The tests are offline: both sources are parsed from saved samples, and the
generate/send flow runs with the network and SMTP replaced.

## Running locally

```
pip install -r requirements.txt
python fuel_price_emailer.py generate      # writes ./email/ if there is something to send
export GMAIL_ADDRESS="you@gmail.com" GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx" FUEL_RECIPIENT="you@gmail.com"
python fuel_price_emailer.py send
```
