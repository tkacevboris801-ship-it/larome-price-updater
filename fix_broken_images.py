import argparse
import csv
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import import_new_perfumes as imp

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

FALLBACK_FEEDS: list[tuple[str, str, list[str]]] = [
    (
        "goldapple",
        "Золотое Яблоко",
        [
            os.environ.get("FEED_GOLDAPPLE_URL")
            or "https://feeds.advcake.ru/feed/download/2e2663c5b495599ca2db246b946613ba?webmaster=3ab3ecf1"
        ],
    ),
    (
        "rivegauche",
        "Рив Гош",
        [
            os.environ.get("FEED_RIVEGAUCHE_URL")
            or "https://feeds.advcake.ru/feed/download/65f53094163e0b273b33cc81f7cba45c?webmaster=3ab3ecf1"
        ],
    ),
    (
        "letual",
        "Л'Этуаль",
        [
            os.environ.get("FEED_LETUAL_URL_1")
            or "https://partner.letu.ru/api/xmlfeeds/download/617e0269-d238-40ac-a27a-032a46094ea5.xml?alias=qjipu&erid=CQH36pWzJqMnsPNHTNbupG3xg8gP1faTUeG8zBjJHjTn1n",
            os.environ.get("FEED_LETUAL_URL_2")
            or "https://partner.letu.ru/api/xmlfeeds/download/4e266322-cc8f-4d55-aa55-33a61b55c287.xml?alias=qjipu&erid=",
        ],
    ),
    (
        "randewoo",
        "Randewoo",
        [
            os.environ.get("FEED_RANDEWOO_URL")
            or "https://export.gdeslon.ru/uploads/exports/b9576b2a66f014b0af2dae21a25a48d23cd34a5d.xml.zip"
        ],
    ),
]

BAD_IMAGE_PATTERNS = (
    "letu-share",
    "share.png",
    "share.jpg",
    "og-image",
    "og_image",
    "placeholder",
    "no-image",
    "no_image",
    "noimage",
    "default-image",
    "/logo",
    "favicon",
)


def is_placeholder_image_url(url: str) -> bool:
    low = (url or "").lower()
    return any(pat in low for pat in BAD_IMAGE_PATTERNS)


def safe_db(query_builder, retries: int = 4):
    last_err = None
    for attempt in range(retries):
        try:
            return query_builder.execute()
        except Exception as e:
            last_err = e
            if attempt == retries - 1:
                print(f"⚠️ Ошибка запроса к БД: {last_err}")
                return None
            time.sleep(1.2 * (attempt + 1))
    return None


IMAGE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}


