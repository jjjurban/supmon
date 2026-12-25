# SUPMON - supply risk monitor
import csv, html, json, math, os, re, time, webbrowser
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# ---------- CHANGE THESE ----------
# Keys: on your Mac from keys.py (never uploaded), on GitHub from repository secrets
try:
    from keys import API_KEY, FRED_KEY
except ImportError:
    API_KEY, FRED_KEY = os.environ.get("GUARDIAN_KEY", ""), os.environ.get("FRED_KEY", "")
ONLINE = os.environ.get("GITHUB_ACTIONS") == "true"   # True when GitHub runs it
SHOW_SPX = not ONLINE   # S&P 500 data may not be republished, so the public site leaves that line out
WATCHLIST = ["oil", "gas", "copper", "lithium", "semiconductor"]
RISK_WORDS = ["shortage", "disrupt", "strike", "sanction", "tariff", "embargo", "blockade", "outage"]
DAYS = 30
# Daily prices from FRED, shown on the matching news card: item -> (FRED code, label)
PRICES = {"oil": ("DCOILWTICO", "WTI, $/barrel"), "gas": ("DHHNGSP", "US Henry Hub, $/MMBtu")}
# Live prices from Coinbase (no key). PAXG is a token backed by one ounce of gold, so it follows the gold price
MARKETS = [("Bitcoin", "BTC-USD", "$ per coin"), ("Gold", "PAXG-USD", "$ per ounce, via PAXG token")]
# Weather: place, latitude, longitude, what is at risk, and the limits that count as a risky day
# cold = night below this (C), wind = gusts above this (km/h), rain = more than this in a day (mm)
PLACES = [
    ("Frankfurt",    50.11,   8.68, "European gas demand",  {"cold": -5}),
    ("Houston",      29.76, -95.37, "US oil and LNG",       {"cold": -3, "wind": 90}),
    ("Hsinchu",      24.80, 120.97, "Taiwan chip plants",   {"wind": 90, "rain": 150}),
    ("Antofagasta", -23.65, -70.40, "Chilean copper",       {"wind": 80, "rain": 10}),
    ("Varginha",    -21.55, -45.43, "Brazilian coffee",     {"cold": 3}),
    ("Rotterdam",    51.95,   4.14, "Europe's largest port", {"wind": 75}),
    ("Shanghai",     30.63, 122.07, "World's busiest container port", {"wind": 75}),
    ("Singapore",     1.26, 103.82, "Asia-Europe shipping hub", {"wind": 75}),
    ("Suez",         29.97,  32.55, "Asia-Europe shipping route", {"wind": 60}),
]
# ----------------------------------


# Liquidity risk (0-1): your TradingView indicator, rebuilt with FRED data
LIQ_WIN, LIQ_K, LIQ_SMOOTH = 520, 2.0, 8          # lookback weeks, sensitivity k, smoothing weeks
LIQ_WEIGHTS = {"DFF": 30, "DFII10": 20, "DTWEXBGS": 15, "netliq": 25, "NFCI": 10}
LIQ_START = "2000-01-01"                           # how far back to download
CHART_FROM = "2010-01-01"                          # where the chart starts

# One row per run is added to supply_risk_history.csv, next to this file
COLUMNS = ["date", "time", "banner", "score", "signals", "bitcoin", "gold",
           "oil", "oil_date", "gas", "gas_date", "rhine_cm", "liquidity_risk"]
today = {}   # filled in while the script runs; anything that fails stays blank


def save_history():
    today["date"], today["time"] = time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
    path = Path(__file__).resolve().with_name("supply_risk_history.csv")
    try:
        is_new = not path.exists() or path.stat().st_size == 0
        if not is_new:   # older file without the newest columns: rewrite it with the full header
            with path.open(newline="", encoding="utf-8") as f:
                old = list(csv.DictReader(f))
            if old and list(old[0].keys()) != COLUMNS:
                with path.open("w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, COLUMNS, extrasaction="ignore")
                    w.writeheader(); w.writerows(old)
        with path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, COLUMNS)
            if is_new: writer.writeheader()
            writer.writerow(today)
        with path.open(encoding="utf-8") as f:
            print(f"History saved: {sum(1 for _ in f) - 1} rows in {path}", flush=True)
    except OSError as e:
        print(f"History NOT saved: {e}", flush=True)


