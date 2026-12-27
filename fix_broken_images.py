import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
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

NON_PERFUME_SKIP_WORDS = (
    "крем", "шампунь", "помада", "тушь", "тени для", "пудра", "румяна",
    "консилер", "тональн", "лак для", "зубная", "маска для", "сыворотка",
    "тоник", "пилинг", "свеча", "candle", "диффузор", "diffuser", "мыло",
    "гель для душа", "лосьон", "дезодорант", "скраб", "подарочный набор",
    "набор ", "aroma box", "аромабокс", "бьюти-бокс", "пробник", "отливант",
    "распив", "семпл", "сэмпл", "sample", "миниатюр", "атомайзер", "косметичка",
)

FLANKER_GUARD_WORDS = {
    "intense", "elixir", "absolu", "absolue", "extreme", "sport", "noir",
    "rouge", "blanc", "rose", "gold", "oud", "velvet", "prive", "lhomme",
    "cologne", "fraiche", "leger", "light", "night", "nuit", "jour",
    "summer", "winter", "limited", "collector", "parfum", "extrait",
}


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


def _extract_jsonld_images(html: str) -> list[str]:
    """Извлекает URL картинок товара из JSON-LD (Schema.org Product)."""
    out: list[str] = []
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.I | re.S,
    ):
        raw = (m.group(1) or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        queue = list(nodes)
        while queue:
            node = queue.pop(0)
            if not isinstance(node, dict):
                continue
            if "@graph" in node and isinstance(node["@graph"], list):
                queue.extend(node["@graph"])
            ntype = str(node.get("@type") or "").lower()
            if "product" in ntype or "image" in node:
                img = node.get("image")
                if isinstance(img, str) and img.startswith("http"):
                    out.append(img.strip())
                elif isinstance(img, dict):
                    u = (img.get("url") or img.get("contentUrl") or "").strip()
                    if u.startswith("http"):
                        out.append(u)
                elif isinstance(img, list):
                    for item in img:
                        if isinstance(item, str) and item.startswith("http"):
                            out.append(item.strip())
                        elif isinstance(item, dict):
                            u = (item.get("url") or item.get("contentUrl") or "").strip()
                            if u.startswith("http"):
                                out.append(u)
    return out


def fetch_image_from_store_page(store_url: str, timeout: float = 10.0) -> str:
    """Резервный способ: вытаскивает фото товара из JSON-LD, og:image или twitter:image."""
    if not store_url or not store_url.startswith("http"):
        return ""
    if "allureparfum.ru" in store_url.lower():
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
            html = resp.read(300_000).decode("utf-8", errors="ignore")

        # 1. Приоритет: Schema.org Product JSON-LD (почти всегда реальное фото товара)
        for u in _extract_jsonld_images(html):
            if u and not is_placeholder_image_url(u):
                return u

        # 2. og:image / twitter:image / image_src
        patterns = (
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](https?://[^"\']+)["\']',
            r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\'](https?://[^"\']+)["\']',
            r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+name=["\']twitter:image["\']',
            r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\'](https?://[^"\']+)["\']',
        )
        for pat in patterns:
            m = re.search(pat, html, re.I)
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


def _prepare_broken_targets(broken_cards: list[tuple[dict, int, str]]):
    """Готовит быстрые индексы для сопоставления ~30-50 битых карточек со всеми офферами XML-фидов."""
    key_to_pids: dict[str, list[str]] = defaultdict(list)
    targets_by_pid: dict[str, dict] = {}
    targets_by_brand_token: dict[str, list[str]] = defaultdict(list)

    for p, _, _ in broken_cards:
        pid = str(p["id"])
        brand = (p.get("brand") or "").strip()
        title = (p.get("title") or "").strip()
        b_slug = imp.canonical_brand_slug(brand)
        b_tokens = [t for t in imp.normalize_text(brand).split() if len(t) >= 2]
        core = imp.get_core_title_tokens(brand, title)
        k1, k2, k3 = imp.build_dedup_keys(brand, title)
        for k in (k1, k2, k3):
            if k:
                key_to_pids[k].append(pid)

        target_flankers = {t for t in imp.normalize_text(title).split() if t in FLANKER_GUARD_WORDS}
        targets_by_pid[pid] = {
            "pid": pid,
            "brand": brand,
            "title": title,
            "b_slug": b_slug,
            "b_tokens": b_tokens,
            "core_tokens": core,
            "flankers": target_flankers,
            "old_url": (p.get("image_url") or "").strip(),
        }
        anchor_tok = b_tokens[0] if b_tokens else b_slug
        if anchor_tok:
            targets_by_brand_token[anchor_tok].append(pid)
        if b_slug and b_slug != anchor_tok:
            targets_by_brand_token[b_slug].append(pid)

    return key_to_pids, targets_by_pid, targets_by_brand_token


def scan_xml_file_for_targets(
    xml_path: str,
    store_name: str,
    prio: int,
    key_to_pids: dict[str, list[str]],
    targets_by_pid: dict[str, dict],
    targets_by_brand_token: dict[str, list[str]],
    best_by_pid: dict[str, tuple[str, str, int]],
) -> tuple[int, int, int]:
    """
    Потоково сканирует ВСЕ <offer> в XML (включая available="false" и без строгого фильтра объёма/категории),
    чтобы найти живую картинку для битых карточек — включая Randewoo, Рив Гош и Л'Этуаль.
    """
    total_offers = 0
    with_pic = 0
    matched_hits = 0

    try:
        context = ET.iterparse(xml_path, events=("end",))
        for _event, elem in context:
            tag = elem.tag.split("}")[-1].lower()
            if tag != "offer":
                continue

            total_offers += 1
            name = ""
            vendor = ""
            model = ""
            type_prefix = ""
            picture = ""

            for child in elem:
                ctag = child.tag.split("}")[-1].lower()
                ctext = (child.text or "").strip()
                if not ctext:
                    continue
                if ctag == "name" and not name:
                    name = ctext
                elif ctag == "vendor" and not vendor:
                    vendor = ctext
                elif ctag == "model" and not model:
                    model = ctext
                elif ctag == "typeprefix" and not type_prefix:
                    type_prefix = ctext
                elif ctag in ("picture", "original_picture") and not picture:
                    if ctext.startswith("http") and not is_placeholder_image_url(ctext):
                        picture = ctext
                elif ctag == "param" and not vendor:
                    pname = (child.attrib.get("name") or "").strip().lower()
                    if pname in ("бренд", "brand", "производитель", "марка"):
                        vendor = ctext

            elem.clear()

            if not picture:
                continue
            raw_title = name or f"{vendor} {model}".strip()
            if not raw_title:
                continue
            with_pic += 1

            check_low = f"{type_prefix} {raw_title}".lower()
            if any(bw in check_low for bw in NON_PERFUME_SKIP_WORDS):
                continue

            # 1) Точный поиск по dedup_key (если есть vendor)
            if vendor:
                cleaned = imp.clean_product_title(vendor, raw_title) or raw_title
                k1, k2, k3 = imp.build_dedup_keys(vendor, cleaned)
                for k in (k1, k2, k3):
                    if k and k in key_to_pids:
                        score = prio * 10 + 5
                        for pid in key_to_pids[k]:
                            if picture == targets_by_pid[pid]["old_url"]:
                                continue
                            prev = best_by_pid.get(pid)
                            if prev is None or score > prev[2]:
                                best_by_pid[pid] = (picture, f"XML:{store_name}", score)
                                matched_hits += 1

            # 2) Прямой токен-матч по целевым ~30-50 битым карточкам (спасает Randewoo/Рив Гош без <vendor>!)
            combined_norm = imp.normalize_text(f"{vendor} {raw_title}")
            if not combined_norm:
                continue
            offer_tokens = set(combined_norm.split())
            offer_compact = re.sub(r"[^a-z0-9а-я]+", "", combined_norm)
            offer_brand_slug = imp.canonical_brand_slug(vendor) if vendor else ""

            candidate_pids: set[str] = set()
            if offer_brand_slug and offer_brand_slug in targets_by_brand_token:
                candidate_pids.update(targets_by_brand_token[offer_brand_slug])
            for tok in offer_tokens:
                if tok in targets_by_brand_token:
                    candidate_pids.update(targets_by_brand_token[tok])

            if not candidate_pids:
                continue

            for pid in candidate_pids:
                t = targets_by_pid[pid]
                if picture == t["old_url"]:
                    continue
                if not t["core_tokens"]:
                    continue
                # Проверяем бренд
                brand_ok = (
                    (offer_brand_slug and offer_brand_slug == t["b_slug"])
                    or (t["b_slug"] and t["b_slug"] in offer_compact)
                    or (t["b_tokens"] and all(bt in offer_tokens for bt in t["b_tokens"]))
                )
                if not brand_ok:
                    continue
                # Проверяем все ключевые слова названия
                if not all(ct in offer_tokens for ct in t["core_tokens"]):
                    continue
                # Защита от путаницы фланкеров (например, обычный vs Intense/Elixir/Sport)
                offer_flankers = {w for w in offer_tokens if w in FLANKER_GUARD_WORDS}
                extra_flankers = offer_flankers - t["flankers"]
                missing_flankers = t["flankers"] - offer_flankers
                if extra_flankers or missing_flankers:
                    continue

                score = prio * 10 + 2
                prev = best_by_pid.get(pid)
                if prev is None or score > prev[2]:
                    best_by_pid[pid] = (picture, f"XML_MATCH:{store_name}", score)
                    matched_hits += 1

    except Exception as e:
        print(f"   ⚠️ [{store_name}] Ошибка чтения XML: {e}")

    return total_offers, with_pic, matched_hits


def find_images_in_feeds(broken_cards: list[tuple[dict, int, str]]) -> dict[str, tuple[str, str]]:
    """
    Скачивает 4 официальных XML-фида и ищет картинки напрямую для битых карточек.
    Приоритет качества фото: Золотое Яблоко > Рив Гош > Л'Этуаль > Randewoo.
    """
    priority = {"Золотое Яблоко": 4, "Рив Гош": 3, "Л'Этуаль": 2, "Randewoo": 1}
    key_to_pids, targets_by_pid, targets_by_brand_token = _prepare_broken_targets(broken_cards)
    best_by_pid: dict[str, tuple[str, str, int]] = {}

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
            try:
                total, with_pic, hits = scan_xml_file_for_targets(
                    xml_path,
                    store_name,
                    prio,
                    key_to_pids,
                    targets_by_pid,
                    targets_by_brand_token,
                    best_by_pid,
                )
            finally:
                try:
                    os.remove(xml_path)
                except Exception:
                    pass
            print(f"   📦 [{store_name}] просканировано офферов: {total} (с фото: {with_pic}) | совпадений: {hits}")

    return {pid: (u, src) for pid, (u, src, _) in best_by_pid.items()}


def main():
    parser = argparse.ArgumentParser(description="Поиск и автоматическая замена битых картинок (404/заглушек) в perfumes")
    parser.add_argument("--apply", action="store_true", help="Реально обновить perfumes.image_url в Supabase (без флага — dry-run)")
    parser.add_argument("--workers", type=int, default=24, help="Число потоков проверки HTTP (по умолчанию 24)")
    parser.add_argument("--out", type=str, default="broken_images_report.csv", help="Файл CSV-отчёта")
    args = parser.parse_args()

    mode_str = "APPLY (РЕАЛЬНОЕ ОБНОВЛЕНИЕ)" if args.apply else "DRY-RUN (ТОЛЬКО ОТЧЁТ)"
    print(f"🖼️ ЗАПУСК ПОЧИНКИ БИТЫХ КАРТИНОК SILLAGE v1.2 | Режим: {mode_str}")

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

    # 2. Сканируем ВСЕ офферы 4 официальных XML-фидов (включая Randewoo/Рив Гош/Л'Этуаль и не в наличии)
    print("\n📡 Сканируем все офферы 4 официальных XML-фидов...")
    feed_matches = find_images_in_feeds(broken_cards)
    print(f"   ✅ Найдено кандидатов в XML-фидах: {len(feed_matches)}/{len(broken_cards)}")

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
            if su.startswith("http") and su not in store_urls_by_pid[str(r["perfume_id"])]:
                store_urls_by_pid[str(r["perfume_id"])].append(su)

    # 3. Подбираем и проверяем живую замену для каждой битой карточки
    fixed_candidates: list[tuple[dict, str, str, str]] = []
    unfixed: list[tuple[dict, int, str]] = []

    for p, code, err in broken_cards:
        pid = str(p["id"])
        old_url = (p.get("image_url") or "").strip()

        new_url = ""
        source = ""

        # Источник 1: XML-фиды (все офферы, включая Randewoo / out-of-stock)
        if pid in feed_matches:
            cand_u, src_name = feed_matches[pid]
            if cand_u and cand_u != old_url:
                _, ok, _, _ = check_image_url(cand_u, timeout=8.0)
                if ok:
                    new_url = cand_u
                    source = src_name

        # Источник 2: JSON-LD / og:image с живых страниц магазинов из perfume_prices
        if not new_url:
            for su in store_urls_by_pid.get(pid, [])[:8]:
                img_u = fetch_image_from_store_page(su, timeout=8.0)
                if img_u and img_u != old_url:
                    _, ok, _, _ = check_image_url(img_u, timeout=8.0)
                    if ok:
                        new_url = img_u
                        source = "STORE_PAGE"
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
        w.writerow(["status", "perfume_id", "brand", "title", "old_url", "new_url", "source", "store_links_count"])
        for p, old_u, new_u, src in fixed_candidates:
            w.writerow(["FIXED_CANDIDATE", p["id"], p.get("brand"), p.get("title"), old_u, new_u, src, len(store_urls_by_pid.get(str(p["id"]), []))])
        for p, code, err in unfixed:
            w.writerow(["UNFIXED", p["id"], p.get("brand"), p.get("title"), p.get("image_url") or "", "", f"{code} {err}".strip(), len(store_urls_by_pid.get(str(p["id"]), []))])
    print(f"💾 Отчёт сохранён в {args.out}")

    if fixed_candidates:
        print("\n🔍 НАЙДЕННЫЕ ЗАМЕНЫ:")
        for idx, (p, _, new_u, src) in enumerate(fixed_candidates[:40], 1):
            print(f"   {idx}. {p.get('brand')} — {p.get('title')} [{src}] -> {new_u}")

    if unfixed:
        print(f"\n⚠️ ОСТАВШИЕСЯ БЕЗ ЗАМЕНЫ ({len(unfixed)}):")
        for idx, (p, code, err) in enumerate(unfixed, 1):
            links_cnt = len(store_urls_by_pid.get(str(p["id"]), []))
            print(f"   {idx}. {p.get('brand')} — {p.get('title')} | {code} {err} | ссылок магазинов: {links_cnt} | {p.get('image_url') or ''}")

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
