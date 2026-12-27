import argparse
import csv
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict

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

BAD_NOTE_VALUES = {
    "", "нет", "none", "null", "n/a", "unknown", "неизвестно", "ноты",
    "верхние ноты", "средние ноты", "ноты сердца", "базовые ноты", "аромат",
    "парфюм", "шлейф", "композиция", "пирамида", "другое", "прочее",
}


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


def is_notes_empty(val) -> bool:
    if val is None:
        return True
    if isinstance(val, list):
        return len([x for x in val if str(x).strip()]) == 0
    if isinstance(val, str):
        s = val.strip()
        return s in ("", "[]", "{}")
    return True


MARKETING_JUNK_SUBSTRS = (
    "бренд", "парфюмери", "коллекци", "флакон", "вдохновл", "создан",
    "композиц", "аромат ", "итальянск", "французск", "художествен",
    "ndash", "mdash", "nbsp", "quot",
)


def clean_note_name(raw: str) -> str:
    s = html.unescape(str(raw or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    # Отсекаем приклеенный текст после тире/двоеточия/переноса
    s = re.split(r"\s+[–—-]\s+|\s*[:\r\n]", s)[0]
    s = re.sub(r"\s+", " ", s).strip(" \t\r\n.,;:!?'\"«»-–—•*")
    if not s:
        return ""
    low = s.lower()
    if low in BAD_NOTE_VALUES:
        return ""
    if any(m in low for m in MARKETING_JUNK_SUBSTRS):
        return ""
    if len(s) < 2 or len(s) > 38:
        return ""
    if len(s.split()) > 4:
        return ""
    if re.search(r"https?://|www\.|\d{3,}|&[a-z]+", low):
        return ""
    return s[0].upper() + s[1:]


def split_and_clean_notes(raw_val) -> list[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, list):
        items = raw_val
    else:
        txt = re.sub(r"<[^>]+>", " ", str(raw_val))
        txt = re.sub(r"\s+и\s+", ", ", txt, flags=re.I)
        items = re.split(r"[,;/•|\n]+", txt)
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        cn = clean_note_name(it)
        if cn and cn.lower() not in seen:
            seen.add(cn.lower())
            out.append(cn)
    return out[:12]


def extract_pyramid_from_text(text: str) -> dict[str, list[str]]:
    """Извлекает 3-уровневую пирамиду из русского описания товара в магазине/XML-фиде."""
    if not text or len(text) < 15:
        return {"top_notes": [], "heart_notes": [], "base_notes": []}

    clean = html.unescape(re.sub(r"<br\s*/?>", "\n", text, flags=re.I))
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = re.sub(r"[ \t]+", " ", clean)

    tier_defs = [
        (
            "top_notes",
            r"(?:верхни[ех]\s+нот[ыа]?|начальны[ех]\s+нот[ыа]?|нот[ыа]\s+головы|старт(?:овые)?\s+нот[ыа]?|top\s+notes?)",
        ),
        (
            "heart_notes",
            r"(?:средни[ех]\s+нот[ыа]?|нот[ыа]\s+сердца|сердечны[ех]\s+нот[ыа]?|сердце\s+аромата|heart\s+notes?|middle\s+notes?)",
        ),
        (
            "base_notes",
            r"(?:базовы[ех]\s+нот[ыа]?|нот[ыа]\s+базы|нот[ыа]\s+шлейфа|шлейфовы[ех]\s+нот[ыа]?|конечны[ех]\s+нот[ыа]?|base\s+notes?)",
        ),
    ]
    all_labels = "|".join(pat for _, pat in tier_defs)
    stop_lookahead = rf"(?=(?:{all_labels})\s*[:\-–—]|\.\s+[А-ЯA-Z]|[\r\n]{{2,}}|$)"

    res = {"top_notes": [], "heart_notes": [], "base_notes": []}
    for key, pat in tier_defs:
        m = re.search(rf"{pat}\s*[:\-–—]\s*(.+?){stop_lookahead}", clean, flags=re.I | re.S)
        if m:
            chunk = m.group(1).strip()
            chunk = re.split(r"[\.\!\?\r\n]", chunk)[0]
            notes = split_and_clean_notes(chunk)
            if notes:
                res[key] = notes
    return res


def fetch_all_perfumes() -> list[dict]:
    rows: list[dict] = []
    offset = 0
    step = 1000
    while True:
        res = safe_db(
            imp.supabase.table("perfumes")
            .select("id, brand, title, concentration, gender, description, top_notes, heart_notes, base_notes")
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


def _prepare_targets(target_cards: list[dict]):
    key_to_pids: dict[str, list[str]] = defaultdict(list)
    targets_by_pid: dict[str, dict] = {}
    targets_by_brand_token: dict[str, list[str]] = defaultdict(list)

    for p in target_cards:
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
        }
        anchor_tok = b_tokens[0] if b_tokens else b_slug
        if anchor_tok:
            targets_by_brand_token[anchor_tok].append(pid)
        if b_slug and b_slug != anchor_tok:
            targets_by_brand_token[b_slug].append(pid)

    return key_to_pids, targets_by_pid, targets_by_brand_token


def scan_feeds_for_notes_and_descriptions(target_cards: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    """
    Сканирует 4 официальных XML-фида только для целевых карточек с пустой пирамидой:
    1) вытаскивает структурированные ноты из <param> и <description>;
    2) сохраняет сырые описания товаров, чтобы передать их Gemini как достоверный контекст.
    """
    key_to_pids, targets_by_pid, targets_by_brand_token = _prepare_targets(target_cards)
    extracted_pyramids: dict[str, dict] = {}
    store_descriptions: dict[str, str] = {}

    for _, store_name, feed_urls in FALLBACK_FEEDS:
        for feed_url in feed_urls:
            feed_url = (feed_url or "").strip()
            if not feed_url:
                continue
            xml_path = imp.download_feed_to_temp(feed_url, store_name)
            if not xml_path:
                continue
            matched_offers = 0
            try:
                context = ET.iterparse(xml_path, events=("end",))
                for _event, elem in context:
                    tag = elem.tag.split("}")[-1].lower()
                    if tag != "offer":
                        continue

                    name = ""
                    vendor = ""
                    model = ""
                    type_prefix = ""
                    desc = ""
                    param_top = ""
                    param_heart = ""
                    param_base = ""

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
                        elif ctag == "description" and not desc:
                            desc = ctext[:1200]
                        elif ctag == "param":
                            pname = (child.attrib.get("name") or "").strip().lower()
                            if not vendor and pname in ("бренд", "brand", "производитель", "марка"):
                                vendor = ctext
                            elif any(k in pname for k in ("верхние ноты", "начальные ноты", "ноты головы")):
                                param_top = ctext
                            elif any(k in pname for k in ("средние ноты", "ноты сердца", "сердечные ноты")):
                                param_heart = ctext
                            elif any(k in pname for k in ("базовые ноты", "ноты базы", "ноты шлейфа")):
                                param_base = ctext

                    elem.clear()

                    raw_title = name or f"{vendor} {model}".strip()
                    if not raw_title or (not desc and not param_top and not param_heart and not param_base):
                        continue

                    check_low = f"{type_prefix} {raw_title}".lower()
                    if any(bw in check_low for bw in NON_PERFUME_SKIP_WORDS):
                        continue

                    hit_pids: set[str] = set()
                    if vendor:
                        cleaned = imp.clean_product_title(vendor, raw_title) or raw_title
                        k1, k2, k3 = imp.build_dedup_keys(vendor, cleaned)
                        for k in (k1, k2, k3):
                            if k and k in key_to_pids:
                                hit_pids.update(key_to_pids[k])

                    if not hit_pids:
                        combined_norm = imp.normalize_text(f"{vendor} {raw_title}")
                        if combined_norm:
                            offer_tokens = set(combined_norm.split())
                            offer_compact = re.sub(r"[^a-z0-9а-я]+", "", combined_norm)
                            offer_brand_slug = imp.canonical_brand_slug(vendor) if vendor else ""
                            cands: set[str] = set()
                            if offer_brand_slug and offer_brand_slug in targets_by_brand_token:
                                cands.update(targets_by_brand_token[offer_brand_slug])
                            for tok in offer_tokens:
                                if tok in targets_by_brand_token:
                                    cands.update(targets_by_brand_token[tok])
                            for pid in cands:
                                t = targets_by_pid[pid]
                                if not t["core_tokens"]:
                                    continue
                                brand_ok = (
                                    (offer_brand_slug and offer_brand_slug == t["b_slug"])
                                    or (t["b_slug"] and t["b_slug"] in offer_compact)
                                    or (t["b_tokens"] and all(bt in offer_tokens for bt in t["b_tokens"]))
                                )
                                if not brand_ok or not all(ct in offer_tokens for ct in t["core_tokens"]):
                                    continue
                                offer_flankers = {w for w in offer_tokens if w in FLANKER_GUARD_WORDS}
                                if (offer_flankers - t["flankers"]) or (t["flankers"] - offer_flankers):
                                    continue
                                hit_pids.add(pid)

                    if not hit_pids:
                        continue

                    matched_offers += 1
                    pyr = {
                        "top_notes": split_and_clean_notes(param_top),
                        "heart_notes": split_and_clean_notes(param_heart),
                        "base_notes": split_and_clean_notes(param_base),
                    }
                    if not (pyr["top_notes"] or pyr["heart_notes"] or pyr["base_notes"]) and desc:
                        pyr = extract_pyramid_from_text(desc)

                    has_pyr = any(pyr.values())
                    for pid in hit_pids:
                        if desc and len(desc) > len(store_descriptions.get(pid, "")):
                            store_descriptions[pid] = f"[{store_name}] {desc[:700]}"
                        if has_pyr:
                            prev = extracted_pyramids.get(pid)
                            prev_tiers = sum(1 for v in (prev or {}).values() if v)
                            new_tiers = sum(1 for v in pyr.values() if v)
                            if prev is None or new_tiers > prev_tiers:
                                extracted_pyramids[pid] = {
                                    "top_notes": pyr["top_notes"],
                                    "heart_notes": pyr["heart_notes"],
                                    "base_notes": pyr["base_notes"],
                                    "source": f"XML:{store_name}",
                                }
            except Exception as e:
                print(f"   ⚠️ [{store_name}] Ошибка чтения XML: {e}")
            finally:
                try:
                    os.remove(xml_path)
                except Exception:
                    pass
            print(f"   📦 [{store_name}] совпадений по целевым карточкам: {matched_offers}")

    return extracted_pyramids, store_descriptions


def call_gemini_notes_batch(
    batch: list[dict],
    api_key: str,
    model: str = "gemini-2.5-flash",
    retries: int = 4,
) -> list[dict]:
    """Запрашивает точные ольфакторные пирамиды на русском у Gemini API с защитой от выдумок."""
    prompt = (
        "Ты — парфюмерный эксперт и редактор базы данных ароматов Sillage (как Fragrantica.ru).\n"
        "Для каждого аромата из списка JSON верни его официальную ольфакторную пирамиду НА РУССКОМ ЯЗЫКЕ.\n\n"
        "СТРОГИЕ ПРАВИЛА:\n"
        "1. Если в поле store_description есть упоминания нот — опирайся на них в первую очередь.\n"
        "2. Используй стандартные короткие русские названия нот (с заглавной буквы, например: "
        "\"Бергамот\", \"Розовый перец\", \"Жасмин\", \"Сандал\", \"Белый мускус\", \"Ваниль\", \"Амбра\", \"Кедр\").\n"
        "3. Не выдумывай пирамиду наугад! Если аромат тебе действительно неизвестен и в store_description нет нот, "
        "ставь confidence = 0 и возвращай пустые массивы [].\n"
        "4. Если аромат одноуровневый (без официального деления на ярусы, но ноты точно известны), "
        "распредели основные ноты логично по top_notes, heart_notes, base_notes (от лёгких цитрусов/специй к цветам и базе).\n"
        "5. Оцени confidence от 0 до 100 (90-100 = точно известная официальная пирамида или прямо из описания; "
        "75-89 = высокая уверенность; <75 = сомнительно).\n\n"
        "Верни СТРОГО JSON-объект вида:\n"
        '{"results": [{"id": "...", "top_notes": ["..."], "heart_notes": ["..."], "base_notes": ["..."], "confidence": 95}]}\n\n'
        f"Входные данные:\n{json.dumps(batch, ensure_ascii=False)}"
    )

    models_to_try = [model]
    if model != "gemini-2.5-flash":
        models_to_try.append("gemini-2.5-flash")

    ssl_ctx = ssl.create_default_context()
    last_err = None

    for active_model in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(active_model)}:generateContent?key={urllib.parse.quote(api_key)}"
        )
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }).encode("utf-8")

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
                if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
                    return parsed["results"]
                return parsed if isinstance(parsed, list) else []
            except urllib.error.HTTPError as he:
                last_err = he
                err_body = ""
                try:
                    err_body = he.read().decode("utf-8", errors="ignore")[:240]
                except Exception:
                    pass
                if he.code == 404 and active_model != models_to_try[-1]:
                    print(f"   ℹ️ Модель {active_model} недоступна (404), переключаемся на {models_to_try[-1]}...")
                    break
                if he.code in (429, 500, 503):
                    wait_s = 5 * (attempt + 1)
                    print(f"   ⏳ Лимит/таймаут Gemini ({he.code}), ждём {wait_s} сек...")
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"HTTP {he.code}: {err_body}") from he
            except Exception as e:
                last_err = e
                time.sleep(3 * (attempt + 1))

    if last_err:
        raise last_err
    return []


