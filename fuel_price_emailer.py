#!/usr/bin/env python3
"""
Vietnam retail fuel prices (Petrolimex) -> Email, only when prices are adjusted.

Petrolimex publishes its retail price table (Vùng 1 / Vùng 2, VND per litre)
on petrolimex.com.vn. The government adjusts fuel prices on a fixed schedule
(usually Thursday afternoon), so this bot checks often and emails only when
at least one price has changed since the last email.

Runs in two phases, like the other *-emailer repos, so the GitHub Actions
workflow can commit the state after a successful send:

    python fuel_price_emailer.py generate
        -> reads the price table, records it in history.csv and
           docs/latest.json, and writes an email to ./email/ when the prices
           differ from the last email that went out

    python fuel_price_emailer.py send
        -> sends ./email/* via Gmail SMTP, then records those prices as sent

SOURCES (tried in order)
------------------------
1. Petrolimex's own price feed (the JSON the petrolimex.com.vn home page
   loads its price table from).
2. webgia.com's Petrolimex page, a plain HTML copy of the same table.

ENVIRONMENT VARIABLES
---------------------
    GMAIL_ADDRESS          sender Gmail address (required for send)
    GMAIL_APP_PASSWORD     Gmail App Password (required for send)
    FUEL_RECIPIENT         where to send the email (required for send);
                           several addresses can be separated by commas
    TIMEZONE               optional, default Asia/Ho_Chi_Minh
    SEND_ON_FIRST_RUN      optional, default "true": with no email sent yet,
                           send the current table once as a starting point
"""

import base64
import csv
import json
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from html import escape
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import botchart

REPO_NAME = "fuel-price-emailer"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# The filter the petrolimex.com.vn home page sends to its CMS to get the
# retail price list (one object per product, with Zone1Price / Zone2Price).
_PLX_FILTER = {
    "FilterBy": {"And": [
        {"SystemID": {"Equals": "6783dc1271ff449e95b74a9520964169"}},
        {"RepositoryID": {"Equals": "a95451e23b474fe5886bfb7cf843f53c"}},
        {"RepositoryEntityID": {"Equals": "3801378fe1e045b1afa10de7c5776124"}},
        {"Status": {"Equals": "Published"}},
    ]},
    "SortBy": {"LastModified": "Descending"},
    "Pagination": {"TotalRecords": -1, "TotalPages": 0, "PageSize": 0, "PageNumber": 0},
}
PLX_API_URL = ("https://portals.petrolimex.com.vn/~apis/portals/cms.item/search?x-request="
               + base64.b64encode(json.dumps(_PLX_FILTER, separators=(",", ":")).encode()).decode().rstrip("="))
PLX_REFERER = "https://www.petrolimex.com.vn/"
WEBGIA_URL = "https://webgia.com/gia-xang-dau/petrolimex/"

EMAIL_DIR = "email"
STATE_DIR = "state"
LAST_SENT_FILE = os.path.join(STATE_DIR, "last_sent.json")  # prices in the last email that went out
LAST_SEEN_FILE = os.path.join(STATE_DIR, "last_seen.json")  # prices seen on the last run
HISTORY_FILE = "history.csv"  # timestamp,product,price,price_zone2 (read by emailer-dashboard)
LATEST_FILE = "latest.json"  # last email sent: subject / preview / sent_at (read by emailer-dashboard)
STATUS_FILE = os.path.join("docs", "latest.json")  # read by the status page and the dashboard

FUEL_NAME_RE = re.compile(r"xăng|dầu|ron|diesel|\bdo\b|hỏa|mazut|\bfo\b|\bke\b", re.IGNORECASE)


def local_tz():
    return ZoneInfo(os.environ.get("TIMEZONE") or "Asia/Ho_Chi_Minh")


# --------------------------------------------------------------------------
# Parsing (pure functions, covered by tests/)
# --------------------------------------------------------------------------

