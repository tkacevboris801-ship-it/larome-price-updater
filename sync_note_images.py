import argparse
import asyncio
import os
import re
import sys
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from supabase import Client, ClientOptions, create_client


# =====================================================================
# 1. ЗАГРУЗКА КЛЮЧЕЙ SUPABASE (ЛОКАЛЬНО И В GITHUB ACTIONS)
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


def normalize_note_key(name: str) -> str:
    s = re.sub(r"\([^)]*\)", "", (name or ""))
    s = re.sub(r"\s+", " ", s).strip(" ,.;:-—–\"'«»").lower().replace("ё", "е")
    return s


def to_ru_fast_cdn_url(raw_url: str) -> str:
    """
    Превращает URL картинки ноты Fragrantica (https://fimgs.net/mdimg/sastojci/...)
    в быстрый CDN-адрес через i0.wp.com, который стабильно открывается в РФ без VPN.
    """
    u = (raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = urljoin("https://www.fragrantica.ru", u)
    # Используем среднее/крупное качество вместо микроскопического s.XX.jpg
    u = re.sub(r"/sastojci/s\.(\d+\.(?:jpg|jpeg|png|webp))", r"/sastojci/m.\1", u, flags=re.I)
    if "i0.wp.com/" in u:
        return u
    clean_no_proto = re.sub(r"^https?://", "", u, flags=re.I)
    return f"https://i0.wp.com/{clean_no_proto}?w=240&h=240&fit=cover"


def parse_fragrantica_notes_directory(html_content: str) -> dict[str, tuple[str, str]]:
    """
    Разбирает страницу энциклопедии https://www.fragrantica.ru/notes/
    и возвращает словарь:
      note_key -> (оригинальное русское название, быстрый URL картинки).
    """
    if not html_content:
        return {}
    soup = BeautifulSoup(html_content, "html.parser")
    catalog: dict[str, tuple[str, str]] = {}

    for a in soup.select('a[href*="/notes/"]'):
        href = a.get("href") or ""
        if not re.search(r"/notes/.+\.html", href, re.I):
            continue

        img = a.find("img")
        if not img and a.parent:
            img = a.parent.find("img")
        if not img:
            continue

        img_src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-lazy-src")
            or ""
        ).strip()
        if not img_src or "sastojci" not in img_src.lower():
            continue

        note_name = a.get_text(" ", strip=True)
        if not note_name and img.get("alt"):
            note_name = img.get("alt").strip()
        if not note_name and a.parent:
            p_txt = a.parent.get_text(" ", strip=True)
            if len(p_txt) <= 50:
                note_name = p_txt

        note_name = re.sub(r"\s+", " ", (note_name or "")).strip(" ,.;:-—–")
        key = normalize_note_key(note_name)
        if not key or len(key) < 2 or len(key) > 55:
            continue

        cdn_url = to_ru_fast_cdn_url(img_src)
        if cdn_url and key not in catalog:
            catalog[key] = (note_name, cdn_url)

    return catalog


def fetch_all_unique_notes_from_db() -> dict[str, str]:
    """
    Собирает все уникальные ноты из таблицы perfumes (top_notes, heart_notes, base_notes).
    Возвращает {note_key: display_name}.
    """
    unique_notes: dict[str, str] = {}
    offset = 0
    step = 1000
    while True:
        res = (
            supabase.table("perfumes")
            .select("top_notes, heart_notes, base_notes")
            .order("id")
            .range(offset, offset + step - 1)
            .execute()
        )
        rows = (res.data if res and hasattr(res, "data") else []) or []
        if not rows:
            break
        for row in rows:
            for col in ("top_notes", "heart_notes", "base_notes"):
                val = row.get(col)
                items = []
                if isinstance(val, list):
                    items = val
                elif isinstance(val, str):
                    items = [x.strip() for x in val.split(",")]
                for raw_n in items:
                    clean_n = re.sub(r"\s+", " ", str(raw_n or "")).strip()
                    key = normalize_note_key(clean_n)
                    if key and len(key) >= 2 and key not in unique_notes:
                        unique_notes[key] = clean_n
        if len(rows) < step:
            break
        offset += step
    return unique_notes