def when(article):
    """'18 Dec 2026, 3 days ago' from the article's publication date."""
    day = date.fromisoformat(article["webPublicationDate"][:10])
    days = max((date.today() - day).days, 0)
    return f"{day:%d %b %Y}, " + ("today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago")


def get_articles(item):
    """Ask the Guardian for recent articles that mention the item."""
    params = {"q": item, "from-date": date.today() - timedelta(days=DAYS),
              "page-size": 50, "show-fields": "trailText", "api-key": API_KEY}
    with urlopen("https://content.guardianapis.com/search?" + urlencode(params), timeout=10) as r:
        return json.load(r)["response"]["results"]


def is_risky(article, item):
    """Risky = the headline or summary has both the item and a risk word."""
    text = (article["webTitle"] + " " + article.get("fields", {}).get("trailText", "")).lower()
    return bool(re.search(rf"\b{re.escape(item.lower())}s?\b", text)
                and re.search(r"\b(" + "|".join(RISK_WORDS) + ")", text))


def level(count):
    if count >= 4: return "HIGH", "#e5484d"
    if count >= 1: return "WATCH", "#f5a623"
    return "LOW", "#30a46c"


def card(item, hits, price=""):
    name, color = level(len(hits))
    links = "".join(f'<li><a href="{html.escape(a["webUrl"])}">{html.escape(a["webTitle"])}</a><br><small>{when(a)}</small></li>'
                    for a in hits[:3]) or "<li>Nothing risky found</li>"
    return (f'<div class="card" style="border-top:6px solid {color}"><h2>{html.escape(item.title())}</h2>'
            f'<b style="color:{color}">{name}</b> &middot; {len(hits)} risk headlines{price}<ul>{links}</ul></div>')


def fred(code, start=None):
    """Get one FRED series as a list of (date, value), oldest first (default: about 20 months)."""
    params = {"series_id": code, "api_key": FRED_KEY, "file_type": "json",
              "observation_start": start or date.today() - timedelta(days=600)}
    with urlopen("https://api.stlouisfed.org/fred/series/observations?" + urlencode(params), timeout=10) as r:
        rows = json.load(r)["observations"]
    return [(date.fromisoformat(o["date"]), float(o["value"])) for o in rows if o["value"] != "."]


def ago(series, days):
    """The value this many days before the newest one."""
    target = series[-1][0] - timedelta(days=days)
    return [v for d, v in series if d <= target][-1]


def change(series, days, skip=0):
    """Percent change over `days`, measured `skip` days before the newest value."""
    return (ago(series, skip) / ago(series, skip + days) - 1) * 100


# Each check returns (is it risk-on?, text to show)
def check_fed(s):    c = change(s, 91);  return c > 0, f"{c:+.1f}% in 3 months"
def check_m2(s):     now, old = change(s, 365), change(s, 365, 92);  return now > old, f"growing {now:.1f}% a year, was {old:.1f}% 3 months ago"
def check_vix(s):    return s[-1][1] < 20, f"{s[-1][1]:.1f} (calm is under 20)"
def check_spread(s): return s[-1][1] < ago(s, 30), f"{s[-1][1]:.2f}%, was {ago(s, 30):.2f}% a month ago"
def check_dollar(s): c = change(s, 91);  return c < 0, f"{c:+.1f}% in 3 months"

SIGNALS = [("Fed balance sheet", "WALCL", check_fed), ("Money supply M2", "M2SL", check_m2),
           ("Market fear (VIX)", "VIXCLS", check_vix), ("Junk bond spread", "BAMLH0A0HYM2", check_spread),
           ("US dollar", "DTWEXBGS", check_dollar)]


def fred_problem(what, e):
    hint = " (400 = check FRED_KEY)" if getattr(e, "code", 0) == 400 else ""
    print(f"{what} skipped: {e}{hint}", flush=True)


