"""Пошук СТО через офіційний Google Places API (New) — Text Search.

Чому так, а не парсинг Google Maps: парсинг заборонений умовами Google, а API — легальний.
Ціни (березень 2025+): Text Search Enterprise(+Atmosphere) — 1000 безкоштовних запитів/місяць,
далі ~$35–40 за 1000. Один запит повертає до 20 місць.

Обмеження Google: один пошук віддає максимум 60 місць (3 сторінки по 20). Тому територію
ділимо на квадрати, а "переповнені" квадрати (60 результатів) — ще на 4 менші.

Умови Google: дані Places (крім place_id) можна зберігати не довше 30 днів — тому кеш ≤ 30 днів,
а CSV треба оновлювати новим запуском.
"""

import hashlib
import json
import math
import time
from pathlib import Path

import requests

SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
CACHE_DIR = Path(".cache/google")
MAX_CACHE_HOURS = 30 * 24  # умови Google: не довше 30 днів
MIN_TILE_M = 400  # менші квадрати не ділимо — далі лише дублікати

# Лише потрібні поля: від них залежить ціна запиту (Enterprise + Atmosphere через reviews).
FIELD_MASK = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.shortFormattedAddress", "places.location",
    "places.businessStatus", "places.nationalPhoneNumber", "places.internationalPhoneNumber", "places.websiteUri",
    "places.regularOpeningHours", "places.rating", "places.userRatingCount", "places.googleMapsUri",
    "places.reviews", "nextPageToken",
])
FIELD_MASK_NO_REVIEWS = FIELD_MASK.replace(",places.reviews", "")


class GooglePlacesError(Exception):
    """Google Places API повернув помилку (ключ, білінг, квота…)."""


class BudgetExceeded(GooglePlacesError):
    """Досягнуто ліміт запитів — далі не надсилаємо, щоб не було списань."""


# ---------- Захист від платежів ----------
# Безкоштовно — 1000 запитів/місяць на SKU Text Search Enterprise. Рахуємо КОЖЕН запит, відправлений
# у Google (навіть невдалий — з запасом), у файлі, який не скидається між запусками.
USAGE_FILE = Path("data/google_usage.json")
DEFAULT_MONTHLY_LIMIT = 900  # 100 запитів запасу до платного порогу


def current_month():
    # Google рахує місяць за тихоокеанським часом; UTC відрізняється максимум на добу — запас 100 це покриває.
    return time.strftime("%Y-%m", time.gmtime())


def load_usage(path=USAGE_FILE):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def used_this_month(path=USAGE_FILE):
    return int(load_usage(path).get(current_month(), 0))


def record_request(path=USAGE_FILE):
    usage = load_usage(path)
    month = current_month()
    usage[month] = int(usage.get(month, 0)) + 1
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(usage, ensure_ascii=False, indent=1), encoding="utf-8")
    return usage[month]


def tile_grid(lat, lon, radius_m, tile_m):
    """Квадрати (south, west, north, east), що покривають коло."""
    m_lat = 111_320
    m_lon = 111_320 * max(math.cos(math.radians(lat)), 0.01)
    n = max(1, math.ceil(2 * radius_m / tile_m))
    step = 2 * radius_m / n
    south0, west0 = lat - radius_m / m_lat, lon - radius_m / m_lon
    tiles = []
    for i in range(n):
        for j in range(n):
            s, w = south0 + i * step / m_lat, west0 + j * step / m_lon
            tiles.append((s, w, s + step / m_lat, w + step / m_lon))
    return tiles


def split_tile(tile):
    s, w, n, e = tile
    mlat, mlon = (s + n) / 2, (w + e) / 2
    return [(s, w, mlat, mlon), (s, mlon, mlat, e), (mlat, w, n, mlon), (mlat, mlon, n, e)]


def tile_size_m(tile):
    s, w, n, e = tile
    return (n - s) * 111_320


