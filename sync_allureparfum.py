import argparse
import atexit
import base64
import gzip
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from bs4 import BeautifulSoup

import update_prices as up

STORE_NAME = "AllureParfum"
PROBE_URL = "https://allureparfum.ru/katalog/uniseks-parfyumeriya/mancera/mancera-eternal-wood.html"

PW_SESSION = None


class PlaywrightAllureSession:
    """
    Стандартная headless-сессия Playwright Chromium (без прокси) для загрузки JS-страниц allureparfum.ru.
    1) Открывает страницу в браузере и дожидается стандартного редиректа/загрузки контента с cookie.
    2) Дальше выполняет быстрые HTTP-запросы через context.request.get() с сохранённой сессией.
    3) Если сервер снова вернул 503 — повторяет загрузку страницы в браузере для обновления сессии.
    """

    def __init__(self):
        from playwright.sync_api import sync_playwright

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._context = self._browser.new_context(
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1366, "height": 768},
        )
        self._page = self._context.new_page()
        self._page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )
        self.ready = False

    def _is_interstitial_html(self, status: int, body: str) -> bool:
        low = (body or "")[:1500].lower()
        if status in (403, 503):
            return True
        if len(body or "") < 12000 and any(
            m in low for m in ("ddos-guard", "проверка вашего", "checking your browser")
        ):
            return True
        return False

    def warm_up(self, target_url: str = PROBE_URL, max_wait_sec: float = 20.0) -> tuple[int, str, str]:
        """Открывает страницу в Chromium и ждёт завершения JS-редиректа/загрузки HTML."""
        try:
            resp = self._page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            code = resp.status if resp else 0
            deadline = time.time() + max_wait_sec
            while time.time() < deadline:
                html = self._page.content()
                if not self._is_interstitial_html(code, html) and (len(html) > 15000 or "<urlset" in html.lower()):
                    self.ready = True
                    return 200, self._page.url, html
                time.sleep(1.5)
                try:
                    cur_html = self._page.content()
                    if len(cur_html) > 15000 and not self._is_interstitial_html(200, cur_html):
                        self.ready = True
                        return 200, self._page.url, cur_html
                except Exception:
                    pass
            final_html = self._page.content()
            if len(final_html) > 15000 and not self._is_interstitial_html(200, final_html):
                self.ready = True
                return 200, self._page.url, final_html
            return code or 503, self._page.url, final_html
        except Exception as e:
            return 0, target_url, f"__ERR__:{str(e)[:120]}"

    def get(self, url: str, timeout_sec: float = 25.0, retry_browser: bool = True) -> tuple[int, str, str]:
        """Быстрый HTTP GET через контекст браузера с активными cookie."""
        try:
            resp = self._context.request.get(
                url,
                timeout=int(timeout_sec * 1000),
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                },
            )
            status = int(resp.status)
            body = resp.text()
            final_u = resp.url or url
            if retry_browser and self._is_interstitial_html(status, body):
                return self.warm_up(url, max_wait_sec=16.0)
            return status, final_u, body
        except Exception as e:
            return 0, url, f"__ERR__:{str(e)[:120]}"

    def close(self):
        for fn in (
            lambda: self._context.close(),
            lambda: self._browser.close(),
            lambda: self._pw.stop(),
        ):
            try:
                fn()
            except Exception:
                pass


def close_pw_session():
    global PW_SESSION
    if PW_SESSION is not None:
        PW_SESSION.close()
        PW_SESSION = None


atexit.register(close_pw_session)