def risk_banner():
    """One point per risk-on signal, then RISK-ON / MIXED / RISK-OFF."""
    print("  checking risk-on / risk-off...", flush=True)
    points, total, rows = 0, 0, ""
    for title, code, check in SIGNALS:
        try:
            good, text = check(fred(code))
        except (OSError, IndexError, ValueError) as e:
            fred_problem(title, e)
            rows += f"<li>{title}: no data</li>"
            continue
        points, total = points + good, total + 1
        print(f"{title:18} {'risk-on ' if good else 'risk-off'} {text}", flush=True)
        word, shade = ("ON", "#30a46c") if good else ("OFF", "#e5484d")
        rows += f'<li><b style="color:{shade}">{word}</b> {title}: {text}</li>'
    if total < 3: name, color = "NOT ENOUGH DATA", "#888"
    elif points / total >= 0.8: name, color = "RISK-ON", "#30a46c"
    elif points / total >= 0.4: name, color = "MIXED", "#f5a623"
    else: name, color = "RISK-OFF", "#e5484d"
    today.update(banner=name, score=points, signals=total)
    print(f"Environment: {name} ({points} of {total})", flush=True)
    return (f'<div class="card" style="border-left:10px solid {color};margin-bottom:16px"><h2 style="color:{color}">{name}</h2>'
            f'{points} of {total} signals say risk-on<ul>{rows}</ul></div>')


def weekly(code):
    """Last value of each week (weeks start Monday), like the close of a 1W bar."""
    out = {}
    for d, v in fred(code, LIQ_START):
        out[d - timedelta(days=d.weekday())] = v
    return out


def zscores(values):
    """Z-score using only data known at that time (same rule as the Pine script)."""
    window, out = [], []
    for x in values:
        if x is None:
            out.append(None); continue
        window.append(x)
        if len(window) > LIQ_WIN: window.pop(0)
        n = len(window); mean = sum(window) / n
        sd = (sum((v - mean) ** 2 for v in window) / n) ** 0.5
        out.append((x - mean) / sd if n >= 104 and sd > 0 else None)
    return out


def liquidity_risk():
    """Returns weeks, risk (0-1) and the scaled S&P 500, one value per week."""
    codes = ["WALCL", "RRPONTSYD", "WTREGEN", "DFF", "DFII10", "DTWEXBGS", "NFCI"] + (["SP500"] if SHOW_SPX else [])
    raw = {c: weekly(c) for c in codes}
    weeks = sorted(set().union(*raw.values()))
    col = {}
    for c, data in raw.items():   # fill weeks without a new value with the last known one
        last, col[c] = None, []
        for w in weeks:
            last = data.get(w, last); col[c].append(last)
    # Net liquidity = Fed balance sheet - reverse repo - Treasury account, all in $ millions.
    # RRPONTSYD is published in $ billions, so it is multiplied by 1000.
    net = [None if a is None or t is None else a - (r or 0) * 1000 - t
           for a, r, t in zip(col["WALCL"], col["RRPONTSYD"], col["WTREGEN"])]
    growth = [None if i < 52 or not net[i] or not net[i - 52] or net[i] / net[i - 52] <= 0
              else math.log(net[i] / net[i - 52]) for i in range(len(net))]
    z = {c: zscores(col[c]) for c in ["DFF", "DFII10", "DTWEXBGS", "NFCI"]}
    z["netliq"] = zscores([None if g is None else -g for g in growth])
    alpha, ema, risk = 2 / (LIQ_SMOOTH + 1), None, []
    for i in range(len(weeks)):
        used = [(z[c][i], w) for c, w in LIQ_WEIGHTS.items() if z[c][i] is not None]
        total = sum(w for _, w in used)
        if total == 0:
            ema = None; risk.append(None); continue
        p = 1 / (1 + math.exp(-LIQ_K * sum(v * w for v, w in used) / total))
        ema = p if ema is None else alpha * p + (1 - alpha) * ema
        risk.append(ema)
    spx = [None if v is None else 0.307 * math.log(v) - 1.80 for v in col.get("SP500", [None] * len(weeks))]
    return weeks, risk, spx