class PlacesClient:
    def __init__(self, session, api_key, query="автосервіс СТО", with_reviews=True, max_requests=300, monthly_limit=DEFAULT_MONTHLY_LIMIT, usage_file=USAGE_FILE, cache_hours=12, log=print, sleep=time.sleep):
        self.session, self.api_key, self.query = session, api_key, query
        self.field_mask = FIELD_MASK if with_reviews else FIELD_MASK_NO_REVIEWS
        self.max_requests, self.cache_hours = max_requests, min(cache_hours, MAX_CACHE_HOURS)
        self.monthly_limit, self.usage_file = monthly_limit, usage_file
        self.log, self.sleep = log, sleep
        self.requests_made = 0  # платні запити цього запуску (з кешу не рахуються)
        self.incomplete = ""  # причина, якщо пошук зупинено лімітом (результат неповний)

    def _check_budget(self):
        # Перевіряємо ПЕРЕД кожним запитом: ліміт запуску і місячний ліміт (спільний для всіх запусків).
        if self.requests_made >= self.max_requests:
            raise BudgetExceeded(f"досягнуто ліміт запуску --google-max-requests {self.max_requests}")
        used = used_this_month(self.usage_file)
        if used >= self.monthly_limit:
            raise BudgetExceeded(f"цього місяця вже {used} запитів до Google — ліміт {self.monthly_limit} (безкоштовно 1000). Далі запити не надсилаються, щоб не було списань")

    def _post(self, body):
        key = hashlib.sha256((self.field_mask + json.dumps(body, sort_keys=True)).encode("utf-8")).hexdigest()[:20]
        path = CACHE_DIR / f"{key}.json"
        if self.cache_hours > 0 and path.exists() and time.time() - path.stat().st_mtime < self.cache_hours * 3600:
            return json.loads(path.read_text(encoding="utf-8"))
        headers = {"X-Goog-Api-Key": self.api_key, "X-Goog-FieldMask": self.field_mask, "Content-Type": "application/json"}
        for attempt in range(3):
            self._check_budget()
            # Записуємо запит у лічильник ДО відправки: навіть якщо програма впаде посеред запиту, він врахований.
            record_request(self.usage_file)
            self.requests_made += 1
            try:
                response = self.session.post(SEARCH_URL, json=body, headers=headers, timeout=(10, 30))
            except requests.RequestException as exc:
                if attempt == 2:
                    raise GooglePlacesError(f"мережева помилка: {type(exc).__name__}") from exc
                self.sleep(2 * (attempt + 1))
                continue
            if response.status_code == 200:
                data = response.json()
                if self.cache_hours > 0:
                    CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                return data
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                self.sleep(2 * (attempt + 1))
                continue
            try:
                message = response.json().get("error", {}).get("message", "")
            except ValueError:
                message = response.text[:200]
            hints = {400: "некоректний запит", 403: "ключ не має доступу: увімкніть Places API (New) і білінг у Google Cloud", 429: "перевищено квоту"}
            raise GooglePlacesError(f"HTTP {response.status_code} ({hints.get(response.status_code, 'помилка')}): {message[:300]}")
        raise GooglePlacesError("не вдалося отримати відповідь")

    def search_tile(self, tile):
        """До 60 місць у квадраті. Повертає (місця, чи_переповнений)."""
        s, w, n, e = tile
        body = {"textQuery": self.query, "includedType": "car_repair", "strictTypeFiltering": True, "languageCode": "uk", "regionCode": "UA", "pageSize": 20,
                "locationRestriction": {"rectangle": {"low": {"latitude": s, "longitude": w}, "high": {"latitude": n, "longitude": e}}}}
        places = []
        for _ in range(3):
            data = self._post(body)
            places += data.get("places", [])
            token = data.get("nextPageToken")
            if not token:
                return places, False
            body = {**body, "pageToken": token}
            self.sleep(0.5)
        return places, True  # після 3 сторінок ще є продовження — квадрат треба ділити

    def search_area(self, lat, lon, radius_m, tile_m=4000):
        found = {}
        queue = tile_grid(lat, lon, radius_m, tile_m)
        self.log(f"  Google Places: {len(queue)} квадратів (~{tile_m // 1000} км). Цього місяця вже використано {used_this_month(self.usage_file)}/{self.monthly_limit} запитів, ліміт запуску {self.max_requests}")
        done = 0
        while queue:
            tile = queue.pop(0)
            try:
                places, full = self.search_tile(tile)
            except BudgetExceeded as exc:
                # Знайдене не губимо, але чесно позначаємо, що район оброблено не повністю.
                self.incomplete = f"{exc}; не оброблено квадратів: {len(queue) + 1}"
                self.log(f"  УВАГА: {self.incomplete}")
                break
            for place in places:
                found.setdefault(place.get("id"), place)
            done += 1
            if full and tile_size_m(tile) > MIN_TILE_M:
                queue.extend(split_tile(tile))  # переповнений — дробимо, щоб нічого не загубити
            if done % 10 == 0 or not queue:
                self.log(f"  Google Places: оброблено квадратів {done}, знайдено місць {len(found)}, запитів цього запуску {self.requests_made} (за місяць {used_this_month(self.usage_file)}/{self.monthly_limit})")
        return list(found.values())
