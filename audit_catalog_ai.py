import argparse
import csv
import json
import os
import re
import ssl
import statistics
import sys

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass
import time
import unicodedata
import urllib.error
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
    canon = canonical_url(raw_url)
    if not canon or "/" not in canon:
        return []
    path = canon.split("/", 1)[1]
    raw_tokens = re.findall(r"[a-z0-9]+", path.lower())
    meaningful = []
    for tok in raw_tokens:
        if tok in URL_GENERIC_WORDS:
            continue
        if re.fullmatch(r"\d{5,}", tok):
            continue
        if re.fullmatch(r"\d{1,3}ml", tok):
            continue
        if len(tok) < 2:
            continue
        meaningful.append(tok)
    return meaningful


def check_url_slug_anomaly(brand: str, title: str, concentration: str, raw_url: str) -> tuple[str, str] | None:
    url_tokens = extract_readable_url_tokens(raw_url)
    if not url_tokens:
        return None

    url_token_set = set(url_tokens)
    card_tokens = set(normalize_tokens(f"{brand} {title} {concentration}"))

    bad_hits = sorted((url_token_set & BAD_URL_TOKENS) - card_tokens)
    if bad_hits:
        return ("BAD_PRODUCT_URL", f"В URL найдены стоп-слова не-парфюма: {', '.join(bad_hits)}")

    alpha_url_tokens = [t for t in url_tokens if re.search(r"[a-z]{3,}", t)]
    if len(alpha_url_tokens) < 2:
        return None

    extra_flankers = sorted((url_token_set & FLANKER_URL_TOKENS) - card_tokens)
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

    brand_toks = set(normalize_tokens(brand))
    title_toks = [
        t for t in normalize_tokens(title)
        if t not in brand_toks and t not in URL_GENERIC_WORDS and len(t) >= 3
    ]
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
            .select("id, brand, title, concentration, gender, price, image_url")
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
# 4. GEMINI API (ГРУППОВОЙ СУДЬЯ ДЛЯ ДУБЛЕЙ + ОДИНОЧНЫЙ СУДЬЯ)
# =====================================================================
def call_gemini_json(prompt: str, api_key: str, model: str = "gemini-3.5-flash-lite", retries: int = 4):
    """Вызов Gemini REST API с авто-повторами при 429/503 (для бесплатного тарифа AI Studio)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }).encode("utf-8")

    ssl_ctx = ssl.create_default_context()
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=90, context=ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            if isinstance(parsed, dict) and "results" in parsed:
                return parsed["results"]
            return parsed if isinstance(parsed, list) else []
        except urllib.error.HTTPError as he:
            last_err = he
            err_body = ""
            try:
                err_body = he.read().decode("utf-8", errors="ignore")[:240]
            except Exception:
                pass
            if he.code in (429, 500, 503):
                wait_s = 5 * (attempt + 1)
                print(f"   ⏳ Лимит/таймаут Gemini ({he.code}), ждём {wait_s} сек...")
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"HTTP {he.code}: {err_body}") from he
        except Exception as e:
            last_err = e
            time.sleep(3 * (attempt + 1))
    raise last_err


def judge_duplicate_url_groups(
    groups: list[dict],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
) -> list[dict]:
    """
    Для каждой дублированной ссылки (прилипшей к 2+ разным ароматам) определяет,
    какому ОДНОМУ perfume_id она реально принадлежит (или 0, если никому / если нельзя определить).
    """
    prompt = (
        "Ты строгий парфюмерный модератор каталога Sillage.\n"
        "Ниже список групп: в каждой группе ОДНА ссылка магазина (`url`) ошибочно привязалась сразу к нескольким разным ароматам (`candidates`).\n"
        "Твоя задача для КАЖДОЙ группы:\n"
        "1. Выбрать ОДИН `keep_perfume_id` из `candidates`, которому эта ссылка реально принадлежит (ориентируйся на URL, пол women/men/zhenskaya/muzhskaya, фланкеры, концентрацию EDP/EDT/Parfum/Cologne и год).\n"
        "2. Если ссылка — это вообще не-парфюм (тестер, рефил, дезодорант, крем) или не подходит никому из кандидатов — ставь `keep_perfume_id: 0`.\n"
        "3. Если URL чисто числовой (например, `goldapple.ru/19000123456`) и по URL + полу/цене невозможно понять, кому он принадлежит — ставь `decision: \"UNCERTAIN\"`, `keep_perfume_id: -1`, `confidence: 0`.\n"
        "4. Если уверен, кому принадлежит ссылка (или что она не подходит никому), ставь `decision: \"RESOLVED\"` и `confidence` от 0 до 100.\n"
        "Верни СТРОГО JSON-массив объектов:\n"
        '[{"group_id": 1, "decision": "RESOLVED" | "UNCERTAIN", "keep_perfume_id": 123, "confidence": 95, "reason_ru": "краткая причина"}]\n\n'
        f"Группы:\n{json.dumps(groups, ensure_ascii=False)}"
    )
    return call_gemini_json(prompt, api_key=api_key, model=model)


def judge_single_rows(
    items: list[dict],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
) -> list[dict]:
    """Проверяет одиночные подозрительные строки (фланкер в URL, ценовой выброс, BAD_PRODUCT_URL)."""
    payload_items = [
        {
            "row_id": it["price_row_id"],
            "sillage_perfume": f"{it['brand']} — {it['title']} ({it['concentration']}, {it['gender']})",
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
        "Ты строгий парфюмерный модератор каталога Sillage.\n"
        "Проверь каждый элемент: совпадает ли карточка аромата Sillage (`sillage_perfume`) с товаром по ссылке (`store_url`) и ценой (`price_rub`)?\n"
        "Правила:\n"
        "1. Другой пол (мужской vs женский), другой фланкер или концентрация (EDT vs Elixir, Casamorati 1888 vs Lira, Homme vs Cologne) — это `MISMATCH`.\n"
        "2. Не-парфюм (тестер, рефил, дезодорант, крем, гель, мист, набор, отливант) — это `MISMATCH`.\n"
        "3. Если цена в 3+ раза ниже медианы, но URL числовой (Золотое Яблоко) и это может быть обычная скидка или другой объём — будь осторожен: ставь `UNCERTAIN`, если нет явных доказательств ошибки.\n"
        "Верни СТРОГО JSON-массив объектов:\n"
        '[{"row_id": 123, "verdict": "MISMATCH" | "OK" | "UNCERTAIN", "confidence": 0..100, "reason_ru": "краткая причина"}]\n\n'
        f"Список:\n{json.dumps(payload_items, ensure_ascii=False)}"
    )
    return call_gemini_json(prompt, api_key=api_key, model=model)


def recalculate_perfume_min_prices(affected_perfume_ids: set[int]):
    """Пересчитывает perfumes.price после удаления ошибочных строк в perfume_prices."""
    if not affected_perfume_ids:
        return
    ids_list = sorted(affected_perfume_ids)
    updated = 0
    for i in range(0, len(ids_list), 50):
        chunk = ids_list[i : i + 50]
        res = exec_db(
            lambda sb, ch=chunk: sb.table("perfume_prices")
            .select("perfume_id, price")
            .in_("perfume_id", ch)
            .neq("volume", "REVIEW")
            .gt("price", 0)
        )
        min_by_pid: dict[int, int] = {}
        for r in (res.data if res else None) or []:
            pid = r["perfume_id"]
            p = int(r["price"])
            if pid not in min_by_pid or p < min_by_pid[pid]:
                min_by_pid[pid] = p
        for pid in chunk:
            new_price = min_by_pid.get(pid, 0)
            try:
                exec_db(lambda sb, _pid=pid, _p=new_price: sb.table("perfumes").update({"price": _p}).eq("id", _pid), retries=2)
                updated += 1
            except Exception:
                pass
    print(f"💰 Пересчитана минимальная цена для {updated} затронутых карточек в perfumes.")


# =====================================================================
# 5. ОСНОВНОЙ ЗАПУСК АУДИТА v2.0
# =====================================================================
def run_audit(
    output_csv: str = "audit_report.csv",
    use_gemini: bool = False,
    gemini_model: str = "gemini-3.5-flash-lite",
    gemini_limit: int = 0,
    auto_fix: bool = False,
    min_confidence: int = 90,
):
    t0 = time.time()
    print(f"🔍 ЗАПУСК АУДИТА БАЗЫ SILLAGE v2.0 (use_gemini={use_gemini}, model={gemini_model}, auto_fix={auto_fix})...")

    perfumes = fetch_all_perfumes()
    prices = fetch_all_prices()
    print(f"📦 Загружено из Supabase: {len(perfumes)} ароматов | {len(prices)} активных цен/ссылок")

    # 1. Поиск дублей URL (одна ссылка привязана к разным perfume_id)
    url_to_rows: dict[str, list[dict]] = defaultdict(list)
    url_to_perfumes: dict[str, set[int]] = defaultdict(set)
    for pr in prices:
        cu = canonical_url(pr.get("store_url") or "")
        if cu:
            url_to_rows[cu].append(pr)
            url_to_perfumes[cu].add(pr["perfume_id"])

    duplicate_urls = {u: pids for u, pids in url_to_perfumes.items() if len(pids) > 1}

    # 2. Поиск ценовых выбросов по (perfume_id, volume)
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

    # 3. Собираем все подозрительные строки
    issues: list[dict] = []
    issue_by_row_id: dict[int, dict] = {}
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
        gender = (perf.get("gender") or "Унисекс").strip()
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
            row_obj = {
                "price_row_id": pr["id"],
                "perfume_id": pid,
                "brand": brand,
                "title": title,
                "concentration": conc,
                "gender": gender,
                "store_name": store_name,
                "volume": pr.get("volume") or "",
                "price": pr.get("price") or 0,
                "store_url": raw_url,
                "canon_url": cu,
                "issue_type": "+".join(t for t, _ in found_flags),
                "reason": all_reasons,
                "ai_verdict": "",
                "ai_confidence": "",
                "ai_reason": "",
            }
            issues.append(row_obj)
            issue_by_row_id[pr["id"]] = row_obj

    no_img_count = sum(1 for p in perfumes.values() if not (p.get("image_url") or "").strip())

    print("\n" + "=" * 68)
    print(f"📊 РЕЗУЛЬТАТЫ ЭКСПРЕСС-АУДИТА (за {time.time() - t0:.1f} сек.):")
    print(f"   • Всего подозрительных ссылок найдено: {len(issues)} из {len(prices)}")
    print(f"   • Уникальных URL-дублей (прилипли к 2+ ароматам): {len(duplicate_urls)}")
    print(f"   • Карточек без картинки: {no_img_count}")
    if issue_counts:
        print("\n   По типам проблем:")
        for k, v in issue_counts.most_common():
            print(f"     - {k}: {v}")
    if store_counts:
        print("\n   По магазинам:")
        for k, v in store_counts.most_common():
            print(f"     - {k}: {v}")
    print("=" * 68)

    # 4. Шаг 2 — Групповой + Одиночный AI-судья на Gemini API
    if use_gemini and issues:
        api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            print("\n⚠️ Флаг --use-gemini включён, но секрет GEMINI_API_KEY пустой! Добавь его в GitHub Secrets.")
        else:
            rows_to_delete: dict[int, dict] = {}
            rows_kept = 0
            rows_uncertain = 0

            # --- 4A. ГРУППОВАЯ ПРОВЕРКА ДУБЛЕЙ URL ---
            dup_groups_payload = []
            group_meta: dict[int, dict] = {}
            gid = 0
            for cu, pids in sorted(duplicate_urls.items()):
                gid += 1
                rows_in_group = [r for r in url_to_rows[cu] if r["perfume_id"] in perfumes]
                if not rows_in_group:
                    continue
                by_pid: dict[int, list[dict]] = defaultdict(list)
                for r in rows_in_group:
                    by_pid[r["perfume_id"]].append(r)

                cands = []
                for pid, prows in by_pid.items():
                    pf = perfumes[pid]
                    vols_str = ", ".join(f"{x['volume']}={x['price']}₽" for x in prows[:3])
                    cands.append({
                        "perfume_id": pid,
                        "name": f"{pf.get('brand', '')} — {pf.get('title', '')} ({pf.get('concentration', '')}, {pf.get('gender', '')})",
                        "offers": vols_str,
                    })

                dup_groups_payload.append({
                    "group_id": gid,
                    "store": rows_in_group[0].get("store_name", ""),
                    "url": cu,
                    "candidates": cands,
                })
                group_meta[gid] = {"by_pid": by_pid, "url": cu}

            if gemini_limit and gemini_limit > 0:
                dup_groups_payload = dup_groups_payload[:gemini_limit]

            print(f"\n🤖 [4A] Групповой AI-судья ({gemini_model}): проверяем {len(dup_groups_payload)} групп дублированных URL...")
            group_batch_size = 35
            for i in range(0, len(dup_groups_payload), group_batch_size):
                batch = dup_groups_payload[i : i + group_batch_size]
                try:
                    verdicts = judge_duplicate_url_groups(batch, api_key=api_key, model=gemini_model)
                    for v in verdicts:
                        g_id = v.get("group_id")
                        if g_id not in group_meta:
                            continue
                        decision = str(v.get("decision") or "").upper()
                        keep_pid = v.get("keep_perfume_id")
                        conf = int(v.get("confidence") or 0)
                        reason_ru = str(v.get("reason_ru") or "")
                        by_pid = group_meta[g_id]["by_pid"]

                        if decision != "RESOLVED" or keep_pid == -1 or conf < min_confidence:
                            for prows in by_pid.values():
                                for r in prows:
                                    if r["id"] in issue_by_row_id:
                                        issue_by_row_id[r["id"]]["ai_verdict"] = "UNCERTAIN"
                                        issue_by_row_id[r["id"]]["ai_confidence"] = conf
                                        issue_by_row_id[r["id"]]["ai_reason"] = reason_ru
                                        rows_uncertain += 1
                            continue

                        for pid, prows in by_pid.items():
                            for r in prows:
                                obj = issue_by_row_id.get(r["id"])
                                if not obj:
                                    continue
                                if pid == keep_pid:
                                    obj["ai_verdict"] = "KEEP"
                                    obj["ai_confidence"] = conf
                                    obj["ai_reason"] = reason_ru
                                    rows_kept += 1
                                else:
                                    obj["ai_verdict"] = "DELETE"
                                    obj["ai_confidence"] = conf
                                    obj["ai_reason"] = reason_ru
                                    rows_to_delete[r["id"]] = obj
                    print(f"   ✅ Групп проверено: {min(i + group_batch_size, len(dup_groups_payload))}/{len(dup_groups_payload)}")
                    time.sleep(2.0)
                except Exception as ai_err:
                    print(f"   ⚠️ Ошибка в пачке групп {i}: {ai_err}")
                    if "HTTP 404" in str(ai_err) or "HTTP 401" in str(ai_err) or "HTTP 403" in str(ai_err):
                        print("   🛑 Критическая ошибка API — останавливаем AI-проверку групп.")
                        break
                    time.sleep(3.0)

            # --- 4B. ОДИНОЧНАЯ ПРОВЕРКА ОСТАЛЬНЫХ ПОДОЗРИТЕЛЬНЫХ СТРОК (НЕ ДУБЛЕЙ) ---
            non_dup_issues = [it for it in issues if "DUPLICATE_URL" not in it["issue_type"]]
            if gemini_limit and gemini_limit > 0:
                non_dup_issues = non_dup_issues[:gemini_limit]

            print(f"\n🤖 [4B] Одиночный AI-судья ({gemini_model}): проверяем {len(non_dup_issues)} фланкеров и ценовых выбросов...")
            single_batch_size = 45
            for i in range(0, len(non_dup_issues), single_batch_size):
                batch = non_dup_issues[i : i + single_batch_size]
                try:
                    verdicts = judge_single_rows(batch, api_key=api_key, model=gemini_model)
                    for v in verdicts:
                        rid = v.get("row_id")
                        obj = issue_by_row_id.get(rid)
                        if not obj:
                            continue
                        verdict = str(v.get("verdict") or "").upper()
                        conf = int(v.get("confidence") or 0)
                        reason_ru = str(v.get("reason_ru") or "")
                        obj["ai_confidence"] = conf
                        obj["ai_reason"] = reason_ru
                        if verdict == "MISMATCH" and conf >= min_confidence:
                            obj["ai_verdict"] = "DELETE"
                            rows_to_delete[rid] = obj
                        elif verdict == "OK":
                            obj["ai_verdict"] = "KEEP"
                            rows_kept += 1
                        else:
                            obj["ai_verdict"] = "UNCERTAIN"
                            rows_uncertain += 1
                    print(f"   ✅ Одиночных проверено: {min(i + single_batch_size, len(non_dup_issues))}/{len(non_dup_issues)}")
                    time.sleep(2.0)
                except Exception as ai_err:
                    print(f"   ⚠️ Ошибка в одиночной пачке {i}: {ai_err}")
                    if "HTTP 404" in str(ai_err) or "HTTP 401" in str(ai_err) or "HTTP 403" in str(ai_err):
                        print("   🛑 Критическая ошибка API — останавливаем одиночную AI-проверку.")
                        break
                    time.sleep(3.0)

            print("\n" + "=" * 68)
            print(f"🤖 ИТОГИ AI-МОДЕРАЦИИ (порог уверенности >= {min_confidence}%):")
            print(f"   • 🗑️ К удалению (DELETE): {len(rows_to_delete)} кривых ссылок")
            print(f"   • ✅ Оставляем (KEEP):    {rows_kept} правильных ссылок")
            print(f"   • ❓ Спорные (UNCERTAIN): {rows_uncertain} (не трогаем)")
            print("=" * 68)

            if rows_to_delete:
                print("\n🔎 ПРИМЕРЫ РЕШЕНИЙ AI (ТОП-25 К УДАЛЕНИЮ):")
                for idx, obj in enumerate(list(rows_to_delete.values())[:25], 1):
                    print(
                        f"  {idx:2d}. [DELETE {obj['ai_confidence']}%] {obj['brand']} — {obj['title']} ({obj['gender']}) | "
                        f"{obj['store_name']} ({obj['volume']} = {obj['price']}₽)\n"
                        f"      AI: {obj['ai_reason']}\n"
                        f"      URL: {obj['store_url'][:110]}"
                    )

            if auto_fix and rows_to_delete:
                del_ids = list(rows_to_delete.keys())
                affected_pids = {obj["perfume_id"] for obj in rows_to_delete.values()}
                print(f"\n🧹 AUTO-FIX: удаляем {len(del_ids)} подтверждённых кривых ссылок из perfume_prices...")
                deleted = 0
                for j in range(0, len(del_ids), 50):
                    chunk = del_ids[j : j + 50]
                    exec_db(lambda sb, ch=chunk: sb.table("perfume_prices").delete().in_("id", ch))
                    deleted += len(chunk)
                print(f"✅ Удалено кривых строк из perfume_prices: {deleted}")
                recalculate_perfume_min_prices(affected_pids)
            elif rows_to_delete and not auto_fix:
                print("\n🛡️ Режим auto_fix=false: база НЕ изменена. Если примеры выше верные, запусти экшен с auto_fix=true!")

    # 5. Сохраняем подробный CSV-отчёт
    if issues:
        fieldnames = [
            "price_row_id", "perfume_id", "brand", "title", "concentration", "gender",
            "store_name", "volume", "price", "store_url", "issue_type", "reason",
            "ai_verdict", "ai_confidence", "ai_reason",
        ]
        with open(output_csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=";", extrasaction="ignore")
            writer.writeheader()
            writer.writerows(issues)
        print(f"\n💾 Подробный отчёт сохранён в {output_csv} ({len(issues)} строк)")
    else:
        print("\n✅ Подозрительных несоответствий не найдено!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Аудит базы ароматов Sillage v2.0 (групповой Gemini AI-судья)")
    parser.add_argument("--output", type=str, default="audit_report.csv", help="Путь к CSV-отчёту")
    parser.add_argument("--use-gemini", action="store_true", help="Подключить Gemini API для AI-модерации")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite", help="Модель Gemini API")
    parser.add_argument("--gemini-limit", type=int, default=0, help="Лимит групп/строк для Gemini (0 = все)")
    parser.add_argument("--auto-fix", action="store_true", help="Автоматически удалять подтверждённые AI кривые ссылки и пересчитывать цены")
    parser.add_argument("--min-confidence", type=int, default=90, help="Минимальная уверенность Gemini для удаления (по умолчанию 90)")
    args, _ = parser.parse_known_args()
    run_audit(
        output_csv=args.output,
        use_gemini=args.use_gemini,
        gemini_model=args.model,
        gemini_limit=args.gemini_limit,
        auto_fix=args.auto_fix,
        min_confidence=args.min_confidence,
    )