def activate_playwright_fallback() -> bool:
    """Поднимает headless Chromium для загрузки JS-страниц без прокси."""
    global PW_SESSION
    if PW_SESSION is not None and PW_SESSION.ready:
        return True
    print(f"🌐 [{STORE_NAME}] Переключаемся на headless Chromium (загрузка JS-страницы без прокси)...")
    try:
        PW_SESSION = PlaywrightAllureSession()
        code, _, html = PW_SESSION.warm_up(PROBE_URL, max_wait_sec=22.0)
        cookies = [c["name"] for c in PW_SESSION._context.cookies()]
        print(f"🧪 [{STORE_NAME}] Chromium probe -> HTTP {code} ({len(html)} симв., cookies={len(cookies)})")
        if code == 200 and len(html) > 15000:
            print(f"✅ [{STORE_NAME}] Браузерная сессия готова! Продолжаем быстро через контекст Chromium.")
            return True
        close_pw_session()
        return False
    except Exception as e:
        print(f"⚠️ [{STORE_NAME}] Не удалось запустить Playwright Chromium: {e}")
        close_pw_session()
        return False


def allure_http_get(url: str, timeout_sec: float = 25.0) -> tuple[int, str, str]:
    """Единый транспорт: если активна Playwright-сессия — идём через неё, иначе через Yandex Relay."""
    if PW_SESSION is not None and PW_SESSION.ready:
        return PW_SESSION.get(url, timeout_sec=timeout_sec)
    return up._fetch_allure_page_via_relay_get(url, timeout_sec=timeout_sec)


def _fetch_sitemap_locs_via_relay(sm_url: str, timeout_sec: float = 30.0) -> tuple[int, list[str]]:
    """Запрашивает у sillage-ru-relay сжатый список <loc> (mode=sitemap_locs), обходя лимит 3.5 МБ."""
    if not up.ACTIVE_RU_RELAY_URL:
        return 0, []
    qs = urllib.parse.urlencode({
        "token": up.ACTIVE_RU_RELAY_TOKEN,
        "url": sm_url,
        "mode": "sitemap_locs",
    })
    req = urllib.request.Request(
        f"{up.ACTIVE_RU_RELAY_URL}?{qs}",
        method="GET",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json,*/*;q=0.8",
        },
    )
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        st = int(data.get("status") or 0)
        if st == 200 and data.get("locs_gz_b64"):
            txt = gzip.decompress(base64.b64decode(data["locs_gz_b64"])).decode("utf-8", errors="ignore")
            return st, [u.strip() for u in txt.splitlines() if u.strip()]
        if st == 200 and data.get("body_b64"):
            xml_txt = base64.b64decode(data["body_b64"]).decode("utf-8", errors="ignore")
            return st, re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", xml_txt, flags=re.I)
        return st, []
    except Exception:
        return 0, []


def _fetch_direct_xml(url: str, timeout_sec: float = 25.0) -> tuple[int, str]:
    """Прямая загрузка большого XML (если Yandex Relay упёрся в лимит ответа 3.5 МБ)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/xml,text/xml,*/*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=ssl_ctx) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return int(resp.status), raw.decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return int(e.code), ""
    except Exception as e:
        return 0, f"__ERR__:{str(e)[:120]}"


def preload_all_allure_prices() -> dict[str, list[dict]]:
    """Загружает все существующие строки AllureParfum из perfume_prices пачками по 1000."""
    by_pid: dict[str, list[dict]] = {}
    offset = 0
    step = 1000
    while True:
        res = up.safe_db(
            up.supabase.table("perfume_prices")
            .select("perfume_id, store_name, store_url, volume, price")
            .eq("store_name", STORE_NAME)
            .neq("volume", "REVIEW")
            .order("id")
            .range(offset, offset + step - 1)
        )
        rows = (res.data if res and hasattr(res, "data") else []) or []
        for r in rows:
            pid = str(r.get("perfume_id") or "")
            if pid:
                by_pid.setdefault(pid, []).append(r)
        if len(rows) < step:
            break
        offset += step
    return by_pid