def parse_price(raw):
    """'20.340' / '20,340' / 20340 / 20340.0 -> 20340; anything that isn't a
    plausible VND-per-litre price -> None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = int(round(raw))
    else:
        text = str(raw).strip()
        # "20.340,5" style decimals never appear in these tables; drop a
        # trailing ",00" or ".00" before keeping the digits.
        text = re.sub(r"[.,]0{1,2}$", "", text)
        digits = re.sub(r"[^\d]", "", text)
        if not digits:
            return None
        value = int(digits)
    return value if 1000 <= value <= 500_000 else None


def clean_name(name):
    return re.sub(r"\s+", " ", (name or "")).strip()


def dedupe(items):
    seen, out = set(), []
    for item in items:
        key = item["name"].lower()
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def parse_plx_payload(payload):
    """Petrolimex CMS JSON -> (items, as_of). Items keep Petrolimex's own
    display order; as_of is the newest LastModified (an ISO string) or None."""
    objects = list((payload or {}).get("Objects") or [])

    def order(o):
        for key in ("DIsplayOrder", "DisplayOrder", "OrderIndex"):
            if isinstance(o.get(key), (int, float)):
                return o[key]
        return 99

    objects.sort(key=order)
    items = []
    for o in objects:
        name = clean_name(o.get("Title"))
        zone1 = parse_price(o.get("Zone1Price"))
        if not name or zone1 is None:
            continue
        items.append({"name": name, "zone1": zone1, "zone2": parse_price(o.get("Zone2Price"))})
    stamps = sorted((o.get("LastModified") for o in objects if o.get("LastModified")), reverse=True)
    return dedupe(items), (stamps[0] if stamps else None)


def parse_webgia_html(html):
    """webgia.com's Petrolimex page -> items. The table has one row per
    product: name, Vùng 1, Vùng 2 (the name cell may be a <th> or a <td>)."""
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        header = " ".join(c.get_text(" ", strip=True) for c in table.find_all("th")).lower()
        if "vùng 1" not in header and "vung 1" not in header:
            continue
        items = []
        for row in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
            if len(cells) < 3:
                continue
            name = clean_name(cells[0])
            if not FUEL_NAME_RE.search(name):
                continue
            zone1, zone2 = parse_price(cells[-2]), parse_price(cells[-1])
            if zone1 is not None:
                items.append({"name": name, "zone1": zone1, "zone2": zone2})
        if items:
            return dedupe(items)
    return []


def as_price_map(items):
    return {i["name"]: {"zone1": i["zone1"], "zone2": i.get("zone2")} for i in items}


def compare(previous, items):
    """previous: {name: {"zone1", "zone2"}} or None. Returns one row per
    current product with the change in each zone (None when unknown), plus
    the products that disappeared."""
    previous = previous or {}
    rows = []
    for item in items:
        old = previous.get(item["name"])
        row = dict(item, new=old is None and bool(previous), d1=None, d2=None)
        if old:
            if old.get("zone1") is not None:
                row["d1"] = item["zone1"] - old["zone1"]
            if old.get("zone2") is not None and item.get("zone2") is not None:
                row["d2"] = item["zone2"] - old["zone2"]
        rows.append(row)
    current = {i["name"] for i in items}
    removed = [name for name in previous if name not in current]
    return rows, removed


def has_changed(previous, items):
    """True when the price table differs from `previous` in any way."""
    return as_price_map(items) != (previous or {})


def fmt_vnd(value):
    return "—" if value is None else f"{value:,}".replace(",", ".")


def fmt_delta(delta):
    if delta is None:
        return ""
    if delta == 0:
        return "0"
    return ("+" if delta > 0 else "−") + fmt_vnd(abs(delta))


def short_name(name):
    """'Xăng E10 RON 95 mức 5' -> 'E10 RON 95-V'-ish short label for the subject."""
    n = name
    n = re.sub(r"^Xăng\s+", "", n, flags=re.IGNORECASE)
    n = re.sub(r"^Dầu\s+", "", n, flags=re.IGNORECASE)
    n = re.sub(r"\s*mức\s*", "-", n, flags=re.IGNORECASE)
    return n.strip()


def build_subject(rows, first, when_text):
    if first:
        return f"Giá xăng dầu Petrolimex hiện tại ({when_text})"
    moved = [r for r in rows if r.get("d1")]
    if not moved:
        return f"Petrolimex cập nhật bảng giá xăng dầu ({when_text})"
    ups = sum(1 for r in moved if r["d1"] > 0)
    downs = len(moved) - ups
    trend = "tăng" if downs == 0 else "giảm" if ups == 0 else "điều chỉnh"
    lead = ", ".join(f"{short_name(r['name'])} {fmt_delta(r['d1'])}" for r in moved[:2])
    more = f" (+{len(moved) - 2} loại khác)" if len(moved) > 2 else ""
    return f"Giá xăng dầu {trend}: {lead}{more} ({when_text})"


def build_email(rows, removed, first, when_text, as_of_text, source_label, chart=None):
    """-> (subject, html, text)."""
    subject = build_subject(rows, first, when_text)

    def delta_html(d):
        if d is None or d == 0:
            return f'<span style="color:#888">{fmt_delta(d) or ""}</span>'
        color = "#c0392b" if d > 0 else "#1e8449"  # up is bad news for drivers
        arrow = "▲" if d > 0 else "▼"
        return f'<span style="color:{color};font-weight:600">{arrow} {escape(fmt_delta(d))}</span>'

    body_rows = []
    for r in rows:
        name = escape(r["name"]) + (' <span style="color:#2471a3;font-size:12px">mới</span>' if r.get("new") else "")
        body_rows.append(
            "<tr>"
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee">{name}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;text-align:right;font-weight:600">{fmt_vnd(r["zone1"])}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;text-align:right">{delta_html(r.get("d1"))}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;text-align:right">{fmt_vnd(r.get("zone2"))}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;text-align:right">{delta_html(r.get("d2"))}</td>'
            "</tr>"
        )
    head = ("Bảng giá bán lẻ hiện tại, gửi lần đầu để làm mốc. Từ lần sau bot chỉ gửi khi giá đổi."
            if first else "Petrolimex vừa điều chỉnh giá bán lẻ. Cột ± là mức thay đổi so với email trước.")
    removed_html = (f'<p style="color:#666;font-size:13px">Không còn trong bảng giá: {escape(", ".join(removed))}.</p>'
                    if removed else "")
    chart_html = (f'<h3 style="margin:18px 0 8px;font-size:15px">Biểu đồ giá Vùng 1</h3>{chart["html"]}'
                  if chart else "")
    html = f"""<!doctype html>
