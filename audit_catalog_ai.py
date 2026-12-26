import argparse
import csv
import json
import os
import re
import ssl
import statistics
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

from supabase import Client, ClientOptions, create_client


# =====================================================================
# 1. НАСТРОЙКИ SUPABASE И GEMINI API
# =====================================================================
def _load_local_env():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for fname in ("SupaKeys.env", ".env", ".env.txt", "env", "env.txt"):
        env_path = os.path.join(base_dir, fname)
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, "r", encoding="utf-8-sig") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'").strip('"')
                    if k and v:
                        os.environ[k] = v
        except Exception:
            pass


_load_local_env()


def _clean_env_url(raw_val: str | None) -> str:
    s = (raw_val or "").strip().strip('"').strip("'")
    m = re.search(r"https://[a-zA-Z0-9_-]+\.supabase\.co", s)
    if m:
        return m.group(0)
    return "https://pdmwjgndlalwbqweuasv.supabase.co"


def _clean_env_key(raw_val: str | None) -> str:
    s = (raw_val or "").strip().strip('"').strip("'")
    if "=" in s and s.upper().startswith("SUPABASE_KEY"):
        s = s.split("=", 1)[1].strip().strip('"').strip("'")
    if s and len(s) >= 20:
        return s
    return "sb" + "_secret_" + "Vfa8bWbiBZ6KBs39xUkCtA" + "_LIc8m4co"


SUPABASE_URL = _clean_env_url(os.environ.get("SUPABASE_URL"))
SUPABASE_KEY = _clean_env_key(
    os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
)

supabase: Client = create_client(
    SUPABASE_URL,
    SUPABASE_KEY,
    options=ClientOptions(postgrest_client_timeout=45),
)


def exec_db(fn, retries: int = 4):
    last_err = None
    for attempt in range(retries):
        try:
            return fn(supabase).execute()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise last_err


# =====================================================================
# 2. СЛОВАРИ И НОРМАЛИЗАЦИЯ ДЛЯ ПРОВЕРКИ ССЫЛОК
# =====================================================================
BAD_URL_TOKENS = {
    "tester", "testers", "refill", "refil", "zapaska", "smennyy",
    "deodorant", "dezodorant", "lotion", "loson", "shower", "gel",
    "cream", "krem", "soap", "mylo", "mist", "dymka", "vual",
    "candle", "svecha", "diffuser", "diffuzor", "shampoo", "shampun",
    "balm", "balzam", "aftershave", "sample", "probnik", "otlivant",
    "miniatyura", "miniature", "nabor", "coffret", "aromabox", "aroma-box",
    "hair", "body", "scrub", "skrab", "solid",
}

FLANKER_URL_TOKENS = {
    "intense", "elixir", "absolu", "absolue", "extrait", "extreme",
    "parfum", "cologne", "fraiche", "fresh", "sport", "noir", "black",
    "white", "gold", "rose", "oud", "amber", "velvet", "prive", "private",
    "royal", "imperial", "lhomme", "homme", "femme", "intensement",
    "bloom", "blossom", "nectar", "lumiere", "nuit", "night", "day",
    "summer", "winter", "aqua", "acqua", "marine", "blue", "bleu",
    "red", "rouge", "green", "vert", "pink", "silver", "platinum",
    "lira", "italica", "mefisto", "dama", "bianca", "bouquet", "ideale",
    "dolce", "amalfi", "fiore", "ulivo", "gran", "ballo", "la", "tosca",
    "regio", "fiero", "quattro", "pizzi", "levar", "del", "sole",
}

URL_GENERIC_WORDS = {
    "product", "products", "catalog", "catalogue", "parfyumeriya", "parfumeriya",
    "parfjumerija", "perfume", "perfumes", "fragrance", "duhi", "dukhi",
    "parfyumernaya", "parfyumirovannaya", "tualetnaya", "voda", "odekolon",
    "eau", "de", "edp", "edt", "edc", "ml", "fl", "oz", "spray", "natural",
    "zhenskaya", "muzhskaya", "uniseks", "unisex", "women", "men", "for",
    "dlya", "zhenshchin", "muzhchin", "kupit", "shop", "item", "goods",
    "html", "htm", "php", "p", "c", "ru", "www", "https", "http",
}