def sync_perfume_min_price(perfume_id: str, old_price: int) -> int:
    """Пересчитывает минимальную цену perfumes.price только если она реально изменилась."""
    res = up.safe_db(
        up.supabase.table("perfume_prices")
        .select("price")
        .eq("perfume_id", perfume_id)
        .neq("volume", "REVIEW")
        .gt("price", 0)
    )
    prices = [
        int(r.get("price") or 0)
        for r in ((res.data if res and hasattr(res, "data") else []) or [])
        if int(r.get("price") or 0) > 0
    ]
    new_min = min(prices) if prices else 0
    if new_min != old_price:
        up.safe_db(
            up.supabase.table("perfumes")
            .update({"price": new_min}, returning="minimal")
            .eq("id", perfume_id)
        )
    return new_min


def load_allure_sitemap_verbose() -> tuple[int, int]:
    """
    Загружает sitemap AllureParfum (через Yandex Relay или активную Chromium-сессию).
    Возвращает (кол-во_ссылок, последний_http_код).
    """
    up.ALLURE_SITEMAP_READY = False
    up.ALLURE_SITEMAP_URLS.clear()
    up.ALLURE_SITEMAP_BY_BRAND.clear()

    sitemap_candidates: list[str] = []
    st_rob, _, rob_txt = allure_http_get("https://allureparfum.ru/robots.txt", timeout_sec=20.0)
    print(f"🔎 [{STORE_NAME}] robots.txt -> HTTP {st_rob} ({len(rob_txt)} симв.)")
    if st_rob == 200 and rob_txt and not rob_txt.startswith("__ERR__:"):
        for m in re.findall(r"^\s*Sitemap:\s*(https?://\S+)", rob_txt, flags=re.I | re.M):
            u = m.strip()
            if u not in sitemap_candidates:
                sitemap_candidates.append(u)

    for fallback_u in ("https://allureparfum.ru/sitemap.xml", "https://allureparfum.ru/sitemap_index.xml"):
        if fallback_u not in sitemap_candidates:
            sitemap_candidates.append(fallback_u)

    last_code = st_rob
    root_xml = ""
    chosen_u = ""
    for sm_url in sitemap_candidates:
        time.sleep(1.2)
        st, _, body = allure_http_get(sm_url, timeout_sec=25.0)
        last_code = st
        preview = body[:120].replace("\n", " ") if body else ""
        print(f"🔎 [{STORE_NAME}] {sm_url} -> HTTP {st} ({len(body)} симв.) | {preview}")
        if st == 200 and body and not body.startswith("__ERR__:") and ("<urlset" in body.lower() or "<sitemapindex" in body.lower()):
            root_xml = body
            chosen_u = sm_url
            break

    if not root_xml:
        return 0, last_code

    if "<sitemapindex" in root_xml.lower():
        child_sitemaps = re.findall(r"<loc>\s*(https?://[^<\s]+\.xml[^<\s]*)\s*</loc>", root_xml, flags=re.I)
        child_sitemaps.sort(
            key=lambda u: (0 if any(k in u.lower() for k in ("iblock", "katalog", "catalog", "product", "goods")) else 1, u)
        )
        print(f"   📂 Найдено дочерних sitemap в {chosen_u}: {len(child_sitemaps)} шт.")
        for sm_u in child_sitemaps[:15]:
            time.sleep(0.8)
            before_cnt = len(up.ALLURE_SITEMAP_URLS)
            if PW_SESSION is not None and PW_SESSION.ready:
                st_pw, _, pw_xml = PW_SESSION.get(sm_u, timeout_sec=30.0)
                if st_pw == 200 and pw_xml and "<urlset" in pw_xml.lower():
                    up._index_allure_sitemap_urls(pw_xml)
                    added = len(up.ALLURE_SITEMAP_URLS) - before_cnt
                    if added > 0:
                        print(f"   ✅ {sm_u} (Chromium session, {len(pw_xml)//1024} КБ) -> +{added} товаров")
                    continue
            st_c, locs = _fetch_sitemap_locs_via_relay(sm_u, timeout_sec=30.0)
            if st_c == 200 and locs:
                up._index_allure_sitemap_urls("\n".join(f"<loc>{u}</loc>" for u in locs))
                added = len(up.ALLURE_SITEMAP_URLS) - before_cnt
                if added > 0:
                    print(f"   ✅ {sm_u} (релей sitemap_locs) -> +{added} товаров")
            else:
                st_d, dir_xml = _fetch_direct_xml(sm_u, timeout_sec=30.0)
                if st_d == 200 and dir_xml and "<urlset" in dir_xml.lower():
                    up._index_allure_sitemap_urls(dir_xml)
                    added = len(up.ALLURE_SITEMAP_URLS) - before_cnt
                    print(f"   ✅ {sm_u} (напрямую gzip, {len(dir_xml)//1024} КБ) -> +{added} товаров")
                elif st_c != 200:
                    print(f"   ⚠️ Дочерний {sm_u} -> релей HTTP {st_c}, direct HTTP {st_d}")
    else:
        up._index_allure_sitemap_urls(root_xml)

    if len(up.ALLURE_SITEMAP_URLS) >= 500:
        up.ALLURE_SITEMAP_READY = True
    return len(up.ALLURE_SITEMAP_URLS), 200


