#!/usr/bin/env python3
"""Мониторинг новых объявлений otomoto.pl / olx.pl -> Telegram.

Не использует LLM, поэтому токены не тратятся. Запускать по cron каждые 30 минут.
"""
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
# Где хранить состояние: STATE_PATH (явно) или Volume Railway, иначе рядом со скриптом
_state_dir = os.environ.get("STATE_PATH") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
STATE_FILE = (Path(_state_dir) / "seen.json") if _state_dir else (BASE / "seen.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml",
}
MAX_SEEN = 5000
FAIL_ALERT_AFTER = 3


# ---------- утилиты ----------
def walk(obj):
    """Обходит вложенный JSON, отдавая все словари."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def source_of(url):
    host = urlparse(url).netloc
    if "otomoto" in host:
        return "otomoto"
    if "olx" in host:
        return "olx"
    raise ValueError(f"Неизвестный сайт: {url}")


def ensure_sorted(url, kind):
    """Добавляет сортировку «новые сверху», если её нет в ссылке."""
    p = urlparse(url)
    q = dict(parse_qsl(p.query, keep_blank_values=True))
    # Всегда «новые сверху», даже если в ссылке другая сортировка (например, по цене):
    # иначе свежие объявления могут не попасть на первую страницу.
    if kind == "otomoto":
        q["search[order]"] = "created_at_first:desc"
    else:
        q["search[order]"] = "created_at:desc"
    return urlunparse(p._replace(query=urlencode(q, safe="[]:")))


def fmt_price(value, currency="PLN"):
    try:
        n = int(float(value))
        return f"{n:,}".replace(",", " ") + f" {currency}"
    except (TypeError, ValueError):
        return None


# ---------- парсеры ----------
def parse_otomoto(page_html):
    """Основной способ: карточки <article> в HTML. Запасной: JSON из __NEXT_DATA__."""
    soup = BeautifulSoup(page_html, "html.parser")
    ads, seen_ids = [], set()
    for art in soup.select("article[data-id]"):
        link = art.select_one('a[href*="/oferta/"]')
        if not link:
            continue  # рекламные/пустые блоки
        url = urljoin("https://www.otomoto.pl", link["href"]).split("?")[0].split("#")[0]
        h = art.select_one("h1, h2, h3")
        title = (h or link).get_text(" ", strip=True) or "(без названия)"
        m = re.search(r"ID(\w+)\.html", url)
        ad_id = "otomoto:" + (m.group(1) if m else art["data-id"])
        if ad_id in seen_ids:
            continue
        seen_ids.add(ad_id)

        pieces = list(art.stripped_strings)
        price = None
        for i, t in enumerate(pieces):
            if t in ("PLN", "EUR", "zł") and i > 0 and re.fullmatch(r"[\d\s .,]+", pieces[i - 1]):
                price = fmt_price(re.sub(r"[^\d]", "", pieces[i - 1]), "PLN" if t == "zł" else t)
                break

        details = []
        for dd in art.find_all("dd"):  # год, пробег, топливо, коробка
            txt = dd.get_text(" ", strip=True)
            if txt and txt not in details:
                details.append(txt)
        paras = [p.get_text(" ", strip=True) for p in art.find_all("p")]
        specs = next((p for p in paras if re.search(r"\bcm3\b|\bKM\b|\bkW\b", p)), None)
        if specs:
            details.append(specs)
        seller = next((p.split("•")[0].strip() for p in paras if "sprzedawca" in p.lower()), None)
        if seller:
            details.append(seller)
        where = next((p for p in paras if re.search(r"\(.+\)$", p) and "•" not in p), None)

        ads.append({"id": ad_id, "title": title, "price": price,
                    "details": " • ".join(details), "where": where, "url": url})
    if ads:
        return ads
    try:
        ads = parse_otomoto_json(page_html)
    except RuntimeError:
        ads = []
    if not ads and "/osobowe/oferta/" in page_html:
        raise RuntimeError("otomoto: ссылки на объявления есть, но карточки не разобраны (смена вёрстки?)")
    return ads


def parse_otomoto_json(page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        raise RuntimeError("otomoto: не найден __NEXT_DATA__ (возможно, блокировка или смена вёрстки)")
    data = json.loads(tag.string)
    ads, seen_ids = [], set()
    for d in walk(data):
        url = d.get("url")
        title = d.get("title")
        if not (isinstance(url, str) and isinstance(title, str)):
            continue
        if "otomoto.pl" not in url or "/oferta/" not in url:
            continue
        m = re.search(r"ID(\w+)\.html", url)
        ad_id = "otomoto:" + (m.group(1) if m else str(d.get("id") or url))
        if ad_id in seen_ids:
            continue
        seen_ids.add(ad_id)

        price = None
        p = d.get("price")
        if isinstance(p, dict):
            amt = p.get("amount") if isinstance(p.get("amount"), dict) else p
            price = fmt_price(amt.get("value") or amt.get("units"), amt.get("currencyCode", "PLN"))

        details = []
        pd_ = d.get("parametersDict")
        if isinstance(pd_, dict):
            for key in ("year", "mileage", "fuel_type", "gearbox", "engine_power"):
                item = pd_.get(key)
                if isinstance(item, dict):
                    vals = item.get("values")
                    label = None
                    if isinstance(vals, list) and vals and isinstance(vals[0], dict):
                        label = vals[0].get("label") or vals[0].get("value")
                    if label:
                        details.append(str(label))
        loc = d.get("location")
        if isinstance(loc, dict):
            city = (loc.get("city") or {}).get("name") if isinstance(loc.get("city"), dict) else None
            region = (loc.get("region") or {}).get("name") if isinstance(loc.get("region"), dict) else None
            where = ", ".join(x for x in (city, region) if x)
        else:
            where = None
        ads.append({"id": ad_id, "title": title, "price": price,
                    "details": " • ".join(details), "where": where, "url": url})
    return ads


def parse_olx(page_html, base="https://www.olx.pl"):
    soup = BeautifulSoup(page_html, "html.parser")
    cards = soup.select('div[data-cy="l-card"]')
    if not cards:
        raise RuntimeError("olx: карточки не найдены (возможно, блокировка или смена вёрстки)")
    ads = []
    for c in cards:
        a = c.find("a", href=True)
        if not a:
            continue
        url = urljoin(base, a["href"]).split("#")[0]
        title_el = c.find(["h4", "h6"])
        title = title_el.get_text(" ", strip=True) if title_el else "(без названия)"
        price_el = c.select_one('[data-testid="ad-price"]')
        loc_el = c.select_one('[data-testid="location-date"]')
        path = urlparse(url).path
        ads.append({"id": "olx:" + path, "title": title,
                    "price": price_el.get_text(" ", strip=True) if price_el else None,
                    "details": "", "where": loc_el.get_text(" ", strip=True) if loc_el else None,
                    "url": url})
    return ads


PARSERS = {"otomoto": parse_otomoto, "olx": parse_olx}


def fetch_ads(url):
    kind = source_of(url)
    r = requests.get(ensure_sorted(url, kind), headers=HEADERS, timeout=25)
    r.raise_for_status()
    return PARSERS[kind](r.text)


# ---------- Telegram ----------
def tg_send(token, chat_id, text):
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    for _ in range(3):
        r = requests.post(api, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                     "disable_web_page_preview": False}, timeout=20)
        if r.status_code == 429:
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Telegram: слишком много запросов")


def format_ad(ad, search_name):
    esc = html.escape
    lines = [f"🚗 <b>{esc(ad['title'])}</b>"]
    if ad["price"]:
        lines.append(f"💰 {esc(ad['price'])}")
    if ad["details"]:
        lines.append(f"⚙️ {esc(ad['details'])}")
    if ad["where"]:
        lines.append(f"📍 {esc(ad['where'])}")
    lines.append(f"🔎 {esc(search_name)}")
    lines.append(f'<a href="{esc(ad["url"], quote=True)}">Открыть объявление</a>')
    return "\n".join(lines)


# ---------- основной цикл ----------
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main():
    cfg = load_json(CONFIG_FILE, None)
    if cfg is None:
        sys.exit("Нет config.json")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg["telegram"]["token"]
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or cfg["telegram"]["chat_id"]
    cap = int(cfg.get("max_messages_per_run", 15))

    # Тестовый режим: SEND_TEST=1 -> отправить пробное сообщение и выйти, состояние не трогаем
    if os.environ.get("SEND_TEST"):
        first = cfg["searches"][0]
        ads = fetch_ads(first["url"])
        tg_send(token, chat_id, "🧪 Тест бота: так будут выглядеть новые объявления")
        if ads:
            tg_send(token, chat_id, format_ad(ads[0], first["name"]))
        print(f"[тест] отправлено тестовое сообщение, объявлений на странице: {len(ads)}")
        return

    state = load_json(STATE_FILE, {})
    seen = state.setdefault("seen", {})
    fails = state.setdefault("fails", {})
    inited = set(state.setdefault("initialized", []))

    sent = 0
    for s in cfg["searches"]:
        name, url = s["name"], s["url"]
        try:
            ads = fetch_ads(url)
            fails[name] = 0
        except Exception as e:  # noqa: BLE001
            fails[name] = fails.get(name, 0) + 1
            print(f"[{name}] ошибка: {e}", file=sys.stderr)
            if fails[name] == FAIL_ALERT_AFTER:
                tg_send(token, chat_id,
                        f"⚠️ Поиск «{html.escape(name)}» не работает {FAIL_ALERT_AFTER} раза подряд:\n"
                        f"<code>{html.escape(str(e))[:300]}</code>")
            continue

        new = [a for a in ads if a["id"] not in seen]
        if name not in inited:
            # первый запуск: запоминаем текущие объявления, не заваливая чат
            for a in new:
                seen[a["id"]] = int(time.time())
            inited.add(name)
            print(f"[{name}] инициализация: {len(new)} объявлений помечено как просмотренные")
            continue

        for a in reversed(new):  # старые сначала
            if sent >= cap:
                break  # остальное уйдёт в следующий запуск
            tg_send(token, chat_id, format_ad(a, name))
            seen[a["id"]] = int(time.time())
            sent += 1
            time.sleep(0.5)
        print(f"[{name}] найдено {len(ads)}, новых {len(new)}")

    if len(seen) > MAX_SEEN:
        for k, _ in sorted(seen.items(), key=lambda kv: kv[1])[: len(seen) - MAX_SEEN]:
            del seen[k]
    state["initialized"] = sorted(inited)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()