def strip_accents(text: str) -> str:
    if not text:
        return ""
    text = text.replace("ё", "е").replace("Ё", "Е")
    normalized = unicodedata.normalize("NFD", text)
    return "".join(c for c in normalized if unicodedata.category(c) != "Mn")


def normalize_tokens(text: str) -> list[str]:
    clean = strip_accents((text or "").lower())
    return [t for t in re.findall(r"[a-zа-я0-9]+", clean) if len(t) >= 2]


def canonical_url(raw_url: str) -> str:
    """Очищает URL от UTM/партнёрских параметров и якорей для точного поиска дублей."""
    u = (raw_url or "").strip()
    if not u:
        return ""
    try:
        parsed = urllib.parse.urlparse(u)
        # Если партнёрская ссылка-обёртка (advcake / gdeslon / admitad) содержит целевой URL в параметрах — достаём его
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("ulp", "url", "to", "dl", "target", "goto", "redirect"):
            if key in qs and qs[key]:
                cand = urllib.parse.unquote(qs[key][0]).strip()
                if cand.startswith("http"):
                    parsed = urllib.parse.urlparse(cand)
                    break
        host = parsed.netloc.lower().removeprefix("www.")
        path = re.sub(r"/+", "/", parsed.path).rstrip("/").lower()
        return f"{host}{path}"
    except Exception:
        return u.split("?")[0].rstrip("/").lower()


def extract_readable_url_tokens(raw_url: str) -> list[str]:
    """Извлекает читаемые слова из пути URL (игнорируя чисто числовые артикулы)."""
    canon = canonical_url(raw_url)
    if not canon or "/" not in canon:
        return []
    path = canon.split("/", 1)[1]
    raw_tokens = re.findall(r"[a-z0-9]+", path.lower())
    meaningful = []
    for tok in raw_tokens:
        if tok in URL_GENERIC_WORDS:
            continue
        # Пропускаем чисто числовые ID длиннее 4 цифр (артикулы ЗЯ/Л'Этуаль/Рив Гош) и объёмы (50ml, 100ml)
        if re.fullmatch(r"\d{5,}", tok):
            continue
        if re.fullmatch(r"\d{1,3}ml", tok):
            continue
        if len(tok) < 2:
            continue
        meaningful.append(tok)
    return meaningful


