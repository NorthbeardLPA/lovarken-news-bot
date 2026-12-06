import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "posted.json"
TEMPLATE_FILE = BASE_DIR / "template.txt"
SITE_URL = "https://lovarken.com"
USER_AGENT = "Mozilla/5.0 (LovarkenNewsBot)"


def env_int(name, default):
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        print(f"Настройка {name} должна быть числом, беру {default}")
        return default


STYLE = os.getenv("STYLE", "preview")
BUTTON_TEXT = os.getenv("BUTTON_TEXT", "Читать на сайте").strip()
EXTRA_BUTTONS = env_int("EXTRA_BUTTONS", 3)
PREVIEW_ABOVE = os.getenv("PREVIEW_ABOVE", "0") == "1"
NEWS_LINK = re.compile(r'<a\b[^>]*class="news-link"[^>]*>(.*?)</a>', re.S)
HREF = re.compile(r'href="([^"]*)"')
TRIBUTE_WEB = re.compile(r"^https://web\.tribute\.tg/s/([A-Za-z0-9_-]+)/?$")
START_COUNT = env_int("START_COUNT", 4)
GAP_MINUTES = env_int("GAP_MINUTES", 30)
MAX_AGE_DAYS = env_int("MAX_AGE_DAYS", 14)
MAX_FAILS = 3
STATE_LIMIT = 1000

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}


class TelegramError(Exception):
    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind


def load_state():
    if not STATE_FILE.exists():
        return None
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(state, list):
            state = {"posted": state}
        if not isinstance(state.get("posted"), list):
            raise ValueError
    except (ValueError, AttributeError):
        sys.exit("Файл posted.json повреждён. Ничего не публикую, чтобы не было повторов.")
    state.setdefault("last_post", 0)
    state.setdefault("failures", {})
    return state


