#!/usr/bin/env python3
"""Мониторинг новых объявлений otomoto.pl / olx.pl -> Telegram.

Не использует LLM, поэтому токены не тратятся. Работает постоянно: проверяет поиски каждые 30 минут
и принимает команды из Telegram (добавить/удалить ссылку). RUN_ONCE=1 — одна проверка и выход (cron).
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
DATA_DIR = Path(_state_dir) if _state_dir else BASE
STATE_FILE = DATA_DIR / "seen.json"
SEARCHES_FILE = DATA_DIR / "searches.json"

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
def tg_send(token, chat_id, text, preview=True):
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    for _ in range(3):
        r = requests.post(api, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                     "disable_web_page_preview": not preview}, timeout=20)
        if r.status_code == 429:
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        if not r.ok:  # показываем причину от Telegram, а не просто "400 Bad Request"
            raise RuntimeError(f"Telegram {r.status_code}: {r.json().get('description', r.text)}")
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


# ---------- состояние и список поисков ----------
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_state():
    state = load_json(STATE_FILE, {})
    state.setdefault("seen", {})
    state.setdefault("fails", {})
    state.setdefault("initialized", [])
    state.setdefault("tg_offset", 0)
    return state


def save_state(state):
    seen = state["seen"]
    if len(seen) > MAX_SEEN:
        for k, _ in sorted(seen.items(), key=lambda kv: kv[1])[: len(seen) - MAX_SEEN]:
            del seen[k]
    save_json(STATE_FILE, state)


def load_searches(cfg):
    """Список поисков хранится в searches.json (на Volume) и меняется командами в Telegram.
    При первом запуске он заполняется из config.json."""
    data = load_json(SEARCHES_FILE, None)
    if data is None:
        data = [{"name": s["name"], "url": s["url"]} for s in cfg.get("searches", [])]
        save_json(SEARCHES_FILE, data)
    return data


# ---------- проверка объявлений ----------
def scan(token, chat_id, cfg, state, searches=None):
    """Проверяет поиски, шлёт новые объявления. Возвращает число отправленных сообщений."""
    searches = load_searches(cfg) if searches is None else searches
    seen, fails = state["seen"], state["fails"]
    inited = set(state["initialized"])
    cap = int(cfg.get("max_messages_per_run", 15))
    sent = 0
    for s in searches:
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
                        f"<code>{html.escape(str(e))[:300]}</code>", preview=False)
            continue

        new = [a for a in ads if a["id"] not in seen]
        if name not in inited:
            # первая проверка нового поиска: запоминаем текущие объявления, чат не засоряем
            for a in new:
                seen[a["id"]] = int(time.time())
            inited.add(name)
            print(f"[{name}] инициализация: {len(new)} объявлений помечено как просмотренные")
            continue

        for a in reversed(new):  # старые сначала
            if sent >= cap:
                break  # остальное уйдёт в следующую проверку
            tg_send(token, chat_id, format_ad(a, name))
            seen[a["id"]] = int(time.time())
            sent += 1
            time.sleep(0.5)
        print(f"[{name}] найдено {len(ads)}, новых {len(new)}")
    state["initialized"] = sorted(inited)
    save_state(state)
    return sent


# ---------- команды из Telegram ----------
URL_RE = re.compile(r"https?://\S+")
HELP = (
    "Я слежу за новыми объявлениями на otomoto.pl и olx.pl.\n\n"
    "Просто пришлите ссылку на поиск, и я добавлю её. Можно с названием:\n"
    "<code>/add ссылка Моё название</code>\n\n"
    "/list — мои поиски\n"
    "/remove 2 — удалить поиск №2\n"
    "/check — проверить прямо сейчас\n"
    "/help — эта справка"
)


def default_name(url):
    kind = source_of(url)
    skip = {"osobowe", "motoryzacja", "samochody", "d"}
    parts = [x for x in urlparse(url).path.split("/") if x and x not in skip]
    label = "/".join(parts[:3]) or "поиск"
    return f"{'Otomoto' if kind == 'otomoto' else 'OLX'}: {label}"[:60]


def unique_name(name, searches):
    names = {s["name"] for s in searches}
    if name not in names:
        return name
    i = 2
    while f"{name} ({i})" in names:
        i += 1
    return f"{name} ({i})"


def cmd_add(rest, token, chat_id, cfg, state):
    m = URL_RE.search(rest)
    if not m:
        tg_send(token, chat_id, "Пришлите ссылку на поиск otomoto.pl или olx.pl.", preview=False)
        return
    url = m.group(0).rstrip(".,;)")
    name = (rest.replace(m.group(0), "").strip() or "")[:60]
    try:
        source_of(url)
    except ValueError:
        tg_send(token, chat_id, "Я понимаю только ссылки otomoto.pl и olx.pl.", preview=False)
        return
    searches = load_searches(cfg)
    if any(s["url"] == url for s in searches):
        tg_send(token, chat_id, "Такая ссылка уже есть в списке (/list).", preview=False)
        return
    try:
        ads = fetch_ads(url)
    except Exception as e:  # noqa: BLE001
        tg_send(token, chat_id,
                f"Не получилось открыть эту ссылку, поэтому не добавил:\n<code>{html.escape(str(e))[:300]}</code>",
                preview=False)
        return
    name = unique_name(name or default_name(url), searches)
    now = int(time.time())
    for a in ads:  # текущие объявления считаем уже просмотренными
        state["seen"].setdefault(a["id"], now)
    if name not in state["initialized"]:
        state["initialized"].append(name)
    searches.append({"name": name, "url": url})
    save_json(SEARCHES_FILE, searches)
    save_state(state)
    tg_send(token, chat_id,
            f"✅ Добавил: <b>{html.escape(name)}</b>\nСейчас в поиске {len(ads)} объявлений, "
            f"их запомнил. Пришлю только новые.\nВсего поисков: {len(searches)}.", preview=False)


def cmd_list(token, chat_id, cfg):
    searches = load_searches(cfg)
    if not searches:
        tg_send(token, chat_id, "Список пуст. Пришлите ссылку на поиск, чтобы добавить.", preview=False)
        return
    # ссылка под названием: длинные URL не съедают лимит Telegram в 4096 символов
    lines = [f"{i}. <a href=\"{html.escape(s['url'])}\">{html.escape(s['name'])}</a>"
             for i, s in enumerate(searches, 1)]
    tg_send(token, chat_id, "Мои поиски:\n\n" + "\n\n".join(lines), preview=False)


def cmd_remove(rest, token, chat_id, cfg, state):
    searches = load_searches(cfg)
    try:
        idx = int(rest.strip()) - 1
        if not 0 <= idx < len(searches):
            raise ValueError
    except ValueError:
        tg_send(token, chat_id, "Укажите номер из списка, например: /remove 2 (см. /list).", preview=False)
        return
    gone = searches.pop(idx)
    save_json(SEARCHES_FILE, searches)
    state["fails"].pop(gone["name"], None)
    if gone["name"] in state["initialized"]:
        state["initialized"].remove(gone["name"])
    save_state(state)
    tg_send(token, chat_id, f"🗑 Удалил: <b>{html.escape(gone['name'])}</b>. Осталось поисков: {len(searches)}.",
            preview=False)


def handle_message(text, token, chat_id, cfg, state):
    text = text.strip()
    if not text:
        return
    if not text.startswith("/"):
        if URL_RE.search(text):  # просто прислали ссылку
            cmd_add(text, token, chat_id, cfg, state)
        return
    cmd, _, rest = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    if cmd in ("/start", "/help"):
        tg_send(token, chat_id, HELP, preview=False)
    elif cmd == "/add":
        cmd_add(rest, token, chat_id, cfg, state)
    elif cmd == "/list":
        cmd_list(token, chat_id, cfg)
    elif cmd == "/remove":
        cmd_remove(rest, token, chat_id, cfg, state)
    elif cmd == "/check":
        tg_send(token, chat_id, "Проверяю…", preview=False)
        n = scan(token, chat_id, cfg, state)
        tg_send(token, chat_id, f"Готово. Новых объявлений отправлено: {n}.", preview=False)
    else:
        tg_send(token, chat_id, "Не знаю такой команды. /help — список команд.", preview=False)


def poll_updates(token, offset, timeout):
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                     params={"offset": offset, "timeout": timeout, "allowed_updates": '["message"]'},
                     timeout=timeout + 15)
    r.raise_for_status()
    return r.json().get("result", [])


# ---------- запуск ----------
def run_loop(token, chat_id, cfg):
    interval = int(cfg.get("check_interval_minutes", 30)) * 60
    state = load_state()
    offset = state["tg_offset"]
    last_scan = 0.0
    print("Бот запущен: проверка каждые", interval // 60, "мин, команды из Telegram включены")
    while True:
        if time.time() - last_scan >= interval:
            try:
                scan(token, chat_id, cfg, state)
            except Exception as e:  # noqa: BLE001
                print(f"ошибка проверки: {e}", file=sys.stderr)
            last_scan = time.time()
        try:
            updates = poll_updates(token, offset, 30)
        except Exception as e:  # noqa: BLE001
            print(f"ошибка Telegram: {e}", file=sys.stderr)
            time.sleep(10)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            # Команды принимаем только из вашего чата
            if str((msg.get("chat") or {}).get("id")) != str(chat_id):
                continue
            try:
                handle_message(msg.get("text") or "", token, chat_id, cfg, state)
            except Exception as e:  # noqa: BLE001
                print(f"ошибка команды: {e}", file=sys.stderr)
                try:
                    tg_send(token, chat_id, f"Ошибка: <code>{html.escape(str(e))[:300]}</code>", preview=False)
                except Exception:  # noqa: BLE001
                    pass
        if updates:
            state["tg_offset"] = offset
            save_state(state)


def main():
    cfg = load_json(CONFIG_FILE, None)
    if cfg is None:
        sys.exit("Нет config.json")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg["telegram"]["token"]
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or cfg["telegram"]["chat_id"]

    if os.environ.get("RUN_ONCE"):  # режим для cron: одна проверка и выход
        scan(token, chat_id, cfg, load_state())
        return
    run_loop(token, chat_id, cfg)


if __name__ == "__main__":
    main()