def liquidity_section():
    print("  checking liquidity risk (8 FRED series)...", flush=True)
    try:
        weeks, risk, spx = liquidity_risk()
        start = date.fromisoformat(CHART_FROM)
        rows = [(w, r, s) for w, r, s in zip(weeks, risk, spx) if w >= start and r is not None]
        now = rows[-1][1]
    except (OSError, IndexError, ValueError, KeyError, ZeroDivisionError) as e:
        fred_problem("Liquidity risk", e)
        return '<div class="card"><h2>Liquidity risk</h2>No data right now</div>'
    today["liquidity_risk"] = round(now, 4)
    name, color = (("VERY LOOSE", "#30a46c") if now < 0.25 else ("LOOSE", "#7cc47f") if now < 0.5
                   else ("TIGHT", "#f5a623") if now < 0.75 else ("VERY TIGHT", "#e5484d"))
    change = now - rows[-5][1] if len(rows) > 5 else 0
    print(f"Liquidity risk     {now:.2f} {name} ({change:+.2f} in 4 weeks)", flush=True)
    return (f'<div class="card" style="border-top:6px solid {color};margin-bottom:16px">'
            f'<h2>Liquidity risk <b style="color:{color}">{now:.2f} &middot; {name}</b></h2>'
            f'{change:+.2f} in 4 weeks &middot; week of {rows[-1][0]:%d %b %Y}'
            f'{liquidity_chart(rows)}</div>')


def liquidity_chart(rows):
    """The TradingView pane redrawn as an SVG: coloured zones, red risk line, blue S&P 500."""
    W, H, L, T, B = 1040, 320, 40, 10, 30
    x = lambda i: L + i * (W - L - 10) / max(len(rows) - 1, 1)
    y = lambda v: T + (1 - min(max(v, 0), 1)) * (H - T - B)
    svg = ""
    for lo, hi, c, op in [(0, .25, "#30a46c", .25), (.25, .5, "#30a46c", .12),
                          (.5, .75, "#f5a623", .14), (.75, 1, "#e5484d", .25)]:
        svg += f'<rect x="{L}" y="{y(hi):.0f}" width="{W - L - 10}" height="{y(lo) - y(hi):.0f}" fill="{c}" opacity="{op}"/>'
    for v in (0, .25, .5, .75, 1):
        svg += f'<text x="{L - 6}" y="{y(v) + 4:.0f}" text-anchor="end">{v:g}</text>'
    year = None
    for i, (w, _, _) in enumerate(rows):
        if w.year != year and w.month == 1:
            year = w.year
            svg += f'<line x1="{x(i):.0f}" x2="{x(i):.0f}" y1="{T}" y2="{H - B}" stroke="#333"/>'
            svg += f'<text x="{x(i):.0f}" y="{H - 10}" text-anchor="middle">{year}</text>'
    def line(k, color, width):
        pts = " ".join(f"{x(i):.1f},{y(r[k]):.1f}" for i, r in enumerate(rows) if r[k] is not None)
        return f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="{width}"/>'
    svg += line(2, "#5b9bff", 1.5) + line(1, "#ff4d4d", 2.5)
    return (f'<svg viewBox="0 0 {W} {H}" style="width:100%;margin-top:12px;font-size:12px;fill:#aaa">{svg}</svg>'
            '<p><b style="color:#ff4d4d">&#9632;</b> Liquidity risk &nbsp; ' + ('<b style="color:#5b9bff">&#9632;</b> S&amp;P 500 (log-scaled, for shape only) &nbsp; ' if SHOW_SPX else '') + 'Zones: very loose / loose / tight / very tight</p>')


def price_line(item):
    """Latest price and 7-day change for items listed in PRICES."""
    if item not in PRICES: return ""
    code, label = PRICES[item]
    try:
        s = fred(code)
        if item in ("oil", "gas"): today[item], today[item + "_date"] = s[-1][1], s[-1][0]
        return f"<br>{s[-1][1]:.2f} ({label}), {change(s, 7):+.1f}% in 7 days, as of {s[-1][0]:%d %b}"
    except (OSError, IndexError, ValueError) as e:
        fred_problem(f"{item} price", e)
        return ""