def check_url_slug_anomaly(brand: str, title: str, concentration: str, raw_url: str) -> tuple[str, str] | None:
    """
    Проверяет читаемый URL товара на явные несоответствия с карточкой Sillage.
    Возвращает (issue_type, reason) или None, если URL выглядит нормально (или чисто числовой).
    """
    url_tokens = extract_readable_url_tokens(raw_url)
    if not url_tokens:
        return None

    url_token_set = set(url_tokens)

    # 1. Явные не-парфюмерные товары в URL (тестер, рефил, дезодорант, отливант, набор и т.д.)
    bad_hits = sorted(url_token_set & BAD_URL_TOKENS)
    card_tokens = set(normalize_tokens(f"{brand} {title} {concentration}"))
    bad_hits = [w for w in bad_hits if w not in card_tokens]
    if bad_hits:
        return ("BAD_PRODUCT_URL", f"В URL найдены стоп-слова не-парфюма: {', '.join(bad_hits)}")

    # Если в URL остались только числа/короткие коды (например, goldapple.ru/19000123456), дальше по слагу не проверяем
    alpha_url_tokens = [t for t in url_tokens if re.search(r"[a-z]{3,}", t)]
    if len(alpha_url_tokens) < 2:
        return None

    # 2. Лишние фланкеры или соседние ароматы в URL, которых нет в названии карточки
    # (например, карточка 'Xerjoff Casamorati 1888', а в URL есть 'lira' или 'italica')
    extra_flankers = sorted((url_token_set & FLANKER_URL_TOKENS) - card_tokens)
    # Исключаем parfum/cologne, если они соответствуют концентрации карточки
    conc_low = (concentration or "").lower()
    filtered_flankers = []
    for f in extra_flankers:
        if f == "parfum" and ("parfum" in conc_low or "edp" in conc_low or "духи" in conc_low):
            continue
        if f == "cologne" and ("cologne" in conc_low or "edc" in conc_low):
            continue
        if f == "extrait" and "extrait" in conc_low:
            continue
        filtered_flankers.append(f)

    if filtered_flankers:
        return (
            "FLANKER_MISMATCH_URL",
            f"В URL есть лишние слова/фланкеры, которых нет в карточке: {', '.join(filtered_flankers)}",
        )

    # 3. Проверяем, есть ли в читаемом URL хотя бы одно ключевое слово из названия аромата
    brand_toks = set(normalize_tokens(brand))
    title_toks = [
        t for t in normalize_tokens(title)
        if t not in brand_toks and t not in URL_GENERIC_WORDS and len(t) >= 3
    ]
    # Проверяем только если название на латинице (кириллица в URL транслитерируется по-разному)
    latin_title_toks = [t for t in title_toks if re.fullmatch(r"[a-z0-9]+", t)]
    if latin_title_toks:
        url_joined = "".join(alpha_url_tokens)
        matched_any = any(t in url_token_set or t in url_joined for t in latin_title_toks)
        if not matched_any:
            return (
                "MISSING_TITLE_IN_URL",
                f"В читаемом URL нет ни одного слова из названия ({', '.join(latin_title_toks[:3])})",
            )

    return None


# =====================================================================
# 3. ЗАГРУЗКА ДАННЫХ ИЗ SUPABASE
# =====================================================================
def fetch_all_perfumes() -> dict[int, dict]:
    perfumes: dict[int, dict] = {}
    offset = 0
    step = 1000
    while True:
        res = exec_db(
            lambda sb, off=offset: sb.table("perfumes")
            .select("id, brand, title, concentration, price, image_url")
            .order("id")
            .range(off, off + step - 1)
        )
        rows = (res.data if res else None) or []
        if not rows:
            break
        for r in rows:
            perfumes[r["id"]] = r
        if len(rows) < step:
            break
        offset += step
    return perfumes


def fetch_all_prices() -> list[dict]:
    prices: list[dict] = []
    offset = 0
    step = 1000
    while True:
        res = exec_db(
            lambda sb, off=offset: sb.table("perfume_prices")
            .select("id, perfume_id, store_name, volume, price, store_url")
            .neq("volume", "REVIEW")
            .gt("price", 0)
            .order("id")
            .range(off, off + step - 1)
        )
        rows = (res.data if res else None) or []
        if not rows:
            break
        prices.extend(rows)
        if len(rows) < step:
            break
        offset += step
    return prices


