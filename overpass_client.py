"""Надійний клієнт Overpass API: кілька серверів, обмежені повтори, перевірка відповіді.

Публічні сервери Overpass мають обмежені ресурси, тому клієнт робить запити
послідовно (без паралельності), з паузами між раундами, і не повторює запит,
якщо помилка в самому запиті (HTTP 400).
"""

import math
import time

import requests

# Порядок важливий: спочатку основний сервер, далі резервні.
DEFAULT_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

# Стани, за яких має сенс спробувати інший сервер або повторити пізніше.
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


class OverpassError(Exception):
    """Жоден сервер Overpass не повернув коректну відповідь."""


class OverpassQueryError(OverpassError):
    """Сервер відхилив сам запит (HTTP 400) — повтор не допоможе."""


def bbox_around(lat, lon, radius_m):
    """Прямокутник, що вміщує коло радіуса radius_m (south, west, north, east)."""
    dlat = radius_m / 111_320
    dlon = radius_m / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    return (lat - dlat, lon - dlon, lat + dlat, lon + dlon)


def build_car_repair_query(lat, lon, radius_m, server_timeout=60):
    # bbox працює швидше за around для великих радіусів; зайве відсікаємо локально за відстанню.
    south, west, north, east = bbox_around(lat, lon, radius_m)
    bbox = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"
    # meta потрібна заради timestamp останньої правки; qt — найдешевше сортування на сервері.
    return f'[out:json][timeout:{server_timeout}][bbox:{bbox}];(nwr["shop"="car_repair"];nwr["craft"="car_repair"];);out center meta qt;'


def _parse_payload(response):
    """Перевіряє, що відповідь — коректний і повний JSON Overpass. Повертає список елементів."""
    try:
        payload = response.json()
    except ValueError as exc:
        # Перевантажений сервер іноді віддає HTML-сторінку помилки зі статусом 200.
        raise ValueError(f"відповідь не є JSON ({response.headers.get('Content-Type', '?')})") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        raise ValueError("у JSON немає списку elements")
    remark = str(payload.get("remark") or "")
    # При перевищенні часу/пам'яті Overpass повертає 200 з неповними даними і remark — це не успіх.
    if "error" in remark.lower():
        raise ValueError(f"сервер обірвав запит: {remark[:200]}")
    return payload["elements"]


def _retry_after(response, cap):
    try:
        return min(float(response.headers.get("Retry-After", "")), cap)
    except ValueError:
        return None


def fetch_elements(session, query, endpoints=DEFAULT_ENDPOINTS, connect_timeout=10, read_timeout=90, rounds=2, backoff=15, max_wait=60, log=print, sleep=time.sleep):
    """Виконує запит, перебираючи сервери. Кидає OverpassError, якщо всі спроби невдалі.

    Один раунд = по одній спробі на кожен сервер. Між раундами — пауза backoff * номер раунду
    (або Retry-After від сервера, але не більше max_wait).
    """
    if not endpoints:
        raise OverpassError("не задано жодного сервера Overpass")
    failures = []
    for round_no in range(1, rounds + 1):
        wait_hint = None
        for url in endpoints:
            host = requests.utils.urlparse(url).hostname or url
            log(f"  Overpass: {host} (спроба {round_no}/{rounds})...")
            started = time.monotonic()
            try:
                response = session.post(url, data={"data": query}, timeout=(connect_timeout, read_timeout))
            except requests.exceptions.ConnectTimeout:
                reason = f"не вдалося підключитися за {connect_timeout} с"
            except requests.exceptions.ReadTimeout:
                reason = f"немає відповіді за {read_timeout} с"
            except requests.exceptions.ConnectionError as exc:
                reason = f"помилка з'єднання ({type(exc).__name__})"
            except requests.exceptions.RequestException as exc:
                reason = f"мережева помилка ({type(exc).__name__}: {exc})"
            else:
                if response.status_code == 200:
                    try:
                        elements = _parse_payload(response)
                    except ValueError as exc:
                        reason = f"некоректна відповідь: {exc}"
                    else:
                        log(f"  Overpass: {host} відповів за {time.monotonic() - started:.0f} с, елементів: {len(elements)}")
                        return elements
                elif response.status_code == 400:
                    # Помилка в синтаксисі запиту — інші сервери відповідатимуть так само.
                    raise OverpassQueryError(f"{host} відхилив запит (HTTP 400): {response.text[:300]}")
                elif response.status_code in RETRYABLE_STATUSES:
                    reason = f"HTTP {response.status_code}" + (" (забагато запитів)" if response.status_code == 429 else " (сервер перевантажений)")
                    hint = _retry_after(response, max_wait)
                    if hint is not None:
                        wait_hint = max(wait_hint or 0, hint)
                elif response.status_code in (403, 406):
                    # Сервер відхиляє клієнта (найчастіше — User-Agent без справжнього контакту). Інші сервери можуть прийняти.
                    reason = f"HTTP {response.status_code} — сервер відхилив клієнта; вкажіть справжній контакт через --user-agent"
                else:
                    reason = f"неочікуваний HTTP {response.status_code}"
            log(f"  Overpass: {host} — {reason}")
            failures.append(f"{host}: {reason}")
        if round_no < rounds:
            pause = min(wait_hint if wait_hint is not None else backoff * round_no, max_wait)
            log(f"  Усі сервери недоступні, пауза {pause:.0f} с перед наступним раундом...")
            sleep(pause)
    raise OverpassError("усі сервери Overpass недоступні:\n    " + "\n    ".join(failures))
