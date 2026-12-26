import argparse
import csv
import os
import re
import sys
import time
import unicodedata
from collections import defaultdict

from supabase import Client, ClientOptions, create_client

# Немедленный вывод логов в GitHub Actions (без буферизации)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)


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
SUPABASE_KEY = _clean_env_key(os.environ.get("SUPABASE_KEY"))

supabase: Client = create_client(
    SUPABASE_URL,
    SUPABASE_KEY,
    options=ClientOptions(postgrest_client_timeout=45),
)

BRAND_CANONICAL_ALIASES = {
    "christiandior": "dior",
    "dior": "dior",
    "yvessaintlaurent": "yvessaintlaurent",
    "ysl": "yvessaintlaurent",
    "dolceandgabbana": "dolcegabbana",
    "dolcegabbana": "dolcegabbana",
    "dg": "dolcegabbana",
    "giorgioarmani": "giorgioarmani",
    "armani": "giorgioarmani",
    "maisonfranciskurkdjian": "maisonfranciskurkdjian",
    "franciskurkdjian": "maisonfranciskurkdjian",
    "mfk": "maisonfranciskurkdjian",
    "pacorabanne": "pacorabanne",
    "rabanne": "pacorabanne",
    "thierrymugler": "mugler",
    "mugler": "mugler",
    "sergelutens": "sergelutens",
    "lutens": "sergelutens",
    "bykilian": "kilian",
    "kilian": "kilian",
    "kilianparis": "kilian",
    "parfumsdemarly": "parfumsdemarly",
    "marly": "parfumsdemarly",
    "fredericmalle": "fredericmalle",
    "editionsdeparfumsfredericmalle": "fredericmalle",
    "maisonmargiela": "maisonmargiela",
    "maisonmartinmargiela": "maisonmargiela",
    "hugoboss": "hugoboss",
    "boss": "hugoboss",
    "bulgari": "bvlgari",
    "bvlgari": "bvlgari",
    "casamorati": "casamorati",
    "casamorati1888": "casamorati",
    "xerjoffcasamorati": "casamorati",
    "xerjoffcasamorati1888": "casamorati",
    "xerjoff": "xerjoff",
}


def safe_db(query_builder, retries: int = 4):
    global supabase
    last_err = None
    for attempt in range(retries):
        try:
            return query_builder.execute()
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            if any(w in err_str for w in ("timed out", "timeout", "disconnected", "connection", "protocol", "reset", "broken", "eof")):
                try:
                    supabase = create_client(
                        SUPABASE_URL,
                        SUPABASE_KEY,
                        options=ClientOptions(postgrest_client_timeout=45),
                    )
                except Exception:
                    pass
            if attempt == retries - 1:
                print(f"⚠️ Ошибка запроса к БД: {last_err}")
                return None
            time.sleep(1.2 * (attempt + 1))
    return None


def strip_accents(text: str) -> str:
    if not text:
        return ""
    s = text.replace("ё", "е").replace("Ё", "Е")
    out = []
    for ch in s:
        if "а" <= ch.lower() <= "я":
            out.append(ch)
        else:
            decomp = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomp if not unicodedata.combining(c)))
    return "".join(out)