def main():
    parser = argparse.ArgumentParser(description="Дозаполнение пустых пирамид нот в perfumes (XML-фиды + Gemini API)")
    parser.add_argument("--apply", action="store_true", help="Записать найденные пирамиды в Supabase (без флага — dry-run)")
    parser.add_argument("--include-partial", action="store_true", help="Также дополнять частичные пирамиды (1-2 яруса)")
    parser.add_argument("--skip-feeds", action="store_true", help="Пропустить скачивание XML-фидов и идти сразу в Gemini")
    parser.add_argument("--model", type=str, default="gemini-2.5-flash", help="Модель Gemini API (по умолчанию gemini-2.5-flash)")
    parser.add_argument("--min-confidence", type=int, default=80, help="Минимальная уверенность Gemini (0-100, по умолчанию 80)")
    parser.add_argument("--batch-size", type=int, default=10, help="Ароматов в одном запросе к Gemini (по умолчанию 10)")
    parser.add_argument("--out", type=str, default="missing_notes_report.csv", help="CSV-отчёт")
    args = parser.parse_args()

    mode_str = "APPLY (РЕАЛЬНОЕ ОБНОВЛЕНИЕ)" if args.apply else "DRY-RUN (ТОЛЬКО ОТЧЁТ)"
    scope_str = "ПУСТЫЕ + ЧАСТИЧНЫЕ" if args.include_partial else "ТОЛЬКО ПОЛНОСТЬЮ ПУСТЫЕ (0 нот)"
    print(f"🌿 ЗАПУСК ДОЗАПОЛНЕНИЯ ПИРАМИД НОТ SILLAGE v1.1 | Режим: {mode_str} | Область: {scope_str}")

    perfumes = fetch_all_perfumes()
    print(f"📦 Загружено карточек из perfumes: {len(perfumes)}")

    target_cards: list[dict] = []
    for p in perfumes:
        e_top = is_notes_empty(p.get("top_notes"))
        e_heart = is_notes_empty(p.get("heart_notes"))
        e_base = is_notes_empty(p.get("base_notes"))
        if e_top and e_heart and e_base:
            target_cards.append(p)
        elif args.include_partial and (e_top or e_heart or e_base):
            target_cards.append(p)

    print(f"🎯 Найдено карточек для заполнения пирамиды: {len(target_cards)}")
    if not target_cards:
        print("🎉 Все пирамиды нот в каталоге уже заполнены!")
        return

    # 1. Пробуем извлечь пирамиду из уже сохранённого perfumes.description
    resolved: dict[str, dict] = {}
    store_descriptions: dict[str, str] = {}
    for p in target_cards:
        pid = str(p["id"])
        desc = (p.get("description") or "").strip()
        if desc:
            store_descriptions[pid] = f"[DB] {desc[:700]}"
            pyr = extract_pyramid_from_text(desc)
            if sum(1 for v in pyr.values() if v) >= 2:
                resolved[pid] = {**pyr, "source": "DB_DESC", "confidence": 95}

    # 2. Сканируем 4 официальных XML-фида (для <param> нот и описаний товаров)
    if not args.skip_feeds:
        print("\n📡 Сканируем 4 официальных XML-фида на наличие описаний и пирамид для целевых карточек...")
        xml_pyramids, xml_descs = scan_feeds_for_notes_and_descriptions(target_cards)
        for pid, d in xml_descs.items():
            if len(d) > len(store_descriptions.get(pid, "")):
                store_descriptions[pid] = d
        for pid, pyr in xml_pyramids.items():
            if pid not in resolved and sum(1 for v in (pyr["top_notes"], pyr["heart_notes"], pyr["base_notes"]) if v) >= 2:
                resolved[pid] = {**pyr, "confidence": 98}
        print(f"   ✅ Собрано пирамид напрямую из описаний/фидов: {len(resolved)} | Собрано описаний для контекста: {len(store_descriptions)}")

    # 3. Оставшиеся карточки отправляем батчами в Gemini API
    remaining = [p for p in target_cards if str(p["id"]) not in resolved]
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if remaining and api_key:
        print(f"\n🤖 Отправляем оставшиеся {len(remaining)} карточек в Gemini ({args.model}, порог уверенности >= {args.min_confidence})...")
        bs = max(1, min(args.batch_size, 15))
        for i in range(0, len(remaining), bs):
            chunk = remaining[i : i + bs]
            payload = []
            for p in chunk:
                pid = str(p["id"])
                item = {
                    "id": pid,
                    "brand": (p.get("brand") or "").strip(),
                    "title": (p.get("title") or "").strip(),
                    "concentration": (p.get("concentration") or "").strip(),
                    "gender": (p.get("gender") or "").strip(),
                }
                if pid in store_descriptions:
                    item["store_description"] = store_descriptions[pid]
                payload.append(item)
            try:
                results = call_gemini_notes_batch(payload, api_key=api_key, model=args.model)
                for r in results:
                    if not isinstance(r, dict):
                        continue
                    pid = str(r.get("id") or "").strip()
                    conf = int(r.get("confidence") or 0)
                    top_n = split_and_clean_notes(r.get("top_notes"))
                    heart_n = split_and_clean_notes(r.get("heart_notes"))
                    base_n = split_and_clean_notes(r.get("base_notes"))
                    if pid and conf >= args.min_confidence and (top_n or heart_n or base_n):
                        resolved[pid] = {
                            "top_notes": top_n,
                            "heart_notes": heart_n,
                            "base_notes": base_n,
                            "source": f"GEMINI:{args.model}",
                            "confidence": conf,
                        }
                print(f"   ✨ Обработано {min(i + bs, len(remaining))}/{len(remaining)} (всего готово пирамид: {len(resolved)})")
            except Exception as e:
                print(f"   ⚠️ Ошибка батча Gemini ({i}..{i+bs}): {e}")
            time.sleep(1.5)
    elif remaining and not api_key:
        print("\n⚠️ GEMINI_API_KEY не задан — этап Gemini пропущен (остались только пирамиды из XML-фидов).")

    # 4. Формируем обновления (никогда не затираем уже заполненные ярусы!)
    updates: list[tuple[dict, dict, str, int]] = []
    still_empty: list[dict] = []

    for p in target_cards:
        pid = str(p["id"])
        cand = resolved.get(pid)
        if not cand:
            still_empty.append(p)
            continue

        patch: dict[str, list[str]] = {}
        if is_notes_empty(p.get("top_notes")) and cand["top_notes"]:
            patch["top_notes"] = cand["top_notes"]
        if is_notes_empty(p.get("heart_notes")) and cand["heart_notes"]:
            patch["heart_notes"] = cand["heart_notes"]
        if is_notes_empty(p.get("base_notes")) and cand["base_notes"]:
            patch["base_notes"] = cand["base_notes"]

        if patch:
            updates.append((p, patch, cand["source"], int(cand.get("confidence") or 0)))
        else:
            still_empty.append(p)

    print("\n============================================================")
    print(f"📊 ИТОГИ ДОЗАПОЛНЕНИЯ ПИРАМИД ДЛЯ {len(target_cards)} КАРТОЧЕК:")
    print(f"   • ✅ Готово к записи (проверено): {len(updates)}")
    print(f"   • ⚠️ Осталось без пирамиды:       {len(still_empty)}")
    print("============================================================\n")

    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["status", "perfume_id", "brand", "title", "source", "confidence", "top_notes", "heart_notes", "base_notes"])
        for p, patch, src, conf in updates:
            w.writerow([
                "FILLED",
                p["id"],
                p.get("brand"),
                p.get("title"),
                src,
                conf,
                ", ".join(patch.get("top_notes") or p.get("top_notes") or []),
                ", ".join(patch.get("heart_notes") or p.get("heart_notes") or []),
                ", ".join(patch.get("base_notes") or p.get("base_notes") or []),
            ])
        for p in still_empty:
            w.writerow(["UNFILLED", p["id"], p.get("brand"), p.get("title"), "", 0, "", "", ""])
    print(f"💾 Отчёт сохранён в {args.out}")

    if updates:
        print("\n🔍 ПРИМЕРЫ ЗАПОЛНЕННЫХ ПИРАМИД (ТОП-25):")
        for idx, (p, patch, src, conf) in enumerate(updates[:25], 1):
            t_s = ", ".join(patch.get("top_notes") or [])
            h_s = ", ".join(patch.get("heart_notes") or [])
            b_s = ", ".join(patch.get("base_notes") or [])
            print(f"   {idx}. {p.get('brand')} — {p.get('title')} [{src}, {conf}%] | В: {t_s} | С: {h_s} | Б: {b_s}")

    if still_empty:
        print(f"\n⚠️ НЕ УДАЛОСЬ УВЕРЕННО ОПРЕДЕЛИТЬ ПИРАМИДУ ({len(still_empty)}):")
        for idx, p in enumerate(still_empty[:40], 1):
            print(f"   {idx}. {p.get('brand')} — {p.get('title')} (id={p.get('id')})")

    if not args.apply:
        print("\nℹ️ Dry-run завершён. Запустите с --apply, чтобы записать пирамиды в Supabase.")
        return

    updated_cnt = 0
    for p, patch, _, _ in updates:
        res = safe_db(imp.supabase.table("perfumes").update(patch).eq("id", p["id"]))
        if res is not None:
            updated_cnt += 1
    print(f"\n🎉 ГОТОВО! Обновлено пирамид нот в perfumes: {updated_cnt}/{len(updates)}")


if __name__ == "__main__":
    main()
