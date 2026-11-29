"""Пошук контактів для листування: email і соцмережі.

Джерела (лише дозволені):
  1. Власний сайт СТО — головна сторінка (вже завантажується) + сторінка "Контакти" (1 додатковий запит).
  2. Brave Search API (офіційний платний API з ключем) — пошук соцмереж за назвою і містом.
Google/Instagram/Facebook напряму НЕ парсимо: це заборонено їхніми правилами.
"""

import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Хибні "адреси": імена файлів (logo@2x.png), службові домени конструкторів сайтів, приклади.
EMAIL_JUNK = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|css|js)$|@(?:[\w-]+\.)*(?:example\.|sentry|wixpress\.com|domain\.)", re.I)

# Службові шляхи соцмереж, які не є сторінкою бізнесу.
IG_RESERVED = {"p", "reel", "reels", "explore", "stories", "accounts", "tv", "direct", "about", "developer", "legal"}
FB_RESERVED = {"sharer", "sharer.php", "share", "share.php", "dialog", "plugins", "tr", "login", "login.php", "events", "watch", "photo", "photo.php", "permalink.php", "story.php", "hashtag", "help", "policies", "privacy", "pages", "groups", "search", "marketplace", "gaming", "reel"}
TG_RESERVED = {"share", "s", "iv", "addstickers", "proxy", "socks", "setlanguage"}

CONTACT_PAGE_RE = re.compile(r"(?i)contact|kontakt|контакт|zv-?jazok|зв.?язок|about|pro-nas|про-нас")
SEARCH_CACHE = Path(".cache/search")
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"