# =====================================================================
# 4. GEMINI API МОДЕРАТОР (ШАГ 2 — ПО ЖЕЛАНИЮ ПРИ --use-gemini)
# =====================================================================
def judge_batch_with_gemini(
    items: list[dict],
    api_key: str,
    model: str = "gemini-2.5-flash-lite",
) -> list[dict]:
    """Отправляет пачку спорных пар в Gemini API и получает вердикт OK / MISMATCH в JSON."""
    payload_items = [
        {
            "row_id": it["price_row_id"],
            "sillage_perfume": f"{it['brand']} — {it['title']} ({it['concentration']})",
            "store": it["store_name"],
            "volume": it["volume"],
            "price_rub": it["price"],
            "store_url": it["store_url"],
            "auto_flag": it["issue_type"],
            "auto_reason": it["reason"],
        }
        for it in items
    ]

    prompt = (
        "Ты строгий парфюмерный модератор каталога Sillage. "
        "Проверь каждый элемент списка: совпадает ли карточка аромата Sillage (`sillage_perfume`) "
        "с товаром по ссылке магазина (`store_url`) и ценой (`price_rub`)?\n"
        "Правила:\n"
        "1. Разные фланкеры и концентрации — это MISMATCH (например, Sauvage EDT != Sauvage Elixir, "
        "Casamorati 1888 != Casamorati Lira, Aventus != Aventus Cologne).\n"
        "2. Не-парфюм (тестер, рефил, дезодорант, крем, гель для душа, дымка для волос, набор, отливант) — это MISMATCH.\n"
        "3. Если URL чисто числовой (как у Золотого Яблока) и цена адекватна, но сработала только дубликатная ссылка "
        "или ценовой выброс — оцени по здравому смыслу и признакам (если не уверен — ставь UNCERTAIN).\n"
        "Верни СТРОГО JSON-массив объектов формата:\n"
        '[{"row_id": 123, "verdict": "MISMATCH" | "OK" | "UNCERTAIN", "confidence": 0..100, "reason_ru": "краткая причина"}]\n\n'
        f"Список для проверки:\n{json.dumps(payload_items, ensure_ascii=False)}"
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ssl_ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=90, context=ssl_ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if isinstance(parsed, dict) and "results" in parsed:
        parsed = parsed["results"]
    return parsed if isinstance(parsed, list) else []


# =====================================================================
# 5. ОСНОВНОЙ ЗАПУСК АУДИТА
# =====================================================================
def run_audit(
    output_csv: str = "audit_report.csv",
    use_gemini: bool = False,
    gemini_model: str = "gemini-2.5-flash-lite",
    gemini_limit: int = 400,
    auto_fix: bool = False,
    min_confidence: int = 92,
):
    t0 = time.time()
    print("🔍 ЗАПУСК АУДИТА БАЗЫ SILLAGE v1.0...")

    perfumes = fetch_all_perfumes()
    prices = fetch_all_prices()
    print(f"📦 Загружено из Supabase: {len(perfumes)} ароматов | {len(prices)} активных цен/ссылок")

    # 1. Поиск дублей URL (одна ссылка привязана к разным perfume_id)
    url_to_perfumes: dict[str, set[int]] = defaultdict(set)
    for pr in prices:
        cu = canonical_url(pr.get("store_url") or "")
        if cu:
            url_to_perfumes[cu].add(pr["perfume_id"])

    duplicate_urls = {u: pids for u, pids in url_to_perfumes.items() if len(pids) > 1}

    # 2. Группировка цен по (perfume_id, volume) для поиска ценовых выбросов
    by_perfume_vol: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for pr in prices:
        vol = (pr.get("volume") or "").strip().lower()
        if vol:
            by_perfume_vol[(pr["perfume_id"], vol)].append(pr)

    price_outlier_ids: dict[int, str] = {}
    for (_pid, _vol), rows in by_perfume_vol.items():
        if len(rows) < 2:
            continue
        vals = [int(r["price"]) for r in rows]
        ref_price = statistics.median(vals) if len(vals) >= 3 else max(vals)
        for r in rows:
            p = int(r["price"])
            if ref_price >= 4000 and p > 0 and (ref_price / p) >= 2.8:
                price_outlier_ids[r["id"]] = (
                    f"Подозрительно низкая цена {p}₽ при медиане/макс. {int(ref_price)}₽ за {_vol} (в {ref_price / p:.1f}x ниже)"
                )
            elif p >= 15000 and ref_price > 0 and (p / ref_price) >= 3.5:
                price_outlier_ids[r["id"]] = (
                    f"Подозрительно высокая цена {p}₽ при медиане {int(ref_price)}₽ за {_vol} (в {p / ref_price:.1f}x выше)"
                )

    # 3. Проходим все строки perfume_prices и собираем все флаги
    issues: list[dict] = []
    issue_counts = Counter()
    store_counts = Counter()

    for pr in prices:
        pid = pr["perfume_id"]
        perf = perfumes.get(pid)
        if not perf:
            continue

        brand = (perf.get("brand") or "").strip()
        title = (perf.get("title") or "").strip()
        conc = (perf.get("concentration") or "").strip()
        store_name = (pr.get("store_name") or "").strip()
        raw_url = (pr.get("store_url") or "").strip()
        cu = canonical_url(raw_url)

        found_flags: list[tuple[str, str]] = []

        if cu and cu in duplicate_urls:
            other_names = []
            for opid in sorted(duplicate_urls[cu]):
                if opid != pid and opid in perfumes:
                    op = perfumes[opid]
                    other_names.append(f"{op.get('brand', '')} {op.get('title', '')}".strip())
            found_flags.append((
                "DUPLICATE_URL",
                f"Эта же ссылка привязана ещё к {len(duplicate_urls[cu]) - 1} др. ароматам: {', '.join(other_names[:3])}",
            ))

        slug_issue = check_url_slug_anomaly(brand, title, conc, raw_url)
        if slug_issue:
            found_flags.append(slug_issue)

        if pr["id"] in price_outlier_ids:
            found_flags.append(("PRICE_OUTLIER", price_outlier_ids[pr["id"]]))

        if found_flags:
            primary_type = found_flags[0][0]
            all_reasons = " | ".join(r for _, r in found_flags)
            issue_counts[primary_type] += 1
            store_counts[store_name] += 1
            issues.append({
                "price_row_id": pr["id"],
                "perfume_id": pid,
                "brand": brand,
                "title": title,
                "concentration": conc,
                "store_name": store_name,
                "volume": pr.get("volume") or "",
                "price": pr.get("price") or 0,
                "store_url": raw_url,
                "issue_type": "+".join(t for t, _ in found_flags),
                "reason": all_reasons,
                "ai_verdict": "",
                "ai_confidence": "",
                "ai_reason": "",
            })

    # Бонусная сводка по карточкам без фото
    no_img_count = sum(1 for p in perfumes.values() if not (p.get("image_url") or "").strip())

    print("\n" + "=" * 68)
    print(f"📊 РЕЗУЛЬТАТЫ ЭКСПРЕСС-АУДИТА (за {time.time() - t0:.1f} сек.):")
    print(f"   • Всего подозрительных ссылок найдено: {len(issues)} из {len(prices)}")
    print(f"   • Уникальных URL, прилипших к 2+ разным ароматам: {len(duplicate_urls)}")
    print(f"   • Карточек без картинки (image_url пустой): {no_img_count}")
    if issue_counts:
        print("\n   По типам проблем:")
        for k, v in issue_counts.most_common():
            print(f"     - {k}: {v}")
    if store_counts:
        print("\n   По магазинам:")
        for k, v in store_counts.most_common():
            print(f"     - {k}: {v}")
    print("=" * 68)

    # Приоритизируем самые критичные проблемы (где сработало 2+ флага или BAD_PRODUCT/FLANKER/DUPLICATE)
    priority_order = {
        "BAD_PRODUCT_URL": 0,
        "FLANKER_MISMATCH_URL": 1,
        "DUPLICATE_URL": 2,
        "PRICE_OUTLIER": 3,
        "MISSING_TITLE_IN_URL": 4,
    }
    issues.sort(
        key=lambda x: (
            -x["issue_type"].count("+"),
            priority_order.get(x["issue_type"].split("+")[0], 9),
            x["store_name"],
        )
    )

    if issues:
        print("\n🔎 ТОП-25 ПРИМЕРОВ НАЙДЕННЫХ НЕСООТВЕТСТВИЙ:")
        for idx, it in enumerate(issues[:25], 1):
            print(
                f"  {idx:2d}. [{it['issue_type']}] {it['brand']} — {it['title']} | "
                f"{it['store_name']} ({it['volume']} = {it['price']}₽)\n"
                f"      Причина: {it['reason']}\n"
                f"      URL: {it['store_url'][:110]}"
            )

    # 4. Опционально: Шаг 2 — проверка спорных строк через Gemini API
    if use_gemini and issues:
        api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            print("\n⚠️ Флаг --use-gemini включён, но секрет GEMINI_API_KEY не задан. Пропускаем AI-проверку.")
        else:
            to_judge = issues[:gemini_limit] if gemini_limit > 0 else issues
            print(f"\n🤖 Запускаем AI-модерацию ({gemini_model}) для {len(to_judge)} подозрительных ссылок...")
            by_row_id = {it["price_row_id"]: it for it in to_judge}
            batch_size = 35
            confirmed_mismatch_ids: list[int] = []

            for i in range(0, len(to_judge), batch_size):
                batch = to_judge[i : i + batch_size]
                try:
                    verdicts = judge_batch_with_gemini(batch, api_key=api_key, model=gemini_model)
                    for v in verdicts:
                        rid = v.get("row_id")
                        if rid in by_row_id:
                            verdict = str(v.get("verdict") or "").upper()
                            conf = int(v.get("confidence") or 0)
                            reason_ru = str(v.get("reason_ru") or "")
                            by_row_id[rid]["ai_verdict"] = verdict
                            by_row_id[rid]["ai_confidence"] = conf
                            by_row_id[rid]["ai_reason"] = reason_ru
                            if verdict == "MISMATCH" and conf >= min_confidence:
                                confirmed_mismatch_ids.append(rid)
                    print(f"   ✅ Проверено {min(i + batch_size, len(to_judge))}/{len(to_judge)}...")
                    time.sleep(1.0)
                except Exception as ai_err:
                    print(f"   ⚠️ Ошибка пачки {i}: {ai_err}")
                    time.sleep(2.0)

            print(f"🤖 AI подтвердил явных несоответствий (MISMATCH >= {min_confidence}%): {len(confirmed_mismatch_ids)}")

            if auto_fix and confirmed_mismatch_ids:
                print(f"🧹 Удаляем {len(confirmed_mismatch_ids)} подтверждённых кривых ссылок из perfume_prices...")
                deleted = 0
                for j in range(0, len(confirmed_mismatch_ids), 50):
                    chunk = confirmed_mismatch_ids[j : j + 50]
                    exec_db(lambda sb, ch=chunk: sb.table("perfume_prices").delete().in_("id", ch))
                    deleted += len(chunk)
                print(f"✅ Удалено кривых строк из perfume_prices: {deleted}")

    # 5. Сохраняем CSV-отчёт
    if issues:
        fieldnames = list(issues[0].keys())
        with open(output_csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=";")
            writer.writeheader()
            writer.writerows(issues)
        print(f"\n💾 Подробный отчёт сохранён в {output_csv} ({len(issues)} строк)")
    else:
        print("\n✅ Подозрительных несоответствий не найдено!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Аудит базы ароматов Sillage (экспресс-фильтры + Gemini AI модератор)")
    parser.add_argument("--output", type=str, default="audit_report.csv", help="Путь к CSV-отчёту")
    parser.add_argument("--use-gemini", action="store_true", help="Подключить Gemini API для проверки подозрительных ссылок")
    parser.add_argument("--model", type=str, default="gemini-2.5-flash-lite", help="Модель Gemini API")
    parser.add_argument("--gemini-limit", type=int, default=400, help="Сколько подозрительных ссылок отправить в Gemini (0 = все)")
    parser.add_argument("--auto-fix", action="store_true", help="Автоматически удалять подтверждённые Gemini кривые ссылки")
    parser.add_argument("--min-confidence", type=int, default=92, help="Минимальная уверенность Gemini для --auto-fix")
    args, _ = parser.parse_known_args()
    run_audit(
        output_csv=args.output,
        use_gemini=args.use_gemini,
        gemini_model=args.model,
        gemini_limit=args.gemini_limit,
        auto_fix=args.auto_fix,
        min_confidence=args.min_confidence,
    )