def check_image_url(url: str, timeout: float = 8.0) -> tuple[str, bool, int, str]:
    """Проверяет, что URL картинки реально отдаёт 200/206, не HTML и не заглушка сайта."""
    if not url or not url.startswith("http"):
        return url, False, 0, "empty"
    if is_placeholder_image_url(url):
        return url, False, 200, "placeholder"
    try:
        req = urllib.request.Request(url, headers=IMAGE_HEADERS, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = int(resp.status)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if code in (200, 206, 301, 302, 304) and ("text/html" not in ctype):
                return url, True, code, ""
            return url, False, code, ctype[:40]
    except urllib.error.HTTPError as e:
        if e.code in (403, 405):
            try:
                h2 = dict(IMAGE_HEADERS)
                h2["Range"] = "bytes=0-1023"
                req2 = urllib.request.Request(url, headers=h2, method="GET")
                with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                    code2 = int(resp2.status)
                    ctype2 = (resp2.headers.get("Content-Type") or "").lower()
                    if code2 in (200, 206) and ("text/html" not in ctype2):
                        return url, True, code2, ""
                    return url, False, code2, ctype2[:40]
            except urllib.error.HTTPError as e2:
                return url, False, int(e2.code), f"HTTP {e2.code}"
            except Exception as e2:
                return url, False, 0, str(e2)[:60]
        return url, False, int(e.code), f"HTTP {e.code}"
    except Exception as e:
        return url, False, 0, str(e)[:60]


def fetch_og_image_from_store_page(store_url: str, timeout: float = 10.0) -> str:
    """Резервный способ: вытаскивает og:image со страницы магазина (отбрасывая общие лого/заглушки)."""
    if not store_url or not store_url.startswith("http"):
        return ""
    try:
        req = urllib.request.Request(
            store_url,
            headers={
                "User-Agent": IMAGE_HEADERS["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if int(resp.status) != 200:
                return ""
            html = resp.read(200_000).decode("utf-8", errors="ignore")
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](https?://[^"\']+)["\']', html, re.I)
        if not m:
            m = re.search(r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+property=["\']og:image["\']', html, re.I)
        if m:
            u = m.group(1).strip()
            if u and not is_placeholder_image_url(u):
                return u
    except Exception:
        pass
    return ""


def fetch_all_perfumes() -> list[dict]:
    rows: list[dict] = []
    offset = 0
    step = 1000
    while True:
        res = safe_db(
            imp.supabase.table("perfumes")
            .select("id, brand, title, image_url")
            .order("id")
            .range(offset, offset + step - 1)
        )
        if not res or not res.data:
            break
        rows.extend(res.data)
        if len(res.data) < step:
            break
        offset += step
    return rows


def build_feed_image_index() -> dict[str, tuple[str, str]]:
    """
    Скачивает 4 официальных XML-фида и строит индекс dedup_key -> (image_url, store_name).
    Приоритет качества фото: Золотое Яблоко > Рив Гош > Л'Этуаль > Randewoo.
    """
    priority = {"Золотое Яблоко": 4, "Рив Гош": 3, "Л'Этуаль": 2, "Randewoo": 1}
    img_by_key: dict[str, tuple[str, str, int]] = {}

    for _, store_name, feed_urls in FALLBACK_FEEDS:
        prio = priority.get(store_name, 1)
        for feed_url in feed_urls:
            feed_url = (feed_url or "").strip()
            if not feed_url:
                continue
            xml_path = imp.download_feed_to_temp(feed_url, store_name)
            if not xml_path:
                print(f"   ⚠️ [{store_name}] не удалось скачать фид")
                continue
            added = 0
            try:
                for off in imp.iter_xml_perfume_offers(xml_path, store_name):
                    pic = (off.get("image_url") or "").strip()
                    if not pic.startswith("http") or is_placeholder_image_url(pic):
                        continue
                    k1, k2, k3 = imp.build_dedup_keys(off["brand"], off["title"])
                    for k in (k1, k2, k3):
                        if not k:
                            continue
                        prev = img_by_key.get(k)
                        if prev is None or prio > prev[2]:
                            img_by_key[k] = (pic, store_name, prio)
                            added += 1
            finally:
                try:
                    os.remove(xml_path)
                except Exception:
                    pass
            print(f"   📦 [{store_name}] проиндексировано ключей картинок: {added}")

    return {k: (u, st) for k, (u, st, _) in img_by_key.items()}


def main():
    parser = argparse.ArgumentParser(description="Поиск и автоматическая замена битых картинок (404/заглушек) в perfumes")
    parser.add_argument("--apply", action="store_true", help="Реально обновить perfumes.image_url в Supabase (без флага — dry-run)")
    parser.add_argument("--workers", type=int, default=24, help="Число потоков проверки HTTP (по умолчанию 24)")
    parser.add_argument("--out", type=str, default="broken_images_report.csv", help="Файл CSV-отчёта")
    args = parser.parse_args()

    mode_str = "APPLY (РЕАЛЬНОЕ ОБНОВЛЕНИЕ)" if args.apply else "DRY-RUN (ТОЛЬКО ОТЧЁТ)"
    print(f"🖼️ ЗАПУСК ПОЧИНКИ БИТЫХ КАРТИНОК SILLAGE v1.1 | Режим: {mode_str}")

    perfumes = fetch_all_perfumes()
    print(f"📦 Загружено карточек из perfumes: {len(perfumes)}")

    # 1. Находим все битые URL картинок и заглушки в 24 потока
    by_url: dict[str, list[dict]] = defaultdict(list)
    broken_cards: list[tuple[dict, int, str]] = []
    for p in perfumes:
        img = (p.get("image_url") or "").strip()
        if not img.startswith("http"):
            broken_cards.append((p, 0, "empty"))
        elif is_placeholder_image_url(img):
            broken_cards.append((p, 200, "placeholder"))
        else:
            by_url[img].append(p)

    print(f"🔎 Проверяем {len(by_url)} уникальных URL картинок в {args.workers} потоков...")
    checked = 0
    with ThreadPoolExecutor(max_workers=max(4, min(args.workers, 40))) as ex:
        futs = [ex.submit(check_image_url, u) for u in by_url]
        for fut in as_completed(futs):
            url, ok, code, err = fut.result()
            checked += 1
            if not ok:
                for p in by_url[url]:
                    broken_cards.append((p, code, err))
            if checked % 2000 == 0 or checked == len(by_url):
                print(f"   🖼️ Проверено: {checked}/{len(by_url)} (битых карточек: {len(broken_cards)})")

    print(f"\n📊 Найдено карточек с битыми картинками/заглушками: {len(broken_cards)}")
    if not broken_cards:
        print("🎉 Все картинки в каталоге живые!")
        return

    # 2. Индексируем картинки из 4 официальных XML-фидов
    print("\n📡 Загружаем актуальные картинки из 4 официальных XML-фидов...")
    feed_img_idx = build_feed_image_index()
    print(f"   ✅ Всего уникальных ключей картинок из фидов: {len(feed_img_idx)}")

    # Подгружаем живые store_url из perfume_prices только для битых карточек
    broken_pids = [str(p["id"]) for p, _, _ in broken_cards]
    store_urls_by_pid: dict[str, list[str]] = defaultdict(list)
    for i in range(0, len(broken_pids), 50):
        chunk = broken_pids[i : i + 50]
        res = safe_db(
            imp.supabase.table("perfume_prices")
            .select("perfume_id, store_name, store_url")
            .in_("perfume_id", chunk)
            .neq("volume", "REVIEW")
        )
        for r in (res.data if res and res.data else []):
            su = (r.get("store_url") or "").strip()
            if su.startswith("http"):
                store_urls_by_pid[str(r["perfume_id"])].append(su)

    # 3. Подбираем и проверяем живую замену для каждой битой карточки
    fixed_candidates: list[tuple[dict, str, str, str]] = []
    unfixed: list[tuple[dict, int, str]] = []

    for p, code, err in broken_cards:
        pid = str(p["id"])
        brand = (p.get("brand") or "").strip()
        title = (p.get("title") or "").strip()
        old_url = (p.get("image_url") or "").strip()

        new_url = ""
        source = ""

        # Источник 1: XML-фиды
        k1, k2, k3 = imp.build_dedup_keys(brand, title)
        for k in (k1, k2, k3):
            if k and k in feed_img_idx:
                cand_u, st_name = feed_img_idx[k]
                if cand_u != old_url:
                    _, ok, _, _ = check_image_url(cand_u, timeout=8.0)
                    if ok:
                        new_url = cand_u
                        source = f"XML:{st_name}"
                        break

        # Источник 2: og:image с живых страниц магазинов из perfume_prices (без заглушек!)
        if not new_url:
            for su in store_urls_by_pid.get(pid, [])[:3]:
                og = fetch_og_image_from_store_page(su, timeout=8.0)
                if og and og != old_url:
                    _, ok, _, _ = check_image_url(og, timeout=8.0)
                    if ok:
                        new_url = og
                        source = "OG_IMAGE"
                        break

        if new_url:
            fixed_candidates.append((p, old_url, new_url, source))
        else:
            unfixed.append((p, code, err))

    print("\n============================================================")
    print(f"📊 ИТОГИ ПОДБОРА ЗАМЕН ДЛЯ {len(broken_cards)} БИТЫХ КАРТИНОК:")
    print(f"   • ✅ Найдена проверенная живая замена (HTTP 200): {len(fixed_candidates)}")
    print(f"   • ⚠️ Пока без замены (нет в фидах и на страницах): {len(unfixed)}")
    print("============================================================\n")

    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["status", "perfume_id", "brand", "title", "old_url", "new_url", "source"])
        for p, old_u, new_u, src in fixed_candidates:
            w.writerow(["FIXED_CANDIDATE", p["id"], p.get("brand"), p.get("title"), old_u, new_u, src])
        for p, code, err in unfixed:
            w.writerow(["UNFIXED", p["id"], p.get("brand"), p.get("title"), p.get("image_url") or "", "", f"{code} {err}".strip()])
    print(f"💾 Отчёт сохранён в {args.out}")

    if fixed_candidates:
        print("\n🔍 ПРИМЕРЫ НАЙДЕННЫХ ЗАМЕН (ТОП-25):")
        for idx, (p, _, new_u, src) in enumerate(fixed_candidates[:25], 1):
            print(f"   {idx}. {p.get('brand')} — {p.get('title')} [{src}] -> {new_u}")

    if not args.apply:
        print("\nℹ️ Dry-run завершён. Запустите с --apply, чтобы записать новые картинки в Supabase.")
        return

    updated = 0
    for p, _, new_u, _ in fixed_candidates:
        res = safe_db(imp.supabase.table("perfumes").update({"image_url": new_u}).eq("id", p["id"]))
        if res is not None:
            updated += 1
    print(f"\n🎉 ГОТОВО! Обновлено живых картинок в perfumes: {updated}/{len(fixed_candidates)}")


if __name__ == "__main__":
    main()