# Загальні слова в назвах СТО — за ними не можна зрозуміти, що знайдена сторінка саме цього бізнесу.
GENERIC_WORDS = {"сто", "авто", "автосервіс", "автосервис", "сервіс", "сервис", "service", "auto", "car", "cars", "ремонт", "шиномонтаж", "центр", "center", "centre", "майстерня", "станція", "технічного", "обслуговування", "автомайстерня", "garage", "гараж", "плюс", "plus", "для", "and"}
TRANSLIT = str.maketrans({"а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "iu", "я": "ia", "ы": "y", "э": "e", "ё": "e", "ъ": ""})


def clean_emails(candidates):
    # Залишаємо лише схожі на справжні адреси, без дублікатів, у нижньому регістрі.
    seen = []
    for raw in candidates:
        email = raw.strip().strip(".,;:").lower()
        if EMAIL_RE.fullmatch(email) and not EMAIL_JUNK.search(email) and email not in seen:
            seen.append(email)
    return seen[:3]


def normalize_social(url):
    """Канонічне посилання на профіль бізнесу або "" (якщо це пост, кнопка "поділитися" тощо)."""
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.").removeprefix("uk-ua.").removeprefix("ru-ru.")
    parts = [p for p in parsed.path.split("/") if p]
    if host == "instagram.com" and parts and parts[0].lower() not in IG_RESERVED and re.fullmatch(r"[A-Za-z0-9_.]{2,30}", parts[0]):
        return f"https://www.instagram.com/{parts[0]}/"
    if host in ("facebook.com", "fb.com"):
        if parts and parts[0] == "profile.php":
            m = re.search(r"(?:^|&)id=(\d+)", parsed.query)
            return f"https://www.facebook.com/profile.php?id={m.group(1)}" if m else ""
        if parts and parts[0].lower() not in FB_RESERVED and re.fullmatch(r"[A-Za-z0-9.\-]{3,}", parts[0]):
            return f"https://www.facebook.com/{parts[0]}"
        return ""
    if host == "tiktok.com" and parts and parts[0].startswith("@"):
        return f"https://www.tiktok.com/{parts[0]}"
    if host in ("t.me", "telegram.me") and parts and parts[0].lower() not in TG_RESERVED and re.fullmatch(r"[A-Za-z0-9_]{4,}", parts[0]):
        return f"https://t.me/{parts[0]}"
    return ""


def extract_contacts(soup):
    """Email, соцмережі й посилання на месенджери з однієї HTML-сторінки."""
    hrefs = [a.get("href", "").strip() for a in soup.find_all("a", href=True)]
    mailtos = [h.split(":", 1)[1].split("?")[0] for h in hrefs if h.lower().startswith("mailto:")]
    emails = clean_emails(mailtos + EMAIL_RE.findall(soup.get_text(" ")))
    socials = list(dict.fromkeys(filter(None, (normalize_social(h) for h in hrefs))))
    # Viber/WhatsApp-посилання з номером; кнопки "поділитися" — не контакти.
    messengers = sorted({h for h in hrefs if re.match(r"(?i)(?:viber://chat|https?://(?:wa\.me/\d|api\.whatsapp\.com/send\?phone=))", h)})
    return {"emails": emails, "socials": socials[:5], "messengers": messengers[:3]}


def find_contact_page(soup, base_url):
    """Посилання на сторінку контактів того ж сайту (або "")."""
    base_host = (urlparse(base_url).hostname or "").removeprefix("www.")
    for a in soup.find_all("a", href=True):
        href, text = a["href"].strip(), a.get_text(" ", strip=True)
        if not (CONTACT_PAGE_RE.search(href) or CONTACT_PAGE_RE.search(text)):
            continue
        url = urljoin(base_url, href)
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https") and (parsed.hostname or "").removeprefix("www.") == base_host and url.split("#")[0].rstrip("/") != base_url.split("#")[0].rstrip("/"):
            return url.split("#")[0]
    return ""


def name_tokens(name):
    """Значущі слова з назви (оригінал + транслітерація) для перевірки, що знайдена сторінка — та сама."""
    words = re.findall(r"[^\W_]{3,}", name.casefold())
    tokens = set()
    for w in words:
        if w in GENERIC_WORDS:
            continue
        tokens.add(w)
        tokens.add(w.translate(TRANSLIT))
    return tokens


def brave_search(session, api_key, query, cache_days=30, log=print):
    """Один запит до Brave Search API з кешем на диску (повторні запуски не витрачають кредити)."""
    SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
    path = SEARCH_CACHE / (hashlib.sha256(query.encode("utf-8")).hexdigest()[:16] + ".json")
    if path.exists() and time.time() - path.stat().st_mtime < cache_days * 86400:
        return json.loads(path.read_text(encoding="utf-8"))
    response = session.get(BRAVE_URL, params={"q": query, "count": 10}, headers={"X-Subscription-Token": api_key, "Accept": "application/json"}, timeout=(10, 20))
    if response.status_code in (401, 403):
        raise PermissionError("Brave Search API відхилив ключ (перевірте BRAVE_API_KEY)")
    if response.status_code == 429:
        raise RuntimeError("Brave Search API: перевищено ліміт запитів або вичерпано кредити")
    response.raise_for_status()
    results = [{"url": r.get("url", ""), "title": r.get("title", ""), "description": r.get("description", "")} for r in response.json().get("web", {}).get("results", [])]
    path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    return results


def search_socials(session, api_key, name, city_name, log=print):
    """Соцмережі-кандидати для СТО. Повертає [] якщо назва надто загальна (напр. просто "СТО")."""
    tokens = name_tokens(name)
    if not tokens:
        return []
    results = brave_search(session, api_key, f'"{name}" {city_name} instagram OR facebook', log=log)
    found = []
    for r in results:
        social = normalize_social(r["url"])
        if not social:
            continue
        # Кандидат лише якщо в URL/заголовку/описі є значуще слово з назви — інакше це чужа сторінка.
        haystack = f"{r['url']} {r['title']} {r['description']}".casefold()
        if any(t in haystack for t in tokens) and social not in found:
            found.append(social)
    return found[:3]