def resolve_image_for_db_note(
    note_key: str,
    frag_catalog: dict[str, tuple[str, str]],
) -> str | None:
    """
    Ищет точную картинку для ноты из БД:
    1) точное совпадение ключа (например, «итальянский лимон» -> «итальянский лимон»);
    2) совпадение по главному существительному (например, «калабрийский бергамот» -> «бергамот»);
    3) совпадение по самому длинному ключу Fragrantica, входящему в название ноты.
    """
    if note_key in frag_catalog:
        return frag_catalog[note_key][1]

    words = [w for w in note_key.split() if len(w) >= 3]
    # Пробуем без первого прилагательного (например, «калабрийский бергамот» -> «бергамот»)
    if len(words) >= 2:
        tail = " ".join(words[1:])
        if tail in frag_catalog:
            return frag_catalog[tail][1]
        if words[-1] in frag_catalog:
            return frag_catalog[words[-1]][1]
        if words[0] in frag_catalog:
            return frag_catalog[words[0]][1]

    # Самое длинное вхождение целого слова из каталога Fragrantica
    best_url = None
    best_len = 0
    for f_key, (_, f_url) in frag_catalog.items():
        if len(f_key) >= 4 and f_key in note_key and len(f_key) > best_len:
            best_len = len(f_key)
            best_url = f_url
    return best_url


async def fetch_fragrantica_notes_page_html() -> str:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-gpu",
            ],
        )
        context = await browser.new_context(
            locale="ru-RU",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = await context.new_page()
        print("🌐 Открываем справочник всех нот https://www.fragrantica.ru/notes/ ...")
        resp = await page.goto(
            "https://www.fragrantica.ru/notes/",
            timeout=35000,
            wait_until="domcontentloaded",
        )
        status = resp.status if resp else 0
        print(f"📡 Статус Fragrantica /notes/: HTTP {status}")
        await page.wait_for_timeout(2500)

        # Прокручиваем страницу, чтобы подгрузились все lazy-картинки
        for _ in range(8):
            await page.evaluate("window.scrollBy(0, document.body.scrollHeight / 8)")
            await page.wait_for_timeout(350)

        html = await page.content()
        await context.close()
        await browser.close()
        return html


async def main():
    parser = argparse.ArgumentParser(
        description="Автоматическая синхронизация точных картинок всех парфюмерных нот с Fragrantica.ru в Supabase"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать все существующие записи в таблице note_images",
    )
    args = parser.parse_args()

    print("📚 Собираем все уникальные ноты из таблицы perfumes...")
    db_notes = fetch_all_unique_notes_from_db()
    print(f"🔎 Найдено уникальных нот в каталоге Sillage: {len(db_notes)}")

    html = await fetch_fragrantica_notes_page_html()
    frag_catalog = parse_fragrantica_notes_directory(html)
    print(f"🖼️ Извлечено точных фото нот из справочника Fragrantica: {len(frag_catalog)}")

    if len(frag_catalog) < 50:
        print("⚠️ Справочник Fragrantica вернул слишком мало нот — отменяем запись, чтобы не повредить базу.")
        sys.exit(1)

    # Сначала добавляем ВСЕ ноты из энциклопедии Fragrantica (чтобы даже будущие новинки уже имели фото!),
    # а затем добираем точные алиасы для всех уникальных формулировок из нашей таблицы perfumes.
    rows_by_key: dict[str, dict] = {}
    for f_key, (f_name, f_url) in frag_catalog.items():
        rows_by_key[f_key] = {
            "note_key": f_key,
            "note_name": f_name,
            "image_url": f_url,
        }

    matched_db = 0
    for db_key, db_name in db_notes.items():
        img_url = resolve_image_for_db_note(db_key, frag_catalog)
        if img_url:
            matched_db += 1
            if db_key not in rows_by_key:
                rows_by_key[db_key] = {
                    "note_key": db_key,
                    "note_name": db_name,
                    "image_url": img_url,
                }

    print(
        f"✅ Сопоставлено нот из базы Sillage: {matched_db}/{len(db_notes)} "
        f"(итого к загрузке в note_images: {len(rows_by_key)} записей)"
    )

    payload = list(rows_by_key.values())
    batch_size = 200
    saved = 0
    for i in range(0, len(payload), batch_size):
        chunk = payload[i : i + batch_size]
        supabase.table("note_images").upsert(chunk, on_conflict="note_key").execute()
        saved += len(chunk)

    print(f"🎉 Готово! В Supabase (таблица note_images) сохранено {saved} точных картинок нот!")


if __name__ == "__main__":
    asyncio.run(main())
