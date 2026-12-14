import argparse
import os
import random
import sys
import time
from bs4 import BeautifulSoup

import update_prices as up

STORE_NAME = "AllureParfum"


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


def fetch_allure_offers_for_perfume(
    brand: str,
    title: str,
    candidate_urls: list[str],
    target_conc: str | None,
) -> tuple[str, list[dict]]:
    """
    Тихий однопоточный HTTP-запрос карточки AllureParfum через Yandex RU Relay.
    Возвращает (status, offers): 'FOUND' | 'NOT_FOUND' | 'BLOCKED'.
    """
    saw_valid = False
    saw_blocked = False

    for product_url in candidate_urls[:2]:
        h_code, final_u, h_html = up._fetch_allure_page_via_relay_get(product_url, timeout_sec=25.0)
        if h_code in (429, 502, 503):
            time.sleep(random.uniform(5.0, 7.5))
            h_code, final_u, h_html = up._fetch_allure_page_via_relay_get(product_url, timeout_sec=25.0)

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
            if not up._is_new_store_page_match(brand, title, h1_t, doc_t, final_u, target_conc=target_conc):
                continue
            base_u = final_u.split("?")[0]
            h_offers = up.extract_multi_row_store_offers_from_html(h_html, STORE_NAME, base_u)
            if h_offers:
                return up.STATUS_FOUND, h_offers
        elif h_code in (401, 403, 407, 429, 500, 502, 503):
            print(f"    🛡️ [{STORE_NAME}] Relay HTTP {h_code} на {product_url}")
            saw_blocked = True
            break
        elif h_code == 0:
            print(f"    ⚠️ [{STORE_NAME}] Ошибка релея на {product_url}: {h_html[:100]}")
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

    parser = argparse.ArgumentParser(description="Тихая однопоточная синхронизация цен AllureParfum через sitemap.xml")
    parser.add_argument("query", nargs="*", help="Быстрый тест 1 аромата (например: Mancera Eternal Wood)")
    parser.add_argument("--pause-min", type=float, default=1.4, help="Мин. пауза между запросами (сек)")
    parser.add_argument("--pause-max", type=float, default=2.2, help="Макс. пауза между запросами (сек)")
    args = parser.parse_args()

    search_filter = " ".join(args.query).strip()
    up.ACTIVE_RU_RELAY_URL = (
        os.environ.get("RU_RELAY_URL") or "https://functions.yandexcloud.net/d4ei70rrv3jioggqbpde"
    ).strip()
    up.ACTIVE_RU_RELAY_TOKEN = (os.environ.get("RU_RELAY_TOKEN") or "").strip()

    print(
        f"🌸 ЗАПУСК ТИХОЙ СИНХРОНИЗАЦИИ [{STORE_NAME}] (1 поток, без Playwright)"
        f"{' — тест: ' + search_filter if search_filter else ''}..."
    )

    # 1. Загружаем sitemap.xml ОДИН раз (с мягкими повторами)
    sm_cnt = 0
    for attempt in range(3):
        if attempt > 0:
            wait_s = 10 * attempt
            print(f"   ⏳ Повтор загрузки sitemap.xml через {wait_s} сек...")
            time.sleep(wait_s)
        sm_cnt = up.load_allureparfum_sitemap_index()
        if up.ALLURE_SITEMAP_READY:
            break

    if up.ALLURE_SITEMAP_READY:
        print(f"🗺️ [{STORE_NAME}] sitemap.xml загружен: {sm_cnt} карточек товаров.")
    else:
        print(f"⚠️ [{STORE_NAME}] sitemap.xml не удалось загрузить (получено {sm_cnt} ссылок).")
        if not search_filter:
            print(f"🛡️ [{STORE_NAME}] В полном режиме без sitemap.xml останавливаемся, чтобы не бить сайт вслепую и не трогать старые цены.")
            return

    # 2. Загружаем список ароматов из Supabase
    if search_filter:
        longest_word = max(search_filter.split(), key=len)
        res_t = up.safe_db(up.supabase.table("perfumes").select("id, title, brand, price").ilike("title", f"%{longest_word}%"))
        res_b = up.safe_db(up.supabase.table("perfumes").select("id, title, brand, price").ilike("brand", f"%{longest_word}%"))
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

    # 4. В памяти отбираем ТОЛЬКО те ароматы, которые реально есть в sitemap.xml (или в базе по известной ссылке)
    tasks: list[tuple[dict, list[str]]] = []
    removed_from_sitemap_pids: list[tuple[str, int]] = []

    for p in perfumes:
        pid = str(p["id"])
        brand = str(p.get("brand") or "").strip()
        title = str(p.get("title") or "").strip()
        if not brand or not title:
            continue

        direct_urls = up.build_direct_store_product_urls("allureparfum", "https://allureparfum.ru", brand, title)
        cand_urls: list[str] = []

        if up.ALLURE_SITEMAP_READY:
            sm_matches = up.lookup_allureparfum_sitemap_urls(brand, title, direct_urls)
            cand_urls = [u for u, _ in sm_matches]
        else:
            cand_urls = direct_urls[:3]

        # Если у аромата уже есть валидная известная ссылка в БД и она есть в sitemap — ставим её первой
        for r in existing_by_pid.get(pid, []):
            su = (r.get("store_url") or "").strip().split("?", 1)[0]
            if su.startswith("http") and "allureparfum.ru/" in su.lower():
                if (not up.ALLURE_SITEMAP_READY) or (su in up.ALLURE_SITEMAP_URLS):
                    if su not in cand_urls:
                        cand_urls.insert(0, su)
                    break

        if cand_urls:
            tasks.append((p, cand_urls))
        elif up.ALLURE_SITEMAP_READY and pid in existing_by_pid:
            removed_from_sitemap_pids.append((pid, int(p.get("price") or 0)))

    print(
        f"🎯 Отобрано для проверки на сайте: {len(tasks)} из {len(perfumes)} ароматов "
        f"(исчезли из sitemap: {len(removed_from_sitemap_pids)} шт.)\n"
    )

    # 5. Удаляем старые цены у ароматов, которые пропали из официального sitemap.xml
    if removed_from_sitemap_pids and not search_filter:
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
        target_conc = up.extract_concentration_group(title)

        status, offers = fetch_allure_offers_for_perfume(brand, title, cand_urls, target_conc)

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

        # Сравниваем с уже сохранёнными строками AllureParfum (0 лишних запросов, если цены не поменялись!)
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
    main()