<html lang="vi"><body style="font-family:Arial,Helvetica,sans-serif;color:#222;margin:0;padding:16px;background:#f6f6f6">
<div style="max-width:640px;margin:0 auto;background:#fff;border:1px solid #e5e5e5;border-radius:10px;padding:20px">
<h2 style="margin:0 0 6px;font-size:20px">⛽ Giá xăng dầu Petrolimex</h2>
<p style="margin:0 0 14px;color:#555;font-size:14px">{escape(head)}</p>
<table style="border-collapse:collapse;width:100%;font-size:14px">
<thead><tr style="background:#fafafa;color:#555;font-size:12px">
<th style="padding:8px 10px;text-align:left">Sản phẩm</th>
<th style="padding:8px 10px;text-align:right">Vùng 1</th><th style="padding:8px 10px;text-align:right">±</th>
<th style="padding:8px 10px;text-align:right">Vùng 2</th><th style="padding:8px 10px;text-align:right">±</th>
</tr></thead>
<tbody>{''.join(body_rows)}</tbody>
</table>
{removed_html}
{chart_html}
<p style="margin:14px 0 0;color:#888;font-size:12px">Đơn vị: đồng/lít. Vùng 2 là các địa bàn xa cảng, kho.
Petrolimex cập nhật lúc {escape(as_of_text)}. Nguồn: {escape(source_label)}.</p>
</div></body></html>"""

    lines = [subject, "", head, ""]
    for r in rows:
        d1 = f" ({fmt_delta(r['d1'])})" if r.get("d1") is not None else ""
        d2 = f" ({fmt_delta(r['d2'])})" if r.get("d2") is not None else ""
        lines.append(f"- {r['name']}: Vùng 1 {fmt_vnd(r['zone1'])}{d1}, Vùng 2 {fmt_vnd(r.get('zone2'))}{d2}")
    if removed:
        lines += ["", "Không còn trong bảng giá: " + ", ".join(removed)]
    if chart:
        lines += ["", "Biểu đồ giá Vùng 1:"] + chart["text"]
    lines += ["", f"Đơn vị: đồng/lít. Petrolimex cập nhật lúc {as_of_text}. Nguồn: {source_label}."]
    return subject, html, "\n".join(lines)


def history_rows(items, stamp):
    return [[stamp, i["name"], i["zone1"], "" if i.get("zone2") is None else i["zone2"]] for i in items]


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def _get(url, headers=None, tries=3):
    last = None
    for attempt in range(tries):
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT, **(headers or {})}, timeout=25)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last = exc
            time.sleep(2 * (attempt + 1))
    raise last


def fetch_from_petrolimex():
    resp = _get(PLX_API_URL, {"Referer": PLX_REFERER, "Accept": "application/json"})
    items, as_of = parse_plx_payload(resp.json())
    if not items:
        raise RuntimeError(f"Petrolimex feed had no prices: {resp.text[:200]!r}")
    return items, as_of, "Petrolimex (petrolimex.com.vn)"


def fetch_from_webgia():
    resp = _get(WEBGIA_URL)
    items = parse_webgia_html(resp.text)
    if not items:
        raise RuntimeError("webgia.com page had no price table")
    return items, None, "webgia.com (bảng giá Petrolimex)"


def fetch_prices():
    errors = []
    for name, fetch in (("petrolimex", fetch_from_petrolimex), ("webgia", fetch_from_webgia)):
        try:
            items, as_of, label = fetch()
            print(f"Read {len(items)} products from {label}.")
            return items, as_of, label
        except Exception as exc:  # try the next source
            print(f"{name} failed: {exc}", file=sys.stderr)
            errors.append(f"{name}: {exc}")
    raise RuntimeError("All fuel price sources failed: " + " | ".join(errors))


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path, data):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def append_history(rows):
    new_file = not os.path.exists(HISTORY_FILE)
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["timestamp", "product", "price", "price_zone2"])
        writer.writerows(rows)


CHART_DAYS = 180


def history_chart(items, today):
    """Zone 1 price of every product in today's table over the last CHART_DAYS
    days. history.csv only gets rows when the table changes, so a price holds
    until the next row. Returns botchart.email_chart()'s {"png", "html", "text"}."""
    points = {i["name"]: [] for i in items}
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("product") in points:
                    points[row["product"]].append((row.get("timestamp"), row.get("price")))
    panels = [botchart.panel(name, rows, unit="đ", days=CHART_DAYS, today=today, step=True, good="down")
              for name, rows in points.items()]
    return botchart.email_chart("fuelchart", panels)


