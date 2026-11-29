"""Пошук потенційних клієнтів серед СТО на основі відкритих даних OpenStreetMap.

Джерело: © OpenStreetMap contributors, ODbL (https://www.openstreetmap.org/copyright).
Дані OSM не підтверджують, що підприємство зараз працює.
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

import contacts_store
from contact_finder import clean_emails, extract_contacts, find_contact_page, normalize_social, search_socials
from google_places import DEFAULT_MONTHLY_LIMIT, GooglePlacesError, PlacesClient, used_this_month
from overpass_client import DEFAULT_ENDPOINTS, OverpassError, build_car_repair_query, fetch_elements

CITIES = {
    "kyiv": (50.4501, 30.5234),
    "lviv": (49.8397, 24.0297),
    "odesa": (46.4825, 30.7233),
    "dnipro": (48.4647, 35.0462),
    "kharkiv": (49.9935, 36.2304),
    "vinnytsia": (49.2331, 28.4682),
    "ternopil": (49.5535, 25.5948),
    "ivano-frankivsk": (48.9226, 24.7111),
    "chernivtsi": (48.2915, 25.9403),
    "lutsk": (50.7472, 25.3254),
}
CITY_NAMES_UK = {"kyiv": "Київ", "lviv": "Львів", "odesa": "Одеса", "dnipro": "Дніпро", "kharkiv": "Харків", "vinnytsia": "Вінниця", "ternopil": "Тернопіль", "ivano-frankivsk": "Івано-Франківськ", "chernivtsi": "Чернівці", "lutsk": "Луцьк"}

# Без вигаданої адреси: публічні сервери можуть відхиляти шаблонні контакти. Свій контакт додавайте через --user-agent.
USER_AGENT = "STOLeadFinder/1.0 (personal research)"
SOCIAL_DOMAINS = ("instagram.com", "facebook.com", "t.me", "telegram.me", "tiktok.com", "linktr.ee")
CLOSED_WORDS = ("closed", "зачинено назавжди", "закрито назавжди", "не працює", "ліквідовано")
CACHE_DIR = Path(".cache/overpass")
MESSENGER_TAGS = {"telegram": ("contact:telegram", "telegram"), "viber": ("contact:viber", "viber"), "whatsapp": ("contact:whatsapp", "whatsapp")}
PRIORITY_RANK = {"high": 3, "medium": 2, "low": 1, "excluded": 0}
FIELDNAMES = ["name", "city", "address", "latitude", "longitude", "opening_hours", "phone", "email", "messengers", "website", "social", "found_socials", "has_website", "website_status", "website_title", "website_has_form", "website_has_prices", "last_osm_edit", "osm_age_days", "activity_score", "activity_status", "sales_score", "sales_priority", "reason", "business_status", "google_rating", "google_reviews", "last_review_days", "lead_id", "source_url", "osm_url", "source", "checked_at", "reviewed", "contact_status"]


def load_dotenv(path=".env"):
    """Читає ключі з файлу .env (рядки KEY=value). Змінні, вже задані в системі, не перезаписує."""
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return  # файлу немає — нічого страшного
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip().strip('"').strip("'")
        if key and value and not os.environ.get(key):
            os.environ[key] = value


def first(tags, *names):
    return next((str(tags[n]).strip() for n in names if tags.get(n)), "")


def normalize_url(raw):
    raw = (raw or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("https://", "http://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return raw


def is_social(url):
    hostname = (urlparse(url).hostname or "").lower()
    return any(hostname == d or hostname.endswith("." + d) for d in SOCIAL_DOMAINS)


def osm_age(timestamp):
    if not timestamp:
        return None
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        return max(0, (datetime.now(timezone.utc) - dt).days)
    except ValueError:
        return None


def distance_m(lat1, lon1, lat2, lon2):
    # Відстань по поверхні Землі (формула гаверсинусів), метри.
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(a))


def element_coords(item):
    # Вузли мають lat/lon, лінії та відношення — center (через "out center").
    if "lat" in item and "lon" in item:
        return item["lat"], item["lon"]
    center = item.get("center") or {}
    if "lat" in center and "lon" in center:
        return center["lat"], center["lon"]
    return None, None


def load_cache(query, max_age_hours):
    # Кеш потрібен, щоб не навантажувати публічний Overpass при повторних запусках з тими ж параметрами.
    path = CACHE_DIR / (hashlib.sha256(query.encode("utf-8")).hexdigest()[:16] + ".json")
    if max_age_hours <= 0 or not path.exists():
        return path, None
    if time.time() - path.stat().st_mtime > max_age_hours * 3600:
        return path, None
    try:
        return path, json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return path, None


def fetch_osm(session, lat, lon, radius, endpoints=DEFAULT_ENDPOINTS, read_timeout=90, cache_hours=0, log=print):
    # Шукаємо вузли, лінії та відношення СТО поблизу вибраного центру.
    query = build_car_repair_query(lat, lon, radius, server_timeout=max(25, read_timeout - 15))
    cache_path, elements = load_cache(query, cache_hours)
    if elements is not None:
        log(f"  Дані Overpass взято з кешу: {cache_path} (див. --cache-hours)")
    else:
        elements = fetch_elements(session, query, endpoints=endpoints, read_timeout=read_timeout, log=log)
        if cache_hours > 0:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(elements, ensure_ascii=False), encoding="utf-8")
    # Запит іде по прямокутнику — відкидаємо об'єкти в кутах, що далі за радіус.
    result = []
    for item in elements:
        item_lat, item_lon = element_coords(item)
        if item_lat is not None and distance_m(lat, lon, item_lat, item_lon) <= radius:
            result.append(item)
    return result


def phone_key(phone):
    # Порівнюємо лише перший номер і останні 9 цифр: "+380 67 123 45 67" == "067-123-45-67".
    digits = re.sub(r"\D", "", re.split(r"[;,]", phone or "")[0])
    return digits[-9:] if len(digits) >= 9 else digits


def dedup_key(lead):
    # Однакова назва + однаковий телефон = дубль (напр. СТО внесено і точкою, і будівлею).
    # Без телефону — порівнюємо назву й координати (~100 м), щоб не злити різні філії мережі.
    name = re.sub(r"\s+", " ", lead["name"]).strip().casefold()
    phone = phone_key(lead["phone"])
    if phone:
        return (name, "tel", phone)
    if lead["latitude"] is not None:
        return (name, "geo", round(lead["latitude"], 3), round(lead["longitude"], 3))
    return (name, "addr", lead["address"].casefold())


def join_unique(*parts):
    # Об'єднує рядки "a; b" і списки в один рядок без дублікатів, зберігаючи порядок.
    items = []
    for part in parts:
        for item in (part.split("; ") if isinstance(part, str) else part):
            if item and item not in items:
                items.append(item)
    return "; ".join(items)


def merge_site_contacts(lead, site):
    # Email із сайту — лише якщо в OSM його немає; соцмережі й месенджери з сайту — доповнюємо.
    if not lead["email"] and site.get("emails"):
        lead["email"] = "; ".join(site["emails"])
    lead["social"] = join_unique(lead["social"], site.get("socials", []))
    lead["messengers"] = join_unique(lead["messengers"], site.get("messengers", []))


def fetch_html(session, url, limit=200_000):
    """Завантажує сторінку (максимум limit байтів). Повертає (статус, soup або None, кінцевий URL)."""
    response = session.get(url, timeout=10, allow_redirects=True, headers={"Accept": "text/html"}, stream=True)
    with response:
        status = str(response.status_code)
        if response.status_code != 200 or "text/html" not in response.headers.get("Content-Type", "").lower():
            return status, None, getattr(response, "url", url) or url
        chunks = []
        total = 0
        for chunk in response.iter_content(8192):
            if not chunk:
                continue
            size = min(len(chunk), limit - total)
            chunks.append(chunk[:size])
            total += size
            if total >= limit:
                break
        raw = b"".join(chunks)
        # Якщо сервер не вказав charset, requests підставляє ISO-8859-1 і кирилиця псується.
        # Тоді віддаємо байти BeautifulSoup — він сам визначить кодування з <meta charset>.
        if "charset=" in response.headers.get("Content-Type", "").lower():
            soup = BeautifulSoup(raw.decode(response.encoding, errors="replace"), "html.parser")
        else:
            soup = BeautifulSoup(raw, "html.parser")
        final_url = getattr(response, "url", url)
        return status, soup, final_url if isinstance(final_url, str) else url


def analyze_website(session, url):
    result = {"website_status": "not_checked", "website_title": "", "website_has_form": False, "website_has_prices": False, "site_contacts": {}}
    if not url:
        result["website_status"] = "absent"
        return result
    if is_social(url):
        result["website_status"] = "social_only"
        return result
    try:
        # Не завантажуємо весь сайт — максимум 200 КБ головної сторінки.
        result["website_status"], soup, final_url = fetch_html(session, url)
    except requests.RequestException:
        result["website_status"] = "unreachable"
        return result
    if soup is None:
        return result
    result["website_title"] = (soup.title.get_text(" ", strip=True) if soup.title else "")[:100]
    text = soup.get_text(" ", strip=True).lower()
    result["website_has_form"] = bool(soup.find("form"))
    # ₴ не є "словесним" символом, тому \b навколо нього не спрацьовував — перевіряємо окремо.
    result["website_has_prices"] = "₴" in text or bool(re.search(r"\b(?:грн|uah|прайс|ціни|ціна|цены|цена|від\s+\d+)\b", text))
    contacts = extract_contacts(soup)
    # Немає email на головній — один додатковий запит на сторінку "Контакти" того ж сайту.
    contact_page = "" if contacts["emails"] else find_contact_page(soup, final_url)
    if contact_page:
        try:
            _, page, _ = fetch_html(session, contact_page)
        except requests.RequestException:
            page = None
        if page is not None:
            extra = extract_contacts(page)
            contacts = {k: list(dict.fromkeys(contacts[k] + extra[k])) for k in contacts}
    result["site_contacts"] = contacts
    return result


SOCIAL_TAGS = {"instagram": ("contact:instagram", "instagram"), "facebook": ("contact:facebook", "facebook"), "tiktok": ("contact:tiktok", "tiktok")}


def osm_socials(tags):
    # У тегах OSM буває і повне посилання, і просто ім'я користувача ("sto_lviv" або "@sto_lviv").
    found = []
    for platform, keys in SOCIAL_TAGS.items():
        value = first(tags, *keys)
        if not value:
            continue
        if "/" not in value:  # без "/" — це ім'я користувача, а не посилання
            user = value.lstrip("@")
            value = {"instagram": f"https://www.instagram.com/{user}/", "facebook": f"https://www.facebook.com/{user}", "tiktok": f"https://www.tiktok.com/@{user}"}[platform]
        url = normalize_url(value)
        found.append(normalize_social(url) or url)
    return join_unique(found)


def make_lead(item, city):
    tags = item.get("tags", {})
    name = first(tags, "name:uk", "name")
    if not name:
        return None
    if first(tags, "disused:shop", "abandoned:shop", "demolished:shop"):
        return None
    if tags.get("shop") in ("vacant", "no"):
        return None
    if tags.get("access") == "private" and not first(tags, "phone", "contact:phone"):
        return None

    raw_website = first(tags, "website", "contact:website", "url")
    website = normalize_url(raw_website)
    socials = osm_socials(tags)
    if website and is_social(website):
        socials = join_unique(socials, [normalize_social(website) or website])
        website = ""
    social = socials
    address = ", ".join(part for part in [first(tags, "addr:street"), first(tags, "addr:housenumber")] if part)
    email = "; ".join(clean_emails(re.split(r"[;,\s]+", first(tags, "contact:email", "email"))))
    messengers = "; ".join(f"{kind}: {first(tags, *keys)}" for kind, keys in MESSENGER_TAGS.items() if first(tags, *keys))
    stamp = item.get("timestamp", "")
    lat, lon = element_coords(item)
    return {
        "name": name, "city": city, "address": address, "latitude": lat, "longitude": lon,
        "opening_hours": first(tags, "opening_hours"),
        "phone": first(tags, "contact:phone", "phone"), "email": email, "messengers": messengers, "website": website, "social": social, "found_socials": "",
        "has_website": bool(website), "website_status": "", "website_title": "", "website_has_form": False,
        "website_has_prices": False, "last_osm_edit": stamp, "osm_age_days": osm_age(stamp),
        "activity_score": 0, "activity_status": "", "sales_score": 0, "sales_priority": "", "reason": "",
        "osm_url": f"https://www.openstreetmap.org/{item['type']}/{item['id']}",
        "lead_id": f"https://www.openstreetmap.org/{item['type']}/{item['id']}",
        "source_url": f"https://www.openstreetmap.org/{item['type']}/{item['id']}",
        "business_status": "", "google_rating": "", "google_reviews": "", "last_review_days": None,
        "source": "OpenStreetMap (ODbL)", "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reviewed": "no", "contact_status": "not_contacted",
        "_tags": tags,
    }


def days_since(iso):
    try:
        return max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).days)
    except (ValueError, AttributeError):
        return None


def make_lead_from_google(place, city):
    """Лід з місця Google Places. Нічого не вигадуємо: відсутні поля лишаються порожніми."""
    name = ((place.get("displayName") or {}).get("text") or "").strip()
    if not name or not place.get("id"):
        return None
    website = normalize_url(place.get("websiteUri", ""))
    social = ""
    if website and is_social(website):
        social, website = normalize_social(website) or website, ""
    location = place.get("location") or {}
    # Google віддає до 5 "найрелевантніших" відгуків, не обов'язково найновіших — беремо найсвіжіший з них.
    review_days = [d for d in (days_since(r.get("publishTime", "")) for r in place.get("reviews") or []) if d is not None]
    hours = "; ".join((place.get("regularOpeningHours") or {}).get("weekdayDescriptions") or [])
    lead_id = f"google:{place['id']}"
    return {
        "name": name, "city": city, "address": place.get("shortFormattedAddress") or place.get("formattedAddress", ""),
        "latitude": location.get("latitude"), "longitude": location.get("longitude"), "opening_hours": hours,
        "phone": place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber", ""), "email": "", "messengers": "",
        "website": website, "social": social, "found_socials": "",
        "has_website": bool(website), "website_status": "", "website_title": "", "website_has_form": False,
        "website_has_prices": False, "last_osm_edit": "", "osm_age_days": None,
        "activity_score": 0, "activity_status": "", "sales_score": 0, "sales_priority": "", "reason": "",
        "osm_url": "", "lead_id": lead_id, "source_url": place.get("googleMapsUri", ""),
        "business_status": place.get("businessStatus", ""), "google_rating": place.get("rating", ""), "google_reviews": place.get("userRatingCount", ""),
        "last_review_days": min(review_days) if review_days else None,
        "source": "Google Maps (Places API)", "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reviewed": "no", "contact_status": "not_contacted",
        "_tags": {},
    }


def website_is_broken(status):
    # Недоступний або HTTP 404/410/5xx. 401/403/429 — не поломка, а захист від ботів.
    if status == "unreachable":
        return True
    return status.isdigit() and (status in ("404", "410") or int(status) >= 500)


def score(lead):
    """Продажний скоринг і сигнали активності: це не верифікація відкритого бізнесу."""
    tags = lead.pop("_tags")
    age = lead["osm_age_days"]
    review_days = lead.get("last_review_days")
    active = 0
    signals = []
    if lead.get("business_status") == "CLOSED_PERMANENTLY":
        lead["activity_status"] = "closed"
        signals.append("Google: закрито назавжди")
    elif lead.get("business_status") == "CLOSED_TEMPORARILY" or tags.get("disused") == "yes" or tags.get("abandoned") == "yes" or tags.get("operational_status") in ("closed", "inactive"):
        lead["activity_status"] = "possibly_closed"
        signals.append("Google: тимчасово закрито" if lead.get("business_status") == "CLOSED_TEMPORARILY" else "є позначка про припинення роботи")
    else:
        if lead["phone"]:
            active += 2
            signals.append("вказано телефон (не доводить активність)")
        if lead["social"]:
            active += 1
            signals.append("є соцмережа (не доводить активність)")
        if lead["opening_hours"]:
            active += 1
            signals.append("вказано графік (може бути застарілий)")
        # Свіжі відгуки в Google — найсильніший автоматичний сигнал, що СТО реально працює.
        if review_days is not None and review_days <= 180:
            active += 3
            signals.append(f"свіжий відгук у Google ({review_days} дн. тому)")
        elif review_days is not None and review_days <= 365:
            active += 1
            signals.append(f"відгук у Google за останній рік ({review_days} дн. тому)")
        if str(lead.get("google_reviews") or "0").isdigit() and int(lead.get("google_reviews") or 0) >= 10:
            active += 1
            signals.append(f"{lead['google_reviews']} відгуків у Google")
        if lead["website_status"] == "200":
            active += 2
            signals.append("сайт відповідає HTTP 200 (не доводить роботу СТО)")
        if age is not None and age <= 365:
            active += 1
            signals.append("OSM редагували за останній рік (не доводить активність)")
        if review_days is not None and review_days <= 180:
            lead["activity_status"] = "likely_active"  # є незалежний свіжий сигнал від клієнтів
        else:
            lead["activity_status"] = "needs_manual_verification" if active >= 3 else "weak_signals_manual_check"

    sales = 0
    if not lead["website"]:
        sales += 4
        signals.append("немає окремого сайту")
    elif website_is_broken(lead["website_status"]):
        sales += 3
        signals.append("сайт недоступний або повернув помилку")
    elif lead["website_status"] in ("401", "403", "429"):
        # Сайт працює, але блокує автоматичну перевірку — оцінити неможливо, бали не додаємо.
        signals.append("сайт блокує автоматичну перевірку (перевірити вручну)")
    elif lead["website_status"] == "200":
        if not lead["website_has_form"]:
            sales += 1
        if not lead["website_has_prices"]:
            sales += 1
    if lead["social"]:
        sales += 2
    if lead["phone"]:
        sales += 1
    if lead["address"]:
        sales += 1
    if lead["activity_status"] in ("possibly_closed", "closed"):
        sales = 0
    lead["activity_score"] = active
    lead["sales_score"] = sales
    # HIGH — лише коли активність підтверджена свіжими відгуками; телефон і графік у картці цього не доводять.
    if lead["activity_status"] == "closed":
        lead["sales_priority"] = "excluded"
    elif sales >= 7 and lead["activity_status"] == "likely_active":
        lead["sales_priority"] = "high"
    elif sales >= 4 and active >= 2:
        lead["sales_priority"] = "medium"
    else:
        lead["sales_priority"] = "low"
    lead["reason"] = "; ".join(signals)
    return lead


def run(args):
    if args.city not in CITIES and (args.lat is None or args.lon is None):
        raise SystemExit("Вкажіть місто зі списку або --lat і --lon")
    lat, lon = (args.lat, args.lon) if args.lat is not None and args.lon is not None else CITIES[args.city]
    session = requests.Session()
    session.headers.update({"User-Agent": args.user_agent})
    google_key = args.google_key or os.environ.get("GOOGLE_MAPS_API_KEY", "")
    source = args.source if args.source != "auto" else ("google" if google_key else "osm")
    print(f"Шукаємо СТО: {args.city}, радіус {args.radius} м, джерело: {'Google Places API' if source == 'google' else 'OpenStreetMap'}")
    incomplete = ""
    if source == "google":
        if not google_key:
            raise GooglePlacesError("не задано ключ: $env:GOOGLE_MAPS_API_KEY або --google-key (див. README)")
        client = PlacesClient(session, google_key, with_reviews=not args.no_reviews, max_requests=args.google_max_requests, monthly_limit=args.google_monthly_limit, cache_hours=args.cache_hours)
        places = client.search_area(lat, lon, args.radius)
        incomplete = client.incomplete
        print(f"Google Places: запитів цього запуску {client.requests_made}, за місяць {used_this_month()}/{args.google_monthly_limit}")
        # Квадрати ширші за коло — відкидаємо те, що далі за радіус.
        items = [p for p in places if (p.get("location") or {}).get("latitude") is not None and distance_m(lat, lon, p["location"]["latitude"], p["location"]["longitude"]) <= args.radius]
        build = make_lead_from_google
    else:
        if not google_key and args.source == "auto":
            print("  (Ключа Google немає — використовую OpenStreetMap. Google дає більше СТО, телефонів і відгуків: див. README)")
        endpoints = args.overpass_url or DEFAULT_ENDPOINTS
        items = fetch_osm(session, lat, lon, args.radius, endpoints=endpoints, read_timeout=args.overpass_timeout, cache_hours=args.cache_hours)
        build = make_lead
    print(f"Отримано {len(items)} об'єктів у радіусі")
    leads = []
    seen = set()
    skipped = 0
    for item in items:
        lead = build(item, args.city)
        if not lead:
            skipped += 1
            continue
        fingerprint = dedup_key(lead)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        leads.append(lead)
    print(f"Знайдено {len(leads)} СТО з назвою (без назви/закритих відкинуто: {skipped}, дублікатів: {len(items) - skipped - len(leads)})")
    to_check = sum(1 for l in leads if l["website"]) if args.check_websites else 0
    if args.check_websites:
        print(f"Перевірка сайтів: {min(to_check, args.max_checks)} з {to_check} (ліміт --max-checks {args.max_checks})")
    checked = 0
    for i, lead in enumerate(leads, 1):
        if lead["website"] and args.check_websites and checked < args.max_checks:
            print(f"  [{checked + 1}/{min(to_check, args.max_checks)}] {lead['website']}")
            site = analyze_website(session, lead["website"])
            merge_site_contacts(lead, site.pop("site_contacts"))
            lead.update(site)
            checked += 1
            time.sleep(args.delay)
        elif not lead["website"]:
            lead["website_status"] = "absent"
        else:
            lead["website_status"] = "not_checked"
        score(lead)
        if i % 20 == 0:
            print(f"Оброблено {i}/{len(leads)}")
    # Підтягуємо статуси контактів, які ви ставите в переглядачі (data/contacts.db), щоб вони були і в CSV.
    statuses = contacts_store.load_statuses(args.contacts_db)
    for lead in leads:
        lead["contact_status"] = statuses.get(lead["lead_id"], lead["contact_status"])
    leads.sort(key=lambda x: (PRIORITY_RANK.get(x["sales_priority"], 0), x["sales_score"], x["activity_score"]), reverse=True)
    if args.find_socials:
        find_socials_for(session, leads, args)
    output = Path(args.output) if args.output else default_output(args)
    write_csv(leads, output, args.delimiter)
    print_summary(leads, output)
    if incomplete:
        print(f"УВАГА: результат неповний — {incomplete}")


def has_written_channel(lead):
    # Чи можна написати без дзвінка: email, соцмережа або месенджер (мобільний номер перевіряє переглядач).
    return bool(lead["email"] or lead["social"] or lead["messengers"])


def find_socials_for(session, leads, args):
    """Шукає соцмережі-кандидати через Brave Search API для лідів, яким немає куди написати."""
    api_key = args.brave_key or os.environ.get("BRAVE_API_KEY", "")
    if not api_key:
        print("Пошук соцмереж пропущено: немає ключа. Задайте $env:BRAVE_API_KEY або --brave-key (див. README).")
        return
    # Спочатку найперспективніші (leads уже відсортовані), закриті — пропускаємо.
    targets = [l for l in leads if not has_written_channel(l) and l["activity_status"] != "possibly_closed"][:args.search_limit]
    city_name = CITY_NAMES_UK.get(args.city, args.city)
    print(f"Пошук соцмереж (Brave Search API): {len(targets)} СТО без email/соцмереж (ліміт --search-limit {args.search_limit})")
    found = 0
    for i, lead in enumerate(targets, 1):
        try:
            lead["found_socials"] = "; ".join(search_socials(session, api_key, lead["name"], city_name))
        except PermissionError as exc:
            print(f"  {exc} — пошук зупинено.")
            return
        except (RuntimeError, requests.RequestException, ValueError) as exc:
            print(f"  {lead['name']}: помилка пошуку ({exc}) — зупиняємо, щоб не витрачати кредити.")
            return
        if lead["found_socials"]:
            found += 1
            print(f"  [{i}/{len(targets)}] {lead['name']}: {lead['found_socials']}")
        time.sleep(1.1)  # базовий тариф Brave — 1 запит/с
    print(f"Знайдено кандидатів для {found} з {len(targets)} СТО. Це припущення — перевірте сторінку перед тим, як писати.")


def default_output(args):
    # Окремий файл на кожне місто: results/lviv.csv, results/kyiv.csv... Переглядач показує їх списком.
    # Для власних координат додаємо їх у назву, щоб не перезаписати файл міста.
    slug = re.sub(r"[^a-z0-9_-]+", "-", args.city.casefold()).strip("-") or "city"
    if args.lat is not None:
        slug += f"_{args.lat:.3f}_{args.lon:.3f}"
    return Path("results") / f"{slug}.csv"


def write_csv(leads, output, delimiter=";"):
    # UTF-8 з BOM + ";" — так Excel з українською/російською локаллю одразу розбиває колонки.
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8-sig") as fp:
        writer = csv.DictWriter(fp, fieldnames=FIELDNAMES, extrasaction="ignore", delimiter=delimiter)
        writer.writeheader()
        writer.writerows(leads)


def summarize(leads):
    return {
        "Знайдено СТО": len(leads),
        "Мають власний сайт": sum(1 for l in leads if l["website"]),
        "Без власного сайту": sum(1 for l in leads if not l["website"]),
        "Мають телефон": sum(1 for l in leads if l["phone"]),
        "Мають соцмережі": sum(1 for l in leads if l["social"]),
        "Мають email": sum(1 for l in leads if l["email"]),
        "Є куди написати": sum(1 for l in leads if has_written_channel(l)),
        "Знайдено пошуком (канд.)": sum(1 for l in leads if l.get("found_socials")),
        "Сайт недоступний/помилка": sum(1 for l in leads if website_is_broken(l["website_status"])),
        "Ймовірно працюють": sum(1 for l in leads if l["activity_status"] == "likely_active"),
        "Можливо закриті": sum(1 for l in leads if l["activity_status"] == "possibly_closed"),
        "Закриті (виключено)": sum(1 for l in leads if l["sales_priority"] == "excluded"),
        "Пріоритет high": sum(1 for l in leads if l["sales_priority"] == "high"),
        "Пріоритет medium": sum(1 for l in leads if l["sales_priority"] == "medium"),
        "Пріоритет low": sum(1 for l in leads if l["sales_priority"] == "low"),
    }


def print_summary(leads, output):
    print(f"\nГотово: {output}")
    for label, value in summarize(leads).items():
        print(f"  {label:<26} {value}")
    print("УВАГА: жоден запис не є підтверджено відкритим. Перевірте вручну перед зверненням.")


def main():
    # .env поруч зі скриптом: GOOGLE_MAPS_API_KEY, BRAVE_API_KEY. Читаємо до parse_args.
    load_dotenv(Path(__file__).with_name(".env"))
    args = parse_args()
    try:
        run(args)
    except GooglePlacesError as exc:
        print(f"\nПОМИЛКА Google Places: {exc}", file=sys.stderr)
        sys.exit(2)
    except OverpassError as exc:
        # Зрозуміле повідомлення замість traceback; ненульовий код виходу, щоб не сплутати з "0 знайдено".
        print(f"\nПОМИЛКА: не вдалося отримати дані OpenStreetMap — {exc}", file=sys.stderr)
        print("Що можна зробити: повторити пізніше, зменшити --radius, збільшити --overpass-timeout або вказати інший сервер через --overpass-url.", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nПерервано користувачем.", file=sys.stderr)
        sys.exit(130)


def parse_args():
    parser = argparse.ArgumentParser(description="Пошук СТО-клієнтів через OpenStreetMap")
    parser.add_argument("--city", default="lviv", help="Місто: " + ", ".join(CITIES))
    parser.add_argument("--lat", type=float, help="Широта центру")
    parser.add_argument("--lon", type=float, help="Довгота центру")
    parser.add_argument("--radius", type=int, default=8000, help="Радіус пошуку, метри (за замовчуванням 8000)")
    parser.add_argument("--check-websites", action="store_true", help="Перевіряти головні сторінки знайдених сайтів")
    parser.add_argument("--max-checks", type=int, default=25, help="Максимум сайтів для перевірки")
    parser.add_argument("--delay", type=float, default=2.0, help="Пауза між перевірками сайтів, сек")
    parser.add_argument("--output", help="Шлях до CSV (за замовчуванням results/<місто>.csv)")
    parser.add_argument("--user-agent", default=USER_AGENT, help="Вкажіть дійсний контакт вашого застосунку")
    parser.add_argument("--source", choices=["auto", "google", "osm"], default="auto", help="Джерело: google (Places API), osm (OpenStreetMap), auto — google, якщо є ключ")
    parser.add_argument("--google-key", help="Ключ Google Maps Platform (або змінна середовища GOOGLE_MAPS_API_KEY)")
    parser.add_argument("--google-max-requests", type=int, default=150, help="Максимум платних запитів до Google за один запуск (за замовчуванням 150)")
    parser.add_argument("--google-monthly-limit", type=int, default=DEFAULT_MONTHLY_LIMIT, help=f"Максимум запитів до Google за місяць, усі запуски разом (за замовчуванням {DEFAULT_MONTHLY_LIMIT}; безкоштовно 1000)")
    parser.add_argument("--no-reviews", action="store_true", help="Не запитувати відгуки Google (без сигналу свіжих відгуків)")
    parser.add_argument("--find-socials", action="store_true", help="Шукати Instagram/Facebook/Telegram для СТО без контактів через Brave Search API (потрібен ключ)")
    parser.add_argument("--brave-key", help="Ключ Brave Search API (або змінна середовища BRAVE_API_KEY)")
    parser.add_argument("--search-limit", type=int, default=50, help="Максимум пошукових запитів за запуск (за замовчуванням 50)")
    parser.add_argument("--contacts-db", default=contacts_store.DEFAULT_DB, help="База статусів контактів (за замовчуванням data/contacts.db)")
    parser.add_argument("--delimiter", default=";", help="Роздільник CSV (за замовчуванням ';' для Excel; ',' для інших програм)")
    parser.add_argument("--overpass-url", action="append", help="Сервер Overpass (можна вказати кілька разів; замінює список за замовчуванням)")
    parser.add_argument("--overpass-timeout", type=int, default=90, help="Таймаут читання відповіді Overpass, сек (за замовчуванням 90)")
    parser.add_argument("--cache-hours", type=float, default=12, help="Скільки годин використовувати збережену відповідь Overpass; 0 — вимкнути кеш")
    args = parser.parse_args()
    if len(args.delimiter) != 1:
        parser.error("--delimiter має бути одним символом")
    if not 0 <= args.google_monthly_limit <= 1000:
        parser.error("--google-monthly-limit має бути 0–1000: понад 1000 запитів на місяць Google бере гроші")
    if args.google_max_requests < 0:
        parser.error("--google-max-requests має бути >= 0")
    if not 30 <= args.overpass_timeout <= 300:
        parser.error("--overpass-timeout має бути 30–300 с")
    if not (-90 <= (args.lat if args.lat is not None else 0) <= 90 and -180 <= (args.lon if args.lon is not None else 0) <= 180):
        parser.error("Некоректні координати")
    if args.radius < 100 or args.radius > 30000 or args.max_checks < 0 or args.delay < 1:
        parser.error("Радіус має бути 100–30000 м, max-checks >= 0, delay >= 1")
    if (args.lat is None) != (args.lon is None):
        parser.error("--lat і --lon мають бути задані разом")
    return args


if __name__ == "__main__":
    main()