def fetch_allure_offers_for_perfume(
    brand: str,
    title: str,
    candidate_urls: list[str],
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> tuple[str, list[dict]]:
    """
    Тихий однопоточный запрос карточки AllureParfum (через Yandex Relay или Chromium-сессию).
    Возвращает (status, offers): 'FOUND' | 'NOT_FOUND' | 'BLOCKED'.
    """
    saw_valid = False
    saw_blocked = False

    for product_url in candidate_urls[:2]:
        h_code, final_u, h_html = allure_http_get(product_url, timeout_sec=25.0)
        if h_code in (429, 502, 503):
            time.sleep(random.uniform(5.0, 7.5))
            h_code, final_u, h_html = allure_http_get(product_url, timeout_sec=25.0)

        if h_code in (404, 410):
            saw_valid = True
            continue

        if h_code == 200 and h_html and not h_html.startswith("__ERR__:"):
            soup_h = BeautifulSoup(h_html, "html.parser")
            h1_el = soup_h.find("h1")
            h1_t = h1_el.get_text(" ", strip=True) if h1_el else ""
            title_el = soup_h.find("title")
            doc_t = title_el.get_text(" ", strip=True) if title_el else ""
            low_h = f"{h1_t} {doc_t} {h_html[:800]}".lower()
            if any(w in low_h for w in ("403 error forbidden", "доступ к сайту", "ddos-guard", "проверка вашего", "access denied")):
                saw_blocked = True
                break
            saw_valid = True
            if not up._is_new_store_page_match(brand, title, h1_t, doc_t, final_u, target_conc=target_conc, target_gender=target_gender):
                continue
            base_u = final_u.split("?")[0]
            h_offers = up.extract_multi_row_store_offers_from_html(h_html, STORE_NAME, base_u)
            if h_offers:
                return up.STATUS_FOUND, h_offers
        elif h_code in (401, 403, 407, 429, 500, 502, 503):
            print(f"    🛡️ [{STORE_NAME}] HTTP {h_code} на {product_url}")
            saw_blocked = True
            break
        elif h_code == 0:
            print(f"    ⚠️ [{STORE_NAME}] Ошибка запроса на {product_url}: {h_html[:100]}")
            saw_blocked = True
            break

    if saw_valid:
        return up.STATUS_NOT_FOUND, []
    return (up.STATUS_BLOCKED if saw_blocked else up.STATUS_NOT_FOUND), []


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Тихая синхронизация цен AllureParfum через sitemap.xml")
    parser.add_argument("query", nargs="*", help="Быстрый тест 1 аромата (например: Mancera Eternal Wood)")
    parser.add_argument("--shard", type=int, default=0, help="Индекс шарда (0..total-shards-1)")
    parser.add_argument("--total-shards", type=int, default=1, help="Общее число шардов")
    parser.add_argument("--pause-min", type=float, default=0.45, help="Мин. пауза между запросами (сек)")
    parser.add_argument("--pause-max", type=float, default=0.85, help="Макс. пауза между запросами (сек)")
    args = parser.parse_args()

    search_filter = " ".join(args.query).strip()
    shard_idx = max(0, args.shard)
    total_shards = max(1, args.total_shards)
    if search_filter or shard_idx >= total_shards:
        shard_idx = 0
        total_shards = 1
    shard_lbl = f" шард {shard_idx + 1}/{total_shards}" if total_shards > 1 else ""

    up.ACTIVE_RU_RELAY_URL = (
        os.environ.get("RU_RELAY_URL") or "https://functions.yandexcloud.net/d4ei70rrv3jioggqbpde"
    ).strip()
    up.ACTIVE_RU_RELAY_TOKEN = (os.environ.get("RU_RELAY_TOKEN") or "sillage_ru_2026").strip()

    print(
        f"🌸 ЗАПУСК ТИХОЙ СИНХРОНИЗАЦИИ [{STORE_NAME}{shard_lbl}] v2.2 (Relay + Chromium fallback)"
        f"{' — тест: ' + search_filter if search_filter else ''}..."
    )

    # Небольшой разброс старта между шардами, чтобы не дёргать sitemap.xml в одну секунду
    if total_shards > 1 and (shard_idx % 2) > 0:
        stagger = 8.0 + random.uniform(2.0, 6.0)
        time.sleep(stagger)

    # 1. Загружаем sitemap.xml через релей; при HTTP 503/403 автоматически переключаемся на headless Chromium
    sm_cnt, sm_code = load_allure_sitemap_verbose()
    known_urls_only_mode = False

    if up.ALLURE_SITEMAP_READY:
        print(f"🗺️ [{STORE_NAME}] sitemap.xml загружен: {sm_cnt} карточек товаров.")
    else:
        print(f"⚠️ [{STORE_NAME}] sitemap.xml через релей не загрузился (HTTP {sm_code}, ссылок: {sm_cnt}).")
        time.sleep(1.2)
        p_code, _, p_html = allure_http_get(PROBE_URL, timeout_sec=25.0)
        print(f"🧪 [{STORE_NAME}] Пробный запрос карточки через релей -> HTTP {p_code} ({len(p_html)} симв.)")
        if (p_code == 200 or (p_code == 404 and len(p_html) > 30000)) and not p_html.startswith("__ERR__:"):
            print(f"✅ [{STORE_NAME}] Сайт отвечает через релей! Переходим в режим обновления известных URL из БД.")
            known_urls_only_mode = True
        else:
            if activate_playwright_fallback():
                sm_cnt, sm_code = load_allure_sitemap_verbose()
                if up.ALLURE_SITEMAP_READY:
                    print(f"🗺️ [{STORE_NAME}] sitemap.xml загружен через Chromium: {sm_cnt} карточек товаров.")
                else:
                    print(f"✅ [{STORE_NAME}] Chromium загрузил сайт; работаем по известным URL из БД.")
                    known_urls_only_mode = True
            elif not search_filter:
                print(
                    f"🛡️ [{STORE_NAME}] Ни релей (HTTP {p_code}), ни Chromium не получили контент — "
                    f"останавливаемся, чтобы не трогать старые цены."
                )
                return

    # 2. Загружаем список ароматов из Supabase
    if search_filter:
        longest_word = max(search_filter.split(), key=len)
        res_t = up.safe_db(up.supabase.table("perfumes").select("id, title, brand, price, gender, concentration").ilike("title", f"%{longest_word}%"))
        res_b = up.safe_db(up.supabase.table("perfumes").select("id, title, brand, price, gender, concentration").ilike("brand", f"%{longest_word}%"))
        seen_ids = set()
        perfumes = []
        for row in (res_t.data if res_t and res_t.data else []) + (res_b.data if res_b and res_b.data else []):
            rid = str(row["id"])
            if rid not in seen_ids:
                seen_ids.add(rid)
                full_name = f"{row.get('brand', '')} {row.get('title', '')}".lower()
                if all(w in full_name for w in search_filter.lower().split()):
                    perfumes.append(row)
        print(f"🎯 Найдено в БД по запросу «{search_filter}»: {len(perfumes)} шт.")
    else:
        perfumes = up.fetch_all_perfumes_from_db(start_offset=0, max_batch=0)
        print(f"📦 Загружено ароматов из Supabase: {len(perfumes)} шт.")

    if not perfumes:
        print("⚠️ Ароматы не найдены.")
        return

    # 3. Предзагружаем все текущие цены AllureParfum в память
    existing_by_pid = preload_all_allure_prices()
    print(f"💾 Предзагружено существующих ароматов с ценами [{STORE_NAME}]: {len(existing_by_pid)} шт.")

    # 4. Отбираем карточки для проверки
    tasks: list[tuple[dict, list[str]]] = []
    removed_from_sitemap_pids: list[tuple[str, int]] = []

    for p in perfumes:
        pid = str(p["id"])
        brand = str(p.get("brand") or "").strip()
        title = str(p.get("title") or "").strip()
        if not brand or not title:
            continue

        target_gender = (p.get("gender") or "").strip() or None
        db_conc = (p.get("concentration") or "").strip()
        target_conc_plan = up.extract_concentration_group(title) or up.extract_concentration_group(db_conc)
        direct_urls = up.build_direct_store_product_urls("allureparfum", "https://allureparfum.ru", brand, title, target_gender=target_gender)
        cand_urls: list[str] = []

        if up.ALLURE_SITEMAP_READY:
            sm_matches = up.lookup_allureparfum_sitemap_urls(brand, title, direct_urls, target_conc=target_conc_plan, target_gender=target_gender)
            cand_urls = [u for u, _ in sm_matches]
        elif search_filter:
            cand_urls = direct_urls[:3]

        # Известную валидную ссылку из БД ставим первой (только если она проходит проверку пола/фланкеров/концентрации!)
        for r in existing_by_pid.get(pid, []):
            su = (r.get("store_url") or "").strip().split("?", 1)[0]
            if su.startswith("http") and "allureparfum.ru/" in su.lower():
                if (not up.ALLURE_SITEMAP_READY) or (su in up.ALLURE_SITEMAP_URLS):
                    if up.is_strict_match(brand, brand, title, su, check_flankers=True, target_conc=target_conc_plan, target_gender=target_gender):
                        if su not in cand_urls:
                            cand_urls.insert(0, su)
                        break

        if cand_urls:
            tasks.append((p, cand_urls))
        elif up.ALLURE_SITEMAP_READY and pid in existing_by_pid:
            removed_from_sitemap_pids.append((pid, int(p.get("price") or 0)))

    total_matched_all = len(tasks)
    if total_shards > 1:
        tasks = [t for i, t in enumerate(tasks) if i % total_shards == shard_idx]

    mode_lbl = "известных URL из БД" if known_urls_only_mode else "sitemap.xml"
    print(
        f"🎯 Отобрано для проверки ({mode_lbl}{shard_lbl}): {len(tasks)} шт. "
        f"(всего совпадений: {total_matched_all} из {len(perfumes)}, исчезли из sitemap: {len(removed_from_sitemap_pids)} шт.)\n"
    )

    # 5. Удаляем старые цены у ароматов, которые пропали из официального sitemap.xml (только на шарде #0)
    if shard_idx == 0 and removed_from_sitemap_pids and not search_filter and up.ALLURE_SITEMAP_READY:
        del_pids = [pid for pid, _ in removed_from_sitemap_pids]
        for i in range(0, len(del_pids), 30):
            chunk = del_pids[i : i + 30]
            up.safe_db(
                up.supabase.table("perfume_prices")
                .delete(returning="minimal")
                .eq("store_name", STORE_NAME)
                .neq("volume", "REVIEW")
                .in_("perfume_id", chunk)
            )
        for pid, old_p in removed_from_sitemap_pids:
            sync_perfume_min_price(pid, old_p)
        print(f"🧹 Очищено устаревших карточек (нет в sitemap): {len(del_pids)} шт.")

    # 6. Спокойно обходим отобранные карточки в 1 поток
    found_cnt = 0
    not_found_cnt = 0
    blocked_cnt = 0
    unchanged_cnt = 0
    updated_db_cnt = 0
    block_streak = 0
    t_start = time.time()

    for idx, (p, cand_urls) in enumerate(tasks, 1):
        pid = str(p["id"])
        brand = str(p.get("brand") or "").strip()
        title = str(p.get("title") or "").strip()
        old_price = int(p.get("price") or 0)
        target_gender = (p.get("gender") or "").strip() or None
        db_conc = (p.get("concentration") or "").strip()
        target_conc = up.extract_concentration_group(title) or up.extract_concentration_group(db_conc)

        status, offers = fetch_allure_offers_for_perfume(brand, title, cand_urls, target_conc, target_gender=target_gender)

        if status == up.STATUS_BLOCKED:
            blocked_cnt += 1
            block_streak += 1
            if block_streak >= 5:
                print(f"   ⏸️ [{STORE_NAME}] {block_streak} блоков подряд — пауза 60 сек для остывания...")
                time.sleep(60.0)
                block_streak = 0
            else:
                time.sleep(random.uniform(3.0, 5.0))
            continue

        block_streak = 0
        if status == up.STATUS_FOUND:
            found_cnt += 1
        else:
            not_found_cnt += 1

        old_rows = existing_by_pid.get(pid, [])
        old_sig = sorted(
            (str(r.get("volume") or "").strip(), int(r.get("price") or 0), str(r.get("store_url") or "").strip())
            for r in old_rows
        )
        new_sig = sorted(
            (str(o.get("volume") or "").strip(), int(o.get("price") or 0), str(o.get("store_url") or "").strip())
            for o in offers
        )

        if old_sig == new_sig:
            unchanged_cnt += 1
        else:
            if old_rows:
                up.safe_db(
                    up.supabase.table("perfume_prices")
                    .delete(returning="minimal")
                    .eq("perfume_id", pid)
                    .eq("store_name", STORE_NAME)
                    .neq("volume", "REVIEW")
                )
            if offers:
                rows_to_insert = [
                    {
                        "perfume_id": pid,
                        "store_name": STORE_NAME,
                        "volume": o["volume"],
                        "price": o["price"],
                        "store_url": o["store_url"],
                    }
                    for o in offers
                ]
                up.safe_db(up.supabase.table("perfume_prices").insert(rows_to_insert, returning="minimal"))
            sync_perfume_min_price(pid, old_price)
            updated_db_cnt += 1

        if search_filter:
            if offers:
                summary = " | ".join(f"{o['volume']}={o['price']}₽" for o in offers)
                print(f"   ✅ [{idx}/{len(tasks)}] {brand} — {title} -> {summary}")
            else:
                print(f"   ⚪ [{idx}/{len(tasks)}] {brand} — {title} -> нет в наличии")
        elif idx % 50 == 0 or idx == len(tasks):
            elapsed = int(time.time() - t_start)
            print(
                f"   ⏳ [{idx}/{len(tasks)}] ({elapsed}с) | В наличии: {found_cnt} | "
                f"Нет: {not_found_cnt} | Антибот: {blocked_cnt} | "
                f"Обновлено в БД: {updated_db_cnt} | Без изменений: {unchanged_cnt}"
            )

        if idx < len(tasks):
            time.sleep(random.uniform(args.pause_min, args.pause_max))

    total_min = (time.time() - t_start) / 60.0
    print(
        f"\n🎉 [{STORE_NAME}] Готово за {total_min:.1f} мин! "
        f"В наличии: {found_cnt}, Нет: {not_found_cnt}, Антибот: {blocked_cnt}, "
        f"Обновлено в БД: {updated_db_cnt}, Без изменений: {unchanged_cnt}."
    )


if __name__ == "__main__":
    try:
        main()
    finally:
        close_pw_session()
