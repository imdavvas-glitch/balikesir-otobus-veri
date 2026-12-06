"""Download all public routes, build an offline catalog, optionally publish to Firebase."""
import argparse
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import html
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

BASE = "https://www.balikesirotobus.com.tr"
ROOT = Path(__file__).resolve().parents[1]
_lock = threading.Lock()
_next_request = 0.0


def fetch(url):
    global _next_request
    for attempt in range(3):
        with _lock:
            wait = max(0, _next_request - time.monotonic())
            _next_request = time.monotonic() + wait + 3.0
        time.sleep(wait)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "BalikesirOtobus-Catalog/1.0"})
            with urllib.request.urlopen(request, timeout=45) as response:
                return response.read(8_000_000).decode("utf-8")
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise RuntimeError(f"Kaynak erisimi reddetti (HTTP {error.code}); toplama durduruldu") from error
            if error.code == 429:
                retry_after = error.headers.get("Retry-After", "60")
                try: delay = max(60, min(300, int(retry_after)))
                except ValueError: delay = 60
                if attempt == 2: raise
                print(f"HTTP 429: {delay} saniye bekleniyor", flush=True)
                time.sleep(delay)
            elif error.code >= 500 and attempt < 2:
                time.sleep(10 * (attempt + 1))
            else:
                raise
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def clean(raw):
    raw = re.sub(r"<(script|style)\b.*?</\1>", " ", raw, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def section(raw, start, end):
    at = raw.find(start)
    if at < 0:
        return ""
    at += len(start)
    until = raw.find(end, at)
    return raw[at:until if until >= 0 else len(raw)]


def js_value(raw, name, default):
    expression = r'\bconst\s+' + re.escape(name) + r'\s*=\s*(\[.*?\]|"(?:\\.|[^"\\])*")\s*;'
    match = re.search(expression, raw, re.S)
    return json.loads(match.group(1)) if match else default


def route_links(raw):
    links = {}
    for match in re.finditer(r'''<a\b[^>]*href\s*=\s*['"]([^'"]*/hatdetay/[^'"]+)['"][^>]*>(.*?)</a>''', raw, re.S | re.I):
        url = urllib.parse.urljoin(BASE, html.unescape(match.group(1)))
        title = clean(match.group(2))
        if url.startswith(BASE + "/hatdetay/") and title:
            links[url] = title
    if len(links) < 20:
        raise ValueError("Hat listesi okunamadı; mevcut katalog korunuyor.")
    return links


def parse_detail(raw):
    outbound = section(raw, "Gidiş Durakları", "Dönüş Durakları")
    inbound = section(raw, "Dönüş Durakları", "Rota ve Durak Konumları")
    stops = lambda block: [clean(item) for item in re.findall(r"<li\b[^>]*>(.*?)</li>", block, re.S | re.I) if clean(item)]
    result = {"outbound": stops(outbound), "inbound": stops(inbound), "days": []}
    ring = re.search(r"Güzerg[aâ]h Durakları \(Ring\)", raw)
    if ring:
        result["outbound"] = stops(section(raw, ring.group(), "Rota ve Durak Konumları"))
    if not result["outbound"] and not result["inbound"]:
        # Some published routes have a map but no HTML stop list.
        result["outbound"] = [point["durak_adi"] for point in js_value(raw, "stopsG", []) if point.get("durak_adi")]
        result["inbound"] = [point["durak_adi"] for point in js_value(raw, "stopsD", []) if point.get("durak_adi")]
        if "Sefer Saatleri" not in raw:
            raise ValueError("Hat ayrıntısı okunamadı")
    schedule_html = section(raw, "Sefer Saatleri", ring.group() if ring else "Gidiş Durakları")
    html_dates = list(re.finditer(r"\b\d{1,2}/\d{1,2}/\d{4}\b", schedule_html))
    for i, match in enumerate(html_dates):
        end = html_dates[i + 1].start() if i + 1 < len(html_dates) else len(schedule_html)
        block = schedule_html[match.end():end]
        grouped = {"G": [], "D": []}
        for tag in re.findall(r"<button\b[^>]*>", block, re.I):
            direction = re.search(r'data-yon=[\'"](G|D)[\'"]', tag)
            clock = re.search(r'data-time=[\'"]((?:[01]\d|2[0-3]):[0-5]\d)[\'"]', tag)
            if direction and clock and clock[1] not in grouped[direction[1]]:
                grouped[direction[1]].append(clock[1])
        for direction, times in grouped.items():
            if times:
                result["days"].append({"date": match.group(), "direction": "Gidiş" if direction == "G" else "Dönüş", "departures": sorted(times)})
    schedule = clean(schedule_html)
    dates = list(re.finditer(r"\b\d{1,2}/\d{1,2}/\d{4}\b", schedule))
    for i, match in enumerate(dates if not result["days"] else []):
        end = dates[i + 1].start() if i + 1 < len(dates) else len(schedule)
        direction = "Dönüş" if schedule.rfind("Dönüş", 0, match.start()) > schedule.rfind("Gidiş", 0, match.start()) else "Gidiş"
        times = list(dict.fromkeys(re.findall(r"(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?!\d)", schedule[match.end():end])))
        if times:
            result["days"].append({"date": match.group(), "direction": direction, "departures": times})
    for name in ("coordsG", "coordsD", "stopsG", "stopsD"):
        result[name] = js_value(raw, name, [])
    result["liveCode"] = js_value(raw, "hatKodu", "")
    return result


def download_route(item, cache_dir):
    url, title = item
    route_id = hashlib.sha256(url.encode()).hexdigest()[:20]
    cached = cache_dir / (route_id + ".json")
    if cached.exists():
        result = json.loads(cached.read_text(encoding="utf-8"))
        if result.get("url") == url and result.get("title") == title:
            return result
    result = {"id": route_id, "url": url, "title": title, **parse_detail(fetch(url))}
    cached.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result


def publish(catalog, database_url):
    # Administrative credentials are read only on the trusted uploader, never in Android.
    import google.auth
    from google.auth.transport.requests import Request
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/firebase.database", "https://www.googleapis.com/auth/userinfo.email"])
    credentials.refresh(Request())
    payload = json.dumps({"catalog": catalog, "meta": {"schemaVersion": 1, "updatedAt": catalog["updatedAt"], "routeCount": len(catalog["routes"])}}).encode()
    request = urllib.request.Request(database_url.rstrip("/") + "/transit.json", data=payload,
                                    headers={"Authorization": "Bearer " + credentials.token, "Content-Type": "application/json"}, method="PUT")
    with urllib.request.urlopen(request, timeout=180) as response:
        if response.status != 200:
            raise RuntimeError("Firebase aktarımı başarısız")
    print("Firebase kataloğu ve sürüm bilgisi birlikte güncellendi.", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "data/transit-catalog.json.gz")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--database-url", default=os.environ.get("FIREBASE_DATABASE_URL", ""))
    parser.add_argument("--resume", action="store_true", help="Only resume an interrupted run from today")
    args = parser.parse_args()
    if args.publish and not args.database_url:
        parser.error("Firebase Realtime Database URL gerekli")
    started = dt.datetime.now(dt.timezone.utc)
    cache_dir = ROOT / ".catalog-work" / started.strftime("%Y-%m-%d")
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not args.resume:
        for file in cache_dir.glob("*.json"):
            file.unlink()
    links = route_links(fetch(BASE + "/tum-hatlar"))
    routes, errors = {}, []
    print(f"{len(links)} hat indiriliyor…", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        jobs = {pool.submit(download_route, item, cache_dir): item[0] for item in links.items()}
        for future in concurrent.futures.as_completed(jobs):
            url = jobs[future]
            try:
                routes[url] = future.result()
            except Exception as error:
                errors.append(url)
                print(f"HATA: {url}: {type(error).__name__}: {error}", flush=True)
                if isinstance(error, RuntimeError) and "erisimi reddetti" in str(error):
                    for pending in jobs:
                        pending.cancel()
                    raise SystemExit(str(error))
            completed = len(routes) + len(errors)
            if completed % 20 == 0 or completed == len(links):
                print(f"{completed}/{len(links)} · başarılı {len(routes)} · hatalı {len(errors)}", flush=True)
    if errors:
        raise SystemExit("Eksik katalog yayımlanmadı. --resume ile tekrar deneyin.")
    # A changed source layout must never replace the working catalog with empty data.
    mapped = sum(bool(route["coordsG"] or route["coordsD"]) for route in routes.values())
    scheduled = sum(bool(route["days"]) for route in routes.values())
    if mapped < len(routes) // 2 or scheduled < len(routes) // 2:
        raise SystemExit("Kaynak veri biçimi değişmiş olabilir; harita/saat doğrulaması geçmedi. Firebase değiştirilmedi.")
    catalog = {"schemaVersion": 1, "updatedAt": started.isoformat(), "routes": [routes[url] for url in links]}
    encoded = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_bytes(gzip.compress(encoded, mtime=0))
    temporary.replace(args.output)
    print(f"Katalog kaydedildi: {len(routes)} hat · {len(encoded):,} bayt JSON · {args.output.stat().st_size:,} bayt sıkıştırılmış", flush=True)
    if args.publish:
        publish(catalog, args.database_url)


if __name__ == "__main__":
    main()