def save_state(state):
    state["posted"] = state["posted"][-STATE_LIMIT:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def mark_done(state, item_id):
    state["posted"].append(item_id)
    state["failures"].pop(item_id, None)


def fetch_page(number):
    url = f"{SITE_URL}/data/news/page-{number}.json?t={int(time.time())}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as resp:
        data = json.load(resp)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("неожиданный формат списка новостей")
    news = [i for i in items if isinstance(i, dict) and i.get("id") and i.get("title")]
    return news, int(data.get("pages") or 1)


def fetch_news(all_pages=False):
    news, pages = fetch_page(1)
    if all_pages:
        for number in range(2, min(pages, 20) + 1):
            news += fetch_page(number)[0]
    return news


def news_link(item):
    return f"{SITE_URL}/post/{item['id']}"


def news_image(item):
    src = (item.get("img") or {}).get("src")
    return f"{SITE_URL}/{src}" if isinstance(src, str) and src else None


def telegram_friendly(url):
    match = TRIBUTE_WEB.match(url)
    if match:
        return f"https://t.me/tribute/app?startapp=s{match.group(1)}"
    return url


def extra_links(item):
    if EXTRA_BUTTONS <= 0:
        return []
    page = news_link(item)
    request = urllib.request.Request(
        f"{page}?t={int(time.time())}", headers={"User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(request, timeout=30) as resp:
        text = resp.read().decode("utf-8", "replace")
    links, seen = [], {page, page + ".html"}
    for match in NEWS_LINK.finditer(text):
        href = HREF.search(match.group(0))
        label = html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
        if not href or not label:
            continue
        url = urllib.parse.urljoin(page, html.unescape(href.group(1)))
        if urllib.parse.urlparse(url).scheme not in ("http", "https") or url in seen:
            continue
        seen.add(url)
        links.append((label[:40], telegram_friendly(url)))
        if len(links) >= EXTRA_BUTTONS:
            break
    return links


def parse_date(text):
    match = re.match(r"(\d{1,2})\s+(\w+)\s+(\d{4})", str(text or "").strip().lower())
    if not match or match.group(2) not in MONTHS:
        return None
    try:
        return date(int(match.group(3)), MONTHS[match.group(2)], int(match.group(1)))
    except ValueError:
        return None


def is_too_old(item):
    published = parse_date(item.get("date"))
    if not published or MAX_AGE_DAYS <= 0:
        return False
    return (date.today() - published).days > MAX_AGE_DAYS


def format_post(item):
    template = TEMPLATE_FILE.read_text(encoding="utf-8").strip()
    tag = re.sub(r"[^\w]", "", str(item.get("tag") or "").replace(" ", "_"))
    values = {
        "title": html.escape(str(item.get("title", ""))),
        "text": html.escape(str(item.get("text", ""))),
        "link": html.escape(news_link(item), quote=True),
        "date": html.escape(str(item.get("date", ""))),
        "tag": "#" + tag if tag else "",
    }
    text = re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def telegram(method, **params):
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/{method}"
    body = json.dumps(params).encode("utf-8")
    for attempt in range(3):
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}
        )
        status = 0
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as err:
            status = err.code
            try:
                data = json.load(err)
            except ValueError:
                data = {}
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(5)
                continue
            raise TelegramError("нет связи с Telegram", "stop") from None
        except (OSError, ValueError):
            raise TelegramError("Telegram не ответил вовремя, пост мог выйти", "unknown") from None

        if not isinstance(data, dict):
            data = {}
        if data.get("ok"):
            return data
        code = data.get("error_code") or status
        extra = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
        retry_after = extra.get("retry_after")
        if code == 429 and retry_after and attempt < 2:
            time.sleep(min(int(retry_after), 60) + 1)
            continue
        description = str(data.get("description", ""))[:200]
        kind = "rejected" if code == 400 else "stop"
        raise TelegramError(f"Telegram отказал ({code}): {description}", kind)
    raise TelegramError("Telegram просит подождать", "stop")


def buttons(item, extra):
    keyboard = [[{"text": BUTTON_TEXT, "url": news_link(item)}]] if BUTTON_TEXT else []
    keyboard += [[{"text": label, "url": url}] for label, url in extra]
    return {"reply_markup": {"inline_keyboard": keyboard}} if keyboard else {}


def publish(item, text, extra=()):
    channel = os.environ["CHANNEL_ID"]
    image = news_image(item)
    if STYLE == "photo" and image and len(text) <= 1024:
        try:
            telegram("sendPhoto", chat_id=channel, photo=image, caption=text,
                     parse_mode="HTML", **buttons(item, extra))
            return
        except TelegramError as err:
            if err.kind != "rejected":
                raise
            print(f"  фото не отправилось ({err}), публикую текстом")
    telegram(
        "sendMessage",
        chat_id=channel,
        text=text,
        parse_mode="HTML",
        link_preview_options={
            "url": news_link(item),
            "prefer_large_media": True,
            "show_above_text": PREVIEW_ABOVE,
        },
        **buttons(item, extra),
    )


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    dry_run = "--dry-run" in sys.argv

    if not dry_run and not (os.environ.get("BOT_TOKEN") and os.environ.get("CHANNEL_ID")):
        sys.exit("Не заданы BOT_TOKEN и/или CHANNEL_ID")
    if STYLE not in ("preview", "photo"):
        print(f"Неизвестный STYLE={STYLE}, использую preview")

    state = load_state()
    first_run = state is None

    try:
        news = fetch_news(all_pages=first_run)
    except (OSError, ValueError, TypeError) as err:
        sys.exit(f"Не удалось прочитать новости сайта: {err}")

    if first_run:
        if not news:
            sys.exit("Сайт отдал пустой список новостей. Первый запуск отложен.")
        state = {"posted": [i["id"] for i in news[START_COUNT:]], "last_post": 0, "failures": {}}
        print(f"Первый запуск: пропускаю {len(news) - min(START_COUNT, len(news))} старых новостей.")
        if not dry_run:
            save_state(state)

    news.reverse()
    seen = set(state["posted"])
    queue = []
    for item in news:
        if item["id"] in seen:
            continue
        if is_too_old(item):
            print(f"Пропускаю, старше {MAX_AGE_DAYS} дней: {item['title']}")
            mark_done(state, item["id"])
            seen.add(item["id"])
            continue
        queue.append(item)
    if not dry_run:
        save_state(state)

    if not queue:
        print("Новых новостей нет.")
        return

    print(f"В очереди: {len(queue)}")
    for item in queue:
        print(f"  {item.get('date', '')}  {item['title']}")

    wait = state["last_post"] + GAP_MINUTES * 60 - 120 - time.time()
    if wait > 0 and not dry_run:
        print(f"Перерыв между постами: следующий примерно через {int(wait // 60) + 1} мин.")
        return

    failed = False
    for item in queue:
        text = format_post(item)
        print("-" * 40)
        print(text)
        try:
            extra = extra_links(item)
        except (OSError, ValueError) as err:
            print(f"  Страница новости не открылась ({err}), попробую в следующий раз")
            failed = True
            break
        for label, url in extra:
            print(f"  [кнопка: {label} → {url}]")
        if dry_run:
            return
        try:
            publish(item, text, extra)
        except TelegramError as err:
            print(f"  ОШИБКА: {err}")
            failed = True
            if err.kind == "unknown":
                mark_done(state, item["id"])
                state["last_post"] = int(time.time())
                save_state(state)
                print("  Проверьте канал: если поста нет, опубликуйте его вручную.")
                break
            if err.kind == "stop":
                break
            fails = state["failures"].get(item["id"], 0) + 1
            state["failures"][item["id"]] = fails
            if fails >= MAX_FAILS:
                print(f"  Telegram отклонил новость {fails} раза, больше не пробую.")
                mark_done(state, item["id"])
            save_state(state)
            continue
        mark_done(state, item["id"])
        state["last_post"] = int(time.time())
        save_state(state)
        print("Опубликовано.")
        break

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