def get_weather():
    """Ask Open-Meteo for the 7-day forecast of all places in one call (no key needed)."""
    params = {"latitude": ",".join(str(p[1]) for p in PLACES),
              "longitude": ",".join(str(p[2]) for p in PLACES),
              "daily": "temperature_2m_min,wind_gusts_10m_max,precipitation_sum",
              "forecast_days": 7, "timezone": "auto"}
    with urlopen("https://api.open-meteo.com/v1/forecast?" + urlencode(params), timeout=10) as r:
        data = json.load(r)
    return data if isinstance(data, list) else [data]   # one place comes back without a list


def risky_days(daily, limits):
    """List the days that break a limit, e.g. '2026-12-24: -9 C'."""
    days = []
    for day, cold, wind, rain in zip(daily["time"], daily["temperature_2m_min"],
                                     daily["wind_gusts_10m_max"], daily["precipitation_sum"]):
        why = []
        if "cold" in limits and cold is not None and cold < limits["cold"]: why.append(f"{cold:.0f} C")
        if "wind" in limits and wind is not None and wind > limits["wind"]: why.append(f"gusts {wind:.0f} km/h")
        if "rain" in limits and rain is not None and rain > limits["rain"]: why.append(f"rain {rain:.0f} mm")
        if why: days.append(f"{day}: " + ", ".join(why))
    return days


def weather_cards():
    print("  checking weather...", flush=True)
    try:
        forecasts = get_weather()
    except OSError as e:   # weather is a bonus: never let it stop the news
        print(f"Weather skipped: {e}", flush=True)
        return "<p>Weather not available right now.</p>"
    cards = ""
    for (place, _, _, at_risk, limits), forecast in zip(PLACES, forecasts):
        days = risky_days(forecast["daily"], limits)
        name, color = level(len(days))
        print(f"{place:15} {name:6} {len(days)} risky days ({at_risk})", flush=True)
        items = "".join(f"<li>{d}</li>" for d in days) or "<li>No extreme weather forecast</li>"
        cards += (f'<div class="card" style="border-top:6px solid {color}"><h2>{html.escape(place)}</h2>'
                  f'<b style="color:{color}">{name}</b> &middot; {html.escape(at_risk)}<ul>{items}</ul></div>')
    return cards


def market_cards():
    """Bitcoin and gold: latest price plus the 1, 7 and 30-day change."""
    print("  checking Bitcoin and gold...", flush=True)
    cards = ""
    for title, pair, label in MARKETS:
        try:
            url = f"https://api.exchange.coinbase.com/products/{pair}/candles?granularity=86400"
            with urlopen(Request(url, headers={"User-Agent": "supply-risk-monitor"}), timeout=10) as r:
                candles = sorted(json.load(r))   # each one: time, low, high, open, close, volume
            closes = [c[4] for c in candles]
            now = closes[-1]
            today[title.lower()] = now
            moves = [(d, (now / closes[-1 - d] - 1) * 100) for d in (1, 7, 30)]
        except (OSError, IndexError, ValueError, TypeError) as e:
            print(f"{title} skipped: {e}", flush=True)
            cards += f'<div class="card"><h2>{title}</h2>No data right now</div>'
            continue
        print(f"{title:15} {now:,.0f} ({moves[1][1]:+.1f}% in 7 days)", flush=True)
        color = "#30a46c" if moves[1][1] >= 0 else "#e5484d"
        items = "".join(f"<li>{m:+.1f}% in {d} day{'s' if d > 1 else ''}</li>" for d, m in moves)
        cards += (f'<div class="card" style="border-top:6px solid {color}"><h2>{title}</h2>'
                  f'<b style="font-size:1.4em">{now:,.0f}</b> {label}<ul>{items}</ul></div>')
    return cards


