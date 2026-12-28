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


def clean_description(raw: str) -> str:
    s = html.unescape(str(raw or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Удаляем случайные рекламные фразы про магазины
    s = re.sub(r"(?i)\b(?:купить|заказать|доставка|в\s+нашем\s+магазине|интернет-магазин)[^.]*\.?", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) < 60 or len(s) > 1200:
        return ""
    return s


def fmt_notes(val) -> list[str]:
    if not val:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()][:10]
    if isinstance(val, str):
        return [x.strip() for x in val.split(",") if x.strip()][:10]
    return []


def fetch_perfumes_without_description(limit: int = 1500, min_existing_len: int = 80) -> tuple[int, list[dict]]:
    """Загружает карточки без описания (или короче min_existing_len), приоритизируя карточки с рейтингом/ценой."""
    all_missing: list[dict] = []
    total_scanned = 0
    offset = 0
    step = 1000
    while True:
        res = safe_db(
            imp.supabase.table("perfumes")
            .select("id, brand, title, concentration, gender, rating, price, description, top_notes, heart_notes, base_notes")
            .order("id")
            .range(offset, offset + step - 1)
        )
        if not res or not res.data:
            break
        total_scanned += len(res.data)
        for p in res.data:
            desc = (p.get("description") or "").strip()
            if len(desc) < min_existing_len:
                all_missing.append(p)
        if len(res.data) < step:
            break
        offset += step

    # Сначала заполняем самые востребованные карточки: с живой ценой и рейтингом
    all_missing.sort(
        key=lambda p: (
            1 if (p.get("price") or 0) > 0 else 0,
            float(p.get("rating") or 0.0),
            1 if (fmt_notes(p.get("top_notes")) or fmt_notes(p.get("heart_notes"))) else 0,
        ),
        reverse=True,
    )

    if limit and limit > 0:
        return len(all_missing), all_missing[:limit]
    return len(all_missing), all_missing


def collect_feed_descriptions(target_cards: list[dict]) -> dict[str, str]:
    """Собирает сырые описания из 4 официальных XML-фидов для целевых карточек как фактический контекст."""
    key_to_pids: dict[str, list[str]] = defaultdict(list)
    for p in target_cards:
        pid = str(p["id"])
        k1, k2, k3 = imp.build_dedup_keys(p.get("brand") or "", p.get("title") or "")
        for k in (k1, k2, k3):
            if k:
                key_to_pids[k].append(pid)

    descs: dict[str, str] = {}
    for _, store_name, feed_urls in FALLBACK_FEEDS:
        for feed_url in feed_urls:
            feed_url = (feed_url or "").strip()
            if not feed_url:
                continue
            xml_path = imp.download_feed_to_temp(feed_url, store_name)
            if not xml_path:
                continue
            hits = 0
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
                            desc = ctext[:900]
                        elif ctag == "param" and not vendor:
                            pname = (child.attrib.get("name") or "").strip().lower()
                            if pname in ("бренд", "brand", "производитель", "марка"):
                                vendor = ctext
                    elem.clear()

                    if not desc or not vendor:
                        continue
                    raw_title = name or f"{vendor} {model}".strip()
                    if not raw_title:
                        continue
                    if any(bw in f"{type_prefix} {raw_title}".lower() for bw in NON_PERFUME_SKIP_WORDS):
                        continue

                    cleaned_t = imp.clean_product_title(vendor, raw_title) or raw_title
                    k1, k2, k3 = imp.build_dedup_keys(vendor, cleaned_t)
                    matched_pids: set[str] = set()
                    for k in (k1, k2, k3):
                        if k and k in key_to_pids:
                            matched_pids.update(key_to_pids[k])

                    if matched_pids:
                        clean_d = re.sub(r"<[^>]+>", " ", html.unescape(desc))
                        clean_d = re.sub(r"\s+", " ", clean_d).strip()[:500]
                        if len(clean_d) >= 40:
                            hits += 1
                            for pid in matched_pids:
                                if len(clean_d) > len(descs.get(pid, "")):
                                    descs[pid] = clean_d
            except Exception as e:
                print(f"   ⚠️ [{store_name}] Ошибка чтения XML: {e}")
            finally:
                try:
                    os.remove(xml_path)
                except Exception:
                    pass
            print(f"   📦 [{store_name}] собрано контекстных описаний: {hits}")
    return descs


def call_gemini_descriptions_batch(
    batch: list[dict],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    retries: int = 4,
) -> list[dict]:
    """Генерирует индивидуальные описания в стиле Fragrantica на русском языке."""
    prompt = (
        "Ты — парфюмерный редактор энциклопедии ароматов Sillage (уровень Fragrantica.ru).\n"
        "Для каждого аромата из JSON напиши красивое, точное, индивидуальное описание НА РУССКОМ ЯЗЫКЕ.\n\n"
        "ФОРМАТ И СТИЛЬ (как на Fragrantica, но ещё живее):\n"
        "1. Первое предложение строго в энциклопедическом стиле:\n"
        "   «{title} {brand} — это аромат для мужчин и женщин (или для женщин / для мужчин — по полю gender), "
        "он принадлежит к группе <точная ольфакторная группа, например: цветочные фруктовые / восточные древесные>.»\n"
        "2. Второе предложение — ТОЛЬКО если год выпуска и/или парфюмер тебе точно известны (или указаны в store_context): "
        "«{title} выпущен в <год> году. Парфюмер: <Имя>.» Если не уверен на 100% — НЕ выдумывай год и парфюмера, просто пропусти это предложение!\n"
        "3. Следующие 2–3 предложения — выразительное описание характера и раскрытия аромата, опираясь строго на переданные "
        "top_notes, heart_notes, base_notes и store_context: как звучит старт, чем раскрывается сердце, какой остаётся шлейф, "
        "какое настроение создаёт аромат и когда он особенно хорош.\n"
        "4. СТРОГИЕ ЗАПРЕТЫ: никакого markdown (**звёздочек**), никакого HTML, никаких шаблонных клише "
        "(«идеальный подарок», «покорит сердца», «не оставит равнодушным», «купить в магазине»). Обычный чистый текст.\n"
        "5. Оптимальная длина каждого описания: 320–550 символов (3–4 цельных предложения).\n\n"
        "Верни СТРОГО JSON-объект:\n"
        '{"results": [{"id": "...", "description": "..."}]}\n\n'
        f"Ароматы:\n{json.dumps(batch, ensure_ascii=False)}"
    )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.45,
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
            if he.code in (429, 500, 503):
                wait_s = 6 * (attempt + 1)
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
    parser = argparse.ArgumentParser(description="Генерация индивидуальных описаний ароматов в стиле Fragrantica (XML + Gemini)")
    parser.add_argument("--apply", action="store_true", help="Сохранять описания в Supabase сразу после каждого батча (без флага — dry-run)")
    parser.add_argument("--limit", type=int, default=1500, help="Сколько карточек обработать за 1 запуск (0 = все)")
    parser.add_argument("--batch-size", type=int, default=15, help="Ароматов в одном запросе к Gemini (по умолчанию 15)")
    parser.add_argument("--model", type=str, default="gemini-3.5-flash-lite", help="Модель Gemini API")
    parser.add_argument("--skip-feeds", action="store_true", help="Не скачивать XML-фиды (только данные из Supabase + Gemini)")
    parser.add_argument("--out", type=str, default="descriptions_report.csv", help="CSV-отчёт")
    args = parser.parse_args()

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        print("❌ Не задан секрет GEMINI_API_KEY!")
        sys.exit(1)

    mode_str = "APPLY (ПОБАТЧЕВАЯ ЗАПИСЬ В SUPABASE)" if args.apply else "DRY-RUN (ТОЛЬКО ОТЧЁТ)"
    print(f"📝 ЗАПУСК ГЕНЕРАЦИИ ОПИСАНИЙ SILLAGE v1.0 | Режим: {mode_str} | Модель: {args.model}")

    total_missing, targets = fetch_perfumes_without_description(limit=args.limit)
    print(f"📦 Всего карточек без описания в базе: {total_missing} | Берём в этот запуск: {len(targets)}")
    if not targets:
        print("🎉 У всех карточек в каталоге уже есть описания!")
        return

    feed_descs: dict[str, str] = {}
    if not args.skip_feeds:
        print("\n📡 Собираем контекст описаний из 4 официальных XML-фидов...")
        feed_descs = collect_feed_descriptions(targets)
        print(f"   ✅ Найдено магазинных описаний для контекста: {len(feed_descs)}/{len(targets)}")

    bs = max(1, min(args.batch_size, 20))
    generated_rows: list[tuple[dict, str]] = []
    saved_to_db = 0
    failed_batches = 0

    print(f"\n🤖 Генерируем индивидуальные описания ({len(targets)} шт., батч={bs})...")
    target_by_id = {str(p["id"]): p for p in targets}

    for i in range(0, len(targets), bs):
        chunk = targets[i : i + bs]
        payload = []
        for p in chunk:
            pid = str(p["id"])
            item = {
                "id": pid,
                "brand": (p.get("brand") or "").strip(),
                "title": (p.get("title") or "").strip(),
                "gender": (p.get("gender") or "Унисекс").strip(),
                "concentration": (p.get("concentration") or "").strip(),
                "top_notes": fmt_notes(p.get("top_notes")),
                "heart_notes": fmt_notes(p.get("heart_notes")),
                "base_notes": fmt_notes(p.get("base_notes")),
            }
            if pid in feed_descs:
                item["store_context"] = feed_descs[pid]
            payload.append(item)

        try:
            results = call_gemini_descriptions_batch(payload, api_key=api_key, model=args.model)
            batch_ok = 0
            for r in results:
                if not isinstance(r, dict):
                    continue
                pid = str(r.get("id") or "").strip()
                desc = clean_description(r.get("description") or "")
                if not pid or pid not in target_by_id or not desc:
                    continue
                p_obj = target_by_id[pid]
                generated_rows.append((p_obj, desc))
                batch_ok += 1
                if args.apply:
                    res = safe_db(
                        imp.supabase.table("perfumes")
                        .update({"description": desc})
                        .eq("id", p_obj["id"])
                    )
                    if res is not None:
                        saved_to_db += 1

            done = min(i + bs, len(targets))
            if done % (bs * 5) == 0 or done == len(targets) or done <= bs:
                print(
                    f"   ✨ Обработано {done}/{len(targets)} | "
                    f"Сгенерировано: {len(generated_rows)} | Записано в БД: {saved_to_db}"
                )
        except Exception as e:
            failed_batches += 1
            print(f"   ⚠️ Ошибка батча {i}..{i + bs}: {e}")
            if failed_batches >= 5:
                print("🛑 Слишком много ошибок подряд (вероятно, дневной лимит API) — останавливаемся, сохранённое уже в БД.")
                break
        time.sleep(1.2)

    print("\n============================================================")
    print(f"📊 ИТОГИ ГЕНЕРАЦИИ ОПИСАНИЙ:")
    print(f"   • Взято в работу:               {len(targets)}")
    print(f"   • Успешно сгенерировано:        {len(generated_rows)}")
    print(f"   • Записано в Supabase:          {saved_to_db}")
    print(f"   • Осталось без описания в базе: {max(0, total_missing - saved_to_db)}")
    print("============================================================\n")

    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["perfume_id", "brand", "title", "description"])
        for p_obj, desc in generated_rows:
            w.writerow([p_obj["id"], p_obj.get("brand"), p_obj.get("title"), desc])
    print(f"💾 Отчёт сохранён в {args.out}")

    if generated_rows:
        print("\n🔍 ПРИМЕРЫ СГЕНЕРИРОВАННЫХ ОПИСАНИЙ (ТОП-10):")
        for idx, (p_obj, desc) in enumerate(generated_rows[:10], 1):
            print(f"   {idx}. {p_obj.get('brand')} — {p_obj.get('title')}:\n      {desc}\n")


if __name__ == "__main__":
    main()