def write_status(status, items=None, as_of=None, source=None, last_change=None, error=None):
    """docs/latest.json, kept free of a per-run timestamp so the bot only
    commits it when something actually changes."""
    old = load_json(STATUS_FILE) or {}
    data = {
        "repo": REPO_NAME,
        "status": status,
        "item_count": len(items) if items is not None else old.get("item_count", 0),
        "prices": items if items is not None else old.get("prices", []),
        "as_of": as_of if items is not None else old.get("as_of"),
        "source": source or old.get("source"),
        "last_change_at": last_change or old.get("last_change_at"),
        "last_email_at": old.get("last_email_at"),
    }
    if error:
        data["error"] = error[:300]
    write_json(STATUS_FILE, data)


def format_as_of(as_of, tz):
    if not as_of:
        return "không rõ"
    try:
        dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(tz).strftime("%H:%M %d/%m/%Y")
    except ValueError:
        return as_of


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_generate():
    tz = local_tz()
    now = datetime.now(tz)
    if os.path.isdir(EMAIL_DIR):
        for name in os.listdir(EMAIL_DIR):
            os.remove(os.path.join(EMAIL_DIR, name))

    try:
        items, as_of, source = fetch_prices()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        write_status("fuel price source unavailable", error=str(exc))
        # A source outage isn't worth a red run every 30 minutes; the status
        # file (and the dashboard) shows it instead.
        return

    last_seen = load_json(LAST_SEEN_FILE)
    last_sent = load_json(LAST_SENT_FILE)
    stamp = now.strftime("%Y-%m-%d %H:%M")
    last_change = None

    if has_changed(last_seen, items):
        print("The price table changed since the last run." if last_seen else "First run: saving the price table.")
        append_history(history_rows(items, stamp))
        write_json(LAST_SEEN_FILE, as_price_map(items))
        last_change = now.isoformat(timespec="seconds")
    write_status("ok", items=items, as_of=as_of, source=source, last_change=last_change)

    first = last_sent is None
    if first and (os.environ.get("SEND_ON_FIRST_RUN") or "true").lower() != "true":
        print("No email sent yet and SEND_ON_FIRST_RUN is off: recording this table as sent.")
        write_json(LAST_SENT_FILE, as_price_map(items))
        return
    if not first and not has_changed(last_sent, items):
        print("Prices are the same as in the last email - nothing to send.")
        return

    rows, removed = compare(last_sent, items)
    chart = history_chart(items, now)
    subject, html, text = build_email(rows, removed, first, now.strftime("%d/%m/%Y"),
                                      format_as_of(as_of, tz), source, chart)
    os.makedirs(EMAIL_DIR, exist_ok=True)
    if chart["png"]:
        with open(os.path.join(EMAIL_DIR, "chart.png"), "wb") as f:
            f.write(chart["png"])
    with open(os.path.join(EMAIL_DIR, "subject.txt"), "w", encoding="utf-8") as f:
        f.write(subject)
    with open(os.path.join(EMAIL_DIR, "body.html"), "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(EMAIL_DIR, "body.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    write_json(os.path.join(EMAIL_DIR, "meta.json"), {"prices": as_price_map(items)})
    print(f"Email ready: {subject}")


def cmd_send():
    meta_path = os.path.join(EMAIL_DIR, "meta.json")
    if not os.path.exists(meta_path):
        print("No email was generated (prices unchanged or source unavailable) - nothing to send.")
        return

    sender = os.environ.get("GMAIL_ADDRESS")
    app_password = os.environ.get("GMAIL_APP_PASSWORD")
    recipient = os.environ.get("FUEL_RECIPIENT")
    missing = [n for n, v in [("GMAIL_ADDRESS", sender), ("GMAIL_APP_PASSWORD", app_password),
                              ("FUEL_RECIPIENT", recipient)] if not v]
    if missing:
        print(f"Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    meta = load_json(meta_path)
    with open(os.path.join(EMAIL_DIR, "subject.txt"), encoding="utf-8") as f:
        subject = f.read()
    with open(os.path.join(EMAIL_DIR, "body.html"), encoding="utf-8") as f:
        html = f.read()
    with open(os.path.join(EMAIL_DIR, "body.txt"), encoding="utf-8") as f:
        text = f.read()

    recipients = [r.strip() for r in recipient.split(",") if r.strip()]
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(text, "plain", "utf-8"))
    body.attach(MIMEText(html, "html", "utf-8"))
    msg = body
    chart_path = os.path.join(EMAIL_DIR, "chart.png")  # EMAIL_DIR is emptied by every generate
    if os.path.exists(chart_path):
        # "related" lets <img src="cid:fuelchart"> find the image.
        msg = MIMEMultipart("related")
        msg.attach(body)
        with open(chart_path, "rb") as f:
            image = MIMEImage(f.read(), "png")
        image.add_header("Content-ID", "<fuelchart>")
        image.add_header("Content-Disposition", "inline", filename="bieu-do.png")
        msg.attach(image)
    msg["Subject"] = subject
    msg["From"] = formataddr(("Giá xăng dầu", sender))
    msg["To"] = ", ".join(recipients)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as server:
        server.login(sender, app_password)
        server.send_message(msg, to_addrs=recipients)
    print(f"Sent to {len(recipients)} recipient(s).")

    # Only record the prices as sent once the email actually went out.
    sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_json(LAST_SENT_FILE, meta["prices"])
    write_json(LATEST_FILE, {"subject": subject, "preview": text[:1500], "sent_at": sent_at})
    status = load_json(STATUS_FILE) or {}
    status["last_email_at"] = sent_at
    write_json(STATUS_FILE, status)


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("generate", "send"):
        print("Usage: python fuel_price_emailer.py [generate|send]", file=sys.stderr)
        sys.exit(1)
    cmd_generate() if sys.argv[1] == "generate" else cmd_send()


if __name__ == "__main__":
    main()