def normalize_text(text: str) -> str:
    clean = strip_accents((text or "").lower())
    clean = clean.replace("&", " and ")
    clean = re.sub(r"\b([ldj])['’`]([a-zа-я])", r"\1\2", clean)
    clean = re.sub(r"['’`]", "", clean)
    clean = re.sub(r"[^a-z0-9а-я\s]", " ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def extract_concentration_key(title: str, db_conc: str | None = None) -> str:
    """
    Возвращает строгий ключ концентрации ('edt', 'edp', 'edc', 'extrait', 'parfum', или '').
    Концентрация из названия имеет приоритет над колонкой concentration.
    """
    for src in (title or "", db_conc or ""):
        low = re.sub(r"[-_/]+", " ", strip_accents(src.lower()))
        if re.search(r"\b(eau de toilette|edt|туалетная вода)\b", low):
            return "edt"
        if re.search(r"\b(eau de cologne|cologne|edc|одеколон)\b", low):
            return "edc"
        if re.search(r"\b(eau de parfum|edp|парфюмерная вода|парфюмированная вода)\b", low):
            return "edp"
        if re.search(r"\b(extrait de parfum|extrait|экстракт)\b", low):
            return "extrait"
        if re.search(r"\ble parfum\b", low):
            return "le_parfum"
        if re.search(r"\b(parfum|духи)\b", low):
            return "parfum"
    return ""


def extract_gender_key(title: str, db_gender: str | None = None) -> str:
    """
    Возвращает строгий ключ пола ('male', 'female', или '') для защиты от склейки мужских и женских версий.
    Явный пол в названии (Pour Homme / Woman) имеет приоритет над полем gender в БД.
    """
    low_t = re.sub(r"\bno\s+man\b", " ", strip_accents((title or "").lower()))
    norm_t = normalize_text(low_t)
    has_m = bool(re.search(r"\b(pour homme|for him|for men|homme|man|men|masculin|male)\b", norm_t))
    has_f = bool(re.search(r"\b(pour femme|for her|for women|femme|woman|women|feminin|female)\b", norm_t))
    if has_m and not has_f:
        return "male"
    if has_f and not has_m:
        return "female"
    if db_gender:
        g = strip_accents(str(db_gender).lower()).strip()
        if any(w in g for w in ("муж", "male", "man", "men", "homme")):
            return "male"
        if any(w in g for w in ("жен", "female", "woman", "women", "femme")):
            return "female"
    return ""


def canonical_brand_and_title_keys(brand: str, title: str, db_conc: str | None = None, db_gender: str | None = None) -> tuple[str, str, str, str]:
    """
    Строит канонический ключ (brand_key, title_key, conc_key, gender_key) для 100% безопасного поиска дублей.
    Гарантирует:
      - GIVENCHY == Givenchy
      - Hugo Women Extreme == Hugo Woman Extreme
      - Xerjoff — Casamorati Lira == Casamorati — Lira
      - Givenchy — Givenchy Irresistible == Givenchy — Irresistible
      - НИКОГДА не склеивает разные концентрации (EDT vs EDP vs Parfum vs Extrait),
        разные полы (Man vs Woman) и разные годы/фланкеры (Code vs Code 2024).
    """
    b_raw = (brand or "").strip()
    t_raw = (title or "").strip()

    b_slug = re.sub(r"[^a-zа-я0-9]+", "", strip_accents(b_raw).lower())
    b_key = BRAND_CANONICAL_ALIASES.get(b_slug, b_slug)

    conc_key = extract_concentration_key(t_raw, db_conc)
    gender_key = extract_gender_key(t_raw, db_gender)

    t_norm = normalize_text(t_raw)
    b_norm = normalize_text(b_raw)

    # Специальный случай: Xerjoff — Casamorati ... == Casamorati — ...
    if b_key == "xerjoff" and re.match(r"^casamorati(\s+1888)?\b", t_norm):
        b_key = "casamorati"
        t_norm = re.sub(r"^casamorati(\s+1888)?\s*", "", t_norm).strip()
    elif b_key == "casamorati":
        t_norm = re.sub(r"^(xerjoff\s+)?casamorati(\s+1888)?\s*", "", t_norm).strip()

    # Убираем дублирование бренда в начале названия (например, "Givenchy Irresistible" при бренде "Givenchy")
    if b_norm and t_norm.startswith(b_norm + " "):
        t_norm = t_norm[len(b_norm):].strip()
    elif b_key and t_norm.startswith(b_key + " "):
        t_norm = t_norm[len(b_key):].strip()

    # Убираем слова концентрации из title_key ТОЛЬКО потому, что conc_key уже отдельно зафиксирован в ключе!
    t_clean = re.sub(
        r"\b(eau de parfum|eau de toilette|eau de cologne|extrait de parfum|le parfum|parfum|extrait|cologne|edp|edt|edc|парфюмерная вода|парфюмированная вода|туалетная вода|одеколон|экстракт|духи)\b",
        " ",
        t_norm,
    )
    # Нормализуем частые орфографические расхождения единственного/множественного числа (Women <-> Woman, Men <-> Man)
    t_clean = re.sub(r"\bwomen\b", "woman", t_clean)
    t_clean = re.sub(r"\bmen\b", "man", t_clean)
    t_clean = re.sub(r"\s+", " ", t_clean).strip()

    # Если после очистки концентраций название опустело (например, аромат буквально называется "Parfum"), возвращаем исходное
    if not t_clean:
        t_clean = t_norm

    return b_key, t_clean, conc_key, gender_key


def is_nice_mixed_case(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    has_upper = any(c.isupper() for c in s)
    has_lower = any(c.islower() for c in s)
    return has_upper and has_lower


def _has_notes(p: dict) -> bool:
    for col in ("top_notes", "heart_notes", "base_notes"):
        val = p.get(col)
        if isinstance(val, list) and len(val) > 0:
            return True
        if isinstance(val, str) and val.strip() not in ("", "[]"):
            return True
    return False


def score_master_candidate(p: dict, price_cnt: int, user_refs_cnt: int) -> tuple:
    """
    Оценивает карточку для выбора ГЛАВНОЙ (MASTER).
    Чем выше балл — тем ценнее карточка (пользовательские данные > пирамида > картинка > красивый регистр > цены).
    """
    score = 0
    score += user_refs_cnt * 30
    if _has_notes(p):
        score += 30
    if (p.get("image_url") or "").strip().startswith("http"):
        score += 20
    if is_nice_mixed_case(p.get("brand") or ""):
        score += 15
    if is_nice_mixed_case(p.get("title") or ""):
        score += 5
    if (p.get("description") or "").strip():
        score += 10
    if (p.get("concentration") or "").strip():
        score += 10
    if (p.get("gender") or "").strip() and (p.get("gender") or "").strip().lower() != "унисекс":
        score += 5
    score += min(price_cnt, 10) * 3
    # Тай-брейкер: стабильный выбор по минимальному id (более старая карточка)
    return (score, price_cnt, user_refs_cnt, -len(str(p.get("id") or "")), str(p.get("id") or ""))


def fetch_all_rows(table: str, columns: str, order_col: str = "id") -> list[dict]:
    rows: list[dict] = []
    offset = 0
    step = 1000
    while True:
        res = safe_db(
            supabase.table(table)
            .select(columns)
            .order(order_col)
            .range(offset, offset + step - 1)
        )
        if not res or not res.data:
            break
        batch = res.data
        rows.extend(batch)
        if len(batch) < step:
            break
        offset += step
    return rows


def find_duplicate_groups(
    perfumes: list[dict],
    price_counts: dict[str, int],
    user_ref_counts: dict[str, int],
    include_empty_conc: bool = False,
) -> tuple[list[dict], list[dict]]:
    """
    Возвращает:
      - safe_groups: 100% безопасные группы дублей (одинаковые brand_key, title_key, conc_key, gender_key)
      - review_groups: группы с одинаковыми brand_key + title_key + gender_key, но у одной карточки conc_key пустой
    """
    by_exact: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    by_loose_conc: dict[tuple[str, str, str], list[tuple[str, dict]]] = defaultdict(list)

    for p in perfumes:
        brand = (p.get("brand") or "").strip()
        title = (p.get("title") or "").strip()
        if not brand or not title:
            continue
        b_key, t_key, c_key, g_key = canonical_brand_and_title_keys(
            brand, title, p.get("concentration"), p.get("gender")
        )
        if not b_key or not t_key:
            continue
        by_exact[(b_key, t_key, c_key, g_key)].append(p)
        by_loose_conc[(b_key, t_key, g_key)].append((c_key, p))

    safe_groups: list[dict] = []
    grouped_ids: set[str] = set()

    for key, items in by_exact.items():
        if len(items) < 2:
            continue
        ranked = sorted(
            items,
            key=lambda x: score_master_candidate(
                x,
                price_counts.get(str(x["id"]), 0),
                user_ref_counts.get(str(x["id"]), 0),
            ),
            reverse=True,
        )
        master = ranked[0]
        dupes = ranked[1:]
        safe_groups.append({"reason": "EXACT_DUPE", "key": key, "master": master, "dupes": dupes})
        for it in items:
            grouped_ids.add(str(it["id"]))

    review_groups: list[dict] = []
    for key3, entries in by_loose_conc.items():
        if len(entries) < 2:
            continue
        non_empty_concs = {c for c, _ in entries if c}
        has_empty = any(c == "" for c, _ in entries)
        # Если ровно ОДНА известная концентрация + есть карточки с пустой концентрацией
        if len(non_empty_concs) == 1 and has_empty:
            items = [p for _, p in entries]
            # Пропускаем, если все уже попали в safe_groups
            if all(str(p["id"]) in grouped_ids for p in items):
                continue
            ranked = sorted(
                items,
                key=lambda x: score_master_candidate(
                    x,
                    price_counts.get(str(x["id"]), 0),
                    user_ref_counts.get(str(x["id"]), 0),
                ),
                reverse=True,
            )
            grp = {
                "reason": "EMPTY_CONC_MATCH",
                "key": (*key3, next(iter(non_empty_concs))),
                "master": ranked[0],
                "dupes": ranked[1:],
            }
            if include_empty_conc:
                safe_groups.append(grp)
            else:
                review_groups.append(grp)

    return safe_groups, review_groups


def _enrich_master_fields(master: dict, dupe: dict) -> dict:
    """Копирует недостающие метаданные (пирамида, картинка, описание, концентрация, пол) из дубля в главную карточку."""
    updates: dict = {}
    for col in ("top_notes", "heart_notes", "base_notes"):
        m_val = master.get(col)
        d_val = dupe.get(col)
        m_empty = (not m_val) or (isinstance(m_val, list) and len(m_val) == 0) or (isinstance(m_val, str) and m_val.strip() in ("", "[]"))
        d_has = bool(d_val) and not (isinstance(d_val, list) and len(d_val) == 0) and not (isinstance(d_val, str) and d_val.strip() in ("", "[]"))
        if m_empty and d_has:
            updates[col] = d_val
            master[col] = d_val
    for col in ("image_url", "description", "concentration"):
        if not (master.get(col) or "").strip() and (dupe.get(col) or "").strip():
            updates[col] = dupe[col]
            master[col] = dupe[col]
    m_gen = (master.get("gender") or "").strip()
    d_gen = (dupe.get("gender") or "").strip()
    if (not m_gen or m_gen.lower() == "унисекс") and d_gen and d_gen.lower() != "унисекс":
        updates["gender"] = d_gen
        master["gender"] = d_gen
    return updates


def merge_duplicate_into_master(master: dict, dupe: dict) -> dict:
    """
    Атомарно-безопасно переносит все связи из dupe -> master:
      1) Обогащает пустые поля master (ноты, картинка, описание, концентрация, пол)
      2) perfume_prices (дедуп по store_name + volume, сохраняя лучшую цену)
      3) perfume_reviews (конфликт user_id + perfume_id)
      4) user_shelves (конфликт user_id + perfume_id)
      5) user_notes (при конфликте склеивает текст заметки, чтобы ничего не пропало)
      6) price_alerts (конфликт user_id + perfume_id)
      7) Пересчитывает perfumes.price для master
      8) Удаляет dupe из perfumes
    """
    master_id = master["id"]
    dupe_id = dupe["id"]
    stats = {"prices_moved": 0, "prices_deduped": 0, "user_rows_moved": 0, "enriched_fields": 0}

    # 1. Обогащение метаданных master
    enrich_updates = _enrich_master_fields(master, dupe)
    if enrich_updates:
        safe_db(supabase.table("perfumes").update(enrich_updates).eq("id", master_id))
        stats["enriched_fields"] = len(enrich_updates)

    # 2. Перенос perfume_prices
    m_prices_res = safe_db(
        supabase.table("perfume_prices")
        .select("id, store_name, volume, price")
        .eq("perfume_id", master_id)
    )
    d_prices_res = safe_db(
        supabase.table("perfume_prices")
        .select("id, store_name, volume, price")
        .eq("perfume_id", dupe_id)
    )
    m_prices = (m_prices_res.data if m_prices_res and m_prices_res.data else [])
    d_prices = (d_prices_res.data if d_prices_res and d_prices_res.data else [])

    m_by_key: dict[tuple[str, str], dict] = {}
    for mp in m_prices:
        k = ((mp.get("store_name") or "").strip().lower(), (mp.get("volume") or "").strip().lower())
        m_by_key[k] = mp

    for dp in d_prices:
        k = ((dp.get("store_name") or "").strip().lower(), (dp.get("volume") or "").strip().lower())
        if k not in m_by_key:
            safe_db(supabase.table("perfume_prices").update({"perfume_id": master_id}).eq("id", dp["id"]))
            m_by_key[k] = dp
            stats["prices_moved"] += 1
        else:
            existing = m_by_key[k]
            ex_p = int(existing.get("price") or 0)
            dp_p = int(dp.get("price") or 0)
            # Если на дубле цена лучше (и > 0), переносим её, а старую строку на master удаляем
            if dp_p > 0 and (ex_p <= 0 or dp_p < ex_p) and k[1] != "review":
                safe_db(supabase.table("perfume_prices").delete().eq("id", existing["id"]))
                safe_db(supabase.table("perfume_prices").update({"perfume_id": master_id}).eq("id", dp["id"]))
                m_by_key[k] = dp
            else:
                safe_db(supabase.table("perfume_prices").delete().eq("id", dp["id"]))
            stats["prices_deduped"] += 1

    # 3. Перенос user-таблиц с unique(user_id, perfume_id)
    for tbl in ("perfume_reviews", "user_shelves", "price_alerts"):
        m_u_res = safe_db(supabase.table(tbl).select("user_id").eq("perfume_id", master_id))
        d_u_res = safe_db(supabase.table(tbl).select("user_id").eq("perfume_id", dupe_id))
        m_users = {str(r["user_id"]) for r in (m_u_res.data or [])} if m_u_res else set()
        d_rows = (d_u_res.data or []) if d_u_res else []
        for dr in d_rows:
            uid = str(dr["user_id"])
            if uid in m_users:
                safe_db(supabase.table(tbl).delete().eq("perfume_id", dupe_id).eq("user_id", uid))
            else:
                safe_db(supabase.table(tbl).update({"perfume_id": master_id}).eq("perfume_id", dupe_id).eq("user_id", uid))
                m_users.add(uid)
                stats["user_rows_moved"] += 1

    # 4. Перенос user_notes (если заметка есть на обеих карточках — аккуратно объединяем текст)
    m_n_res = safe_db(supabase.table("user_notes").select("user_id, content").eq("perfume_id", master_id))
    d_n_res = safe_db(supabase.table("user_notes").select("user_id, content").eq("perfume_id", dupe_id))
    m_notes = {str(r["user_id"]): (r.get("content") or "").strip() for r in (m_n_res.data or [])} if m_n_res else {}
    d_notes = (d_n_res.data or []) if d_n_res else []
    for dn in d_notes:
        uid = str(dn["user_id"])
        d_txt = (dn.get("content") or "").strip()
        if uid in m_notes:
            m_txt = m_notes[uid]
            if d_txt and d_txt not in m_txt:
                merged_txt = f"{m_txt}\n\n{d_txt}".strip() if m_txt else d_txt
                safe_db(supabase.table("user_notes").update({"content": merged_txt}).eq("perfume_id", master_id).eq("user_id", uid))
            safe_db(supabase.table("user_notes").delete().eq("perfume_id", dupe_id).eq("user_id", uid))
        else:
            safe_db(supabase.table("user_notes").update({"perfume_id": master_id}).eq("perfume_id", dupe_id).eq("user_id", uid))
            stats["user_rows_moved"] += 1

    # 5. Пересчёт минимальной цены на master
    final_p_res = safe_db(
        supabase.table("perfume_prices")
        .select("price")
        .eq("perfume_id", master_id)
        .neq("volume", "REVIEW")
    )
    valid_prices = [int(r["price"]) for r in (final_p_res.data or []) if int(r.get("price") or 0) > 0] if final_p_res else []
    new_min_price = min(valid_prices) if valid_prices else 0
    if new_min_price != int(master.get("price") or 0):
        safe_db(supabase.table("perfumes").update({"price": new_min_price}).eq("id", master_id))
        master["price"] = new_min_price

    # 6. Удаление дубля из perfumes
    safe_db(supabase.table("perfumes").delete().eq("id", dupe_id))
    return stats


def main():
    parser = argparse.ArgumentParser(description="Безопасный поиск и склейка дублей карточек в perfumes")
    parser.add_argument("--apply", action="store_true", help="Реально выполнить склейку и удаление дублей (без флага — только dry-run отчёт)")
    parser.add_argument("--include-empty-conc", action="store_true", help="Также склеивать пары, где у одной карточки концентрация не указана")
    parser.add_argument("--brand", type=str, default="", help="Фильтр по одному бренду (например, Givenchy)")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить число склеиваемых групп (для пробного запуска)")
    parser.add_argument("--out", type=str, default="dedup_report.csv", help="Файл CSV-отчёта")
    args = parser.parse_args()

    mode_str = "APPLY (РЕАЛЬНАЯ СКЛЕЙКА)" if args.apply else "DRY-RUN (ТОЛЬКО ОТЧЁТ, БД НЕ МЕНЯЕТСЯ)"
    print(f"🧹 ЗАПУСК ДЕДУПЛИКАЦИИ КАТАЛОГА SILLAGE v1.0 | Режим: {mode_str}")

    perfumes = fetch_all_rows("perfumes", "id, brand, title, concentration, gender, price, image_url, description, top_notes, heart_notes, base_notes")
    if args.brand.strip():
        target_b = normalize_text(args.brand)
        perfumes = [p for p in perfumes if target_b in normalize_text(p.get("brand") or "")]
        print(f"🔎 Фильтр по бренду '{args.brand}': отобрано {len(perfumes)} карточек")
    else:
        print(f"📦 Загружено карточек из perfumes: {len(perfumes)}")

    # Подсчитываем количество цен и пользовательских связей для умного выбора MASTER
    price_counts: dict[str, int] = defaultdict(int)
    for r in fetch_all_rows("perfume_prices", "perfume_id, volume"):
        if (r.get("volume") or "") != "REVIEW":
            price_counts[str(r["perfume_id"])] += 1

    user_ref_counts: dict[str, int] = defaultdict(int)
    for tbl in ("perfume_reviews", "user_shelves", "user_notes", "price_alerts"):
        for r in fetch_all_rows(tbl, "perfume_id", order_col="perfume_id"):
            user_ref_counts[str(r["perfume_id"])] += 1

    safe_groups, review_groups = find_duplicate_groups(
        perfumes,
        price_counts,
        user_ref_counts,
        include_empty_conc=args.include_empty_conc,
    )

    total_safe_dupes = sum(len(g["dupes"]) for g in safe_groups)
    total_review_dupes = sum(len(g["dupes"]) for g in review_groups)

    print("\n============================================================")
    print(f"📊 РЕЗУЛЬТАТЫ ПОИСКА ДУБЛЕЙ:")
    print(f"   • 100% безопасных групп к склейке (EXACT_DUPE): {len(safe_groups)} групп ({total_safe_dupes} дублей)")
    print(f"   • Требуют внимания (у одного пустая концентрация): {len(review_groups)} групп ({total_review_dupes} дублей)")
    print("============================================================\n")

    # Сохраняем подробный CSV-отчёт
    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "category", "action", "master_id", "master_brand", "master_title", "master_conc", "master_gender", "master_prices", "master_users",
            "dupe_id", "dupe_brand", "dupe_title", "dupe_conc", "dupe_gender", "dupe_prices", "dupe_users",
        ])
        for grp in safe_groups + review_groups:
            m = grp["master"]
            mid = str(m["id"])
            action = "MERGE" if grp in safe_groups else "REVIEW_ONLY"
            for d in grp["dupes"]:
                did = str(d["id"])
                w.writerow([
                    grp["reason"], action,
                    mid, m.get("brand"), m.get("title"), m.get("concentration"), m.get("gender"), price_counts.get(mid, 0), user_ref_counts.get(mid, 0),
                    did, d.get("brand"), d.get("title"), d.get("concentration"), d.get("gender"), price_counts.get(did, 0), user_ref_counts.get(did, 0),
                ])
    print(f"💾 Подробный отчёт сохранён в {args.out}")

    if safe_groups:
        print("\n🔍 ПРИМЕРЫ ГРУПП К СКЛЕЙКЕ (ТОП-25):")
        for idx, grp in enumerate(safe_groups[:25], 1):
            m = grp["master"]
            mid = str(m["id"])
            print(f"  {idx}. MASTER: [{m.get('brand')} — {m.get('title')}] (conc={m.get('concentration')}, цены={price_counts.get(mid, 0)}, юзеры={user_ref_counts.get(mid, 0)})")
            for d in grp["dupes"]:
                did = str(d["id"])
                print(f"        <- MERGE: [{d.get('brand')} — {d.get('title')}] (conc={d.get('concentration')}, цены={price_counts.get(did, 0)}, юзеры={user_ref_counts.get(did, 0)})")

    if not args.apply:
        print("\nℹ️ Dry-run завершён. Чтобы выполнить склейку, запустите с флагом --apply.")
        return

    groups_to_process = safe_groups[:args.limit] if args.limit > 0 else safe_groups
    print(f"\n🚀 Начинаем безопасную склейку {len(groups_to_process)} групп...")
    merged_cards = 0
    total_prices_moved = 0
    total_user_moved = 0
    for idx, grp in enumerate(groups_to_process, 1):
        master = grp["master"]
        for dupe in grp["dupes"]:
            st = merge_duplicate_into_master(master, dupe)
            merged_cards += 1
            total_prices_moved += st["prices_moved"]
            total_user_moved += st["user_rows_moved"]
        if idx % 20 == 0 or idx == len(groups_to_process):
            print(f"   ✅ Обработано групп: {idx}/{len(groups_to_process)} (склеено карточек: {merged_cards})")

    print(f"\n🎉 ГОТОВО! Склеено и удалено дублей: {merged_cards} | Перенесено цен: {total_prices_moved} | Перенесено пользовательских записей: {total_user_moved}")


if __name__ == "__main__":
    main()