def rhine_card():
    """Water level at Kaub, the shallowest part of the Middle Rhine (no key needed)."""
    print("  checking the Rhine...", flush=True)
    try:
        with urlopen("https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations/KAUB.json"
                     "?includeTimeseries=true&includeCurrentMeasurement=true", timeout=10) as r:
            series = json.load(r)["timeseries"]
        now = [t for t in series if t["shortname"] == "W"][0]["currentMeasurement"]
        cm, when = float(now["value"]), now["timestamp"][:16].replace("T", " ")
    except (OSError, KeyError, IndexError, ValueError) as e:
        print(f"Rhine skipped: {e}", flush=True)
        return ""
    today["rhine_cm"] = cm
    if cm < 80: name, color, text = "HIGH", "#e5484d", "Below 80 cm: carriers no longer have to guarantee transport"
    elif cm < 150: name, color, text = "WATCH", "#f5a623", "Below 150 cm: barges cannot sail fully loaded"
    else: name, color, text = "LOW", "#30a46c", "150 cm or more: barges can sail fully loaded"
    print(f"{'Rhine at Kaub':15} {name:6} {cm:.0f} cm", flush=True)
    return (f'<div class="card" style="border-top:6px solid {color}"><h2>Rhine at Kaub</h2>'
            f'<b style="color:{color}">{name}</b> &middot; {cm:.0f} cm<ul><li>{text}</li><li>Measured {when}</li></ul></div>')


def main():
    print("Started. Asking the Guardian for news...", flush=True)
    cards = ""
    for item in WATCHLIST:
        print(f"  checking {item}...", flush=True)
        hits = [a for a in get_articles(item) if is_risky(a, item)]
        hits.sort(key=lambda a: a["webPublicationDate"], reverse=True)   # newest first
        print(f"{item:15} {level(len(hits))[0]:6} {len(hits)} risk headlines", flush=True)
        cards += card(item, hits, price_line(item))
        time.sleep(1.1)   # free key: max 1 call per second

    weather = rhine_card() + weather_cards()
    markets = market_cards()
    banner = risk_banner()
    liquidity = liquidity_section()
    page = Path(__file__).resolve().parent / ("site/index.html" if ONLINE else "supply_risk.html")
    page.parent.mkdir(exist_ok=True)
    page.write_text(f"""<!DOCTYPE html><meta charset="utf-8"><title>Supply Risk Monitor</title>
<style>body{{background:#111;color:#eee;font-family:Arial,sans-serif;max-width:1100px;margin:40px auto;padding:0 20px}}
main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}}
.card{{background:#1c1c1c;border-radius:8px;padding:8px 20px}}a{{color:#9ecbff}}li{{margin:8px 0}}ul{{padding-left:18px}}</style>
<h1>Supply Risk Monitor</h1><p>Last {DAYS} days &middot; updated {time.strftime("%d %b %Y, %H:%M")} &middot; news: The Guardian</p>
{banner}
{liquidity}
<main>{markets}</main>
<h2>Supply headlines</h2><main>{cards}</main>
<h2>Weather and water risk</h2><main>{weather}</main>
<p>Weather data by <a href="https://open-meteo.com/">Open-Meteo.com</a> (next 7 days). River level: WSV Pegelonline. Bitcoin and gold: Coinbase. Economic data: FRED, Federal Reserve Bank of St. Louis. This product uses the FRED&reg; API but is not endorsed or certified by the Federal Reserve Bank of St. Louis. News headlines powered by The Guardian. Not investment advice.</p>""", encoding="utf-8")
    save_history()
    print(f"Done. Dashboard: {page}", flush=True)
    if not ONLINE: webbrowser.open(page.as_uri())


if __name__ == "__main__":
    try:
        main()
    except HTTPError as e:
        print(f"API said no (HTTP {e.code}). 401/403 = check API_KEY. 429 = limit reached, use your own key.")
    except URLError as e:
        print(f"Could not connect: {e.reason}")
        if "CERTIFICATE" in str(e.reason).upper():
            print("On a Mac: open Applications > Python 3.x and double-click 'Install Certificates.command'.")
    except TimeoutError:
        print("The Guardian did not answer within 10 seconds. Check internet / VPN / firewall and try again.")
