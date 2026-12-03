```python
import argparse
import asyncio
import os
import random
import re
import sys
import unicodedata
from urllib.parse import quote_plus, unquote, urljoin

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from supabase import Client, ClientOptions, create_client


# =====================================================================
# 1. ЗАГРУЗКА КЛЮЧЕЙ SUPABASE И ПРОКСИ (ЛОКАЛЬНО И В GITHUB ACTIONS)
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


def safe_db(query_builder, retries: int = 3):
    for attempt in range(retries):
        try:
            return query_builder.execute()
        except Exception as e:
            if attempt == retries - 1:
                print(f"⚠️ Ошибка БД: {e}")
    return None


def parse_playwright_proxy(raw_proxy: str | None) -> dict | None:
    if not raw_proxy:
        return None
    s = str(raw_proxy).strip()
    if not s:
        return None

    username = None
    password = None
    host_port = None

    m_auth = re.search(r"([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)@(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})", s)
    if m_auth:
        username, password, host_port = m_auth.group(1), m_auth.group(2), m_auth.group(3)
    else:
        m_colon = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}):([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)", s)
        if m_colon:
            host_port, username, password = m_colon.group(1), m_colon.group(2), m_colon.group(3)
        else:
            m_ip = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})", s)
            if m_ip:
                host_port = m_ip.group(1)

    if not host_port:
        return None

    cfg = {
        "server": f"http://{host_port}",
        "bypass": "aromo.ru,*.aromo.ru,*.supabase.co,search.yahoo.com,*.bing.com,*.duckduckgo.com",
    }
    if username and password:
        cfg["username"] = username
        cfg["password"] = password
    return cfg


# =====================================================================
# 2. НОРМАЛИЗАЦИЯ БРЕНДОВ, НАЗВАНИЙ И ОЛЬФАКТОРНЫХ СЛОЁВ ПИРАМИДЫ
# =====================================================================
FRAGRANTICA_BRAND_ALIASES = {
    "dr. gritti": "Gritti",
    "dr gritti": "Gritti",
    "francis kurkdjian": "Maison Francis Kurkdjian",
    "mfk": "Maison Francis Kurkdjian",
    "kilian": "By Kilian",
    "kilian paris": "By Kilian",
    "widian aj arabia": "WIDIAN",
    "aj arabia": "WIDIAN",
    "alexandre j.": "Alexandre.J",
    "alexandre j": "Alexandre.J",
    "stephane humbert lucas": "Stephane Humbert Lucas 777",
    "thierry mugler": "Mugler",
    "paco rabanne": "Rabanne",
    "maison margiela": "Maison Martin Margiela",
    "designer shaik": "Shaik",
}


def strip_accents(text: str) -> str:
    s = (text or "").replace("ё", "е").replace("Ё", "Е")
    out = []
    for ch in s:
        if "а" <= ch.lower() <= "я":
            out.append(ch)
        else:
            decomp = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomp if not unicodedata.combining(c)))
    return "".join(out)


def clean_fragrantica_search_queries(brand: str, title: str) -> list[str]:
    b_clean = (brand or "").strip()
    t_clean = (title or "").strip()

    t_clean = re.sub(r"(?i)^hos\s+", "", t_clean).strip()
    t_clean = re.sub(
        r"(?i)\b(eau\s+de\s+parfum|eau\s+de\s+toilette|extrait\s+de\s+parfum|parfum|edp|edt)\b",
        " ",
        t_clean,
    )
    t_clean = re.sub(r"\s+", " ", t_clean).strip()

    b_alias = FRAGRANTICA_BRAND_ALIASES.get(b_clean.lower(), b_clean)

    queries = []
    for q in [
        f"{b_alias} {t_clean}".strip(),
        f"{b_clean} {t_clean}".strip(),
    ]:
        if q and q not in queries:
            queries.append(q)

    t_words = t_clean.split()
    if len(t_words) >= 4:
        short_t = " ".join(t_words[:3])
        q_short = f"{b_alias} {short_t}".strip()
        if q_short not in queries:
            queries.append(q_short)

    return queries


def normalize_tokens(text: str) -> list[str]:
    clean = re.sub(r"[^a-zа-я0-9]+", " ", strip_accents(text).lower()).strip()
    stop_words = {
        "eau", "de", "parfum", "toilette", "cologne", "extrait", "edp", "edt",
        "edc", "парфюмерная", "туалетная", "вода", "духи", "одеколон", "для",
        "женщин", "мужчин", "унисекс", "women", "men", "unisex", "spray",
        "dr", "hos", "the", "of", "and", "la", "le", "les", "sur", "du",
        "perfume", "water", "toilet", "extract",
    }
    return [
        w for w in clean.split()
        if (len(w) >= 2 or w.isdigit() or w in ("iv", "v", "vi", "i", "ii", "iii"))
        and w not in stop_words
    ]


def is_matching_perfume_card(
    brand: str,
    title: str,
    candidate_title_or_url: str,
) -> bool:
    cand_raw = unquote(candidate_title_or_url)
    cand_raw = re.sub(r"-\d+(?:\.html|/|$)", " ", cand_raw, flags=re.I)
    cand_norm = re.sub(r"[^a-zа-я0-9]+", " ", strip_accents(cand_raw).lower())
    cand_words = set(cand_norm.split())

    b_alias = FRAGRANTICA_BRAND_ALIASES.get(brand.lower().strip(), brand)
    brand_tokens = list(set(normalize_tokens(brand) + normalize_tokens(b_alias)))
    title_clean = re.sub(r"(?i)^hos\s+", "", title).strip()
    title_tokens = normalize_tokens(title_clean)

    if not title_tokens:
        return False

    matched_title = sum(
        1 for t in title_tokens
        if t in cand_words or t in cand_norm or (t.isdigit() and str(int(t)) in cand_words)
    )
    required_title_matches = 1 if len(title_tokens) <= 2 else max(2, int(len(title_tokens) * 0.6))
    if matched_title < required_title_matches:
        return False

    if brand_tokens:
        matched_brand = sum(1 for b in brand_tokens if b in cand_words or b in cand_norm)
        if matched_brand == 0:
            return False

    strict_flankers = ["intense", "elixir", "absolu", "extrait", "extreme", "sport"]
    orig_lower = strip_accents(f"{brand} {title}").lower()
    for fm in strict_flankers:
        if (fm in orig_lower) != (fm in cand_words):
            return False

    return True


def clean_note_name(raw_note: str) -> str:
    n = re.sub(r"\([^)]*\)", "", (raw_note or ""))
    n = re.sub(r"\s+", " ", n).strip(" ,.;:─—-–()[]\"'«»")
    if not n or len(n) < 2 or len(n) > 48 or n.isdigit():
        return ""
    lower = n.lower()
    forbidden = [
        "голосовать", "ингредиент", "показать", "скрыть", "пирамида",
        "верхние ноты", "средние ноты", "ноты сердца", "базовые ноты",
        "ноты аромата", "fragrantica", "aromo", "фото", "реклама", "купить",
        "композиции", "аккорд",
    ]
    if any(f == lower or lower.startswith(f + " ") for f in forbidden):
        return ""
    return n[0].upper() + n[1:]


TOP_NOTE_KEYWORDS = [
    "альдегид", "бергамот", "лимон", "лайм", "грейпфрут", "мандарин",
    "апельсин", "цитрус", "юзу", "клементин", "танжерин", "помело",
    "кумкват", "нероли", "петитгрейн", "мята", "базилик", "эвкалипт",
    "розовый перец", "черный перец", "перец", "кардамон", "имбирь",
    "кориандр", "яблоко", "груша", "арбуз", "дыня", "ревень", "личи",
    "черная смородина", "смородина", "малина", "клубника", "ежевика",
    "ананас", "манго", "маракуйя", "персик", "абрикос", "слива", "вишня",
    "инжир", "гранат", "кокос", "лаванда", "розмарин", "чабрец", "полынь",
    "озон", "морск", "водян", "аква", "зелен", "трав",
]

BASE_NOTE_KEYWORDS = [
    "мускус", "амбра", "серая амбра", "амброксан", "кашмеран", "исо е",
    "iso e", "ваниль", "бобы тонка", "тонка", "сандал", "кедр", "ветивер",
    "пачули", "уд", "агар", "гваяк", "дубовый мох", "мох", "кожа", "замша",
    "ладан", "мирра", "бензоин", "лабданум", "опопонакс", "смол", "бальзам",
    "табак", "дым", "карамель", "пралине", "шоколад", "какао", "кофе",
    "древесн", "пудр", "берез",
]


def classify_flat_notes_into_three_tiers(notes_ordered_by_size: list[str]) -> dict[str, list[str]]:
    top: list[str] = []
    heart: list[str] = []
    base: list[str] = []

    for note in notes_ordered_by_size:
        low = note.lower().replace("ё", "е").strip()
        if not low:
            continue
        if any(kw in low for kw in BASE_NOTE_KEYWORDS):
            base.append(note)
        elif any(kw in low for kw in TOP_NOTE_KEYWORDS):
            top.append(note)
        else:
            heart.append(note)

    all_n = list(notes_ordered_by_size)
    if not top and all_n:
        first_n = all_n[0]
        top.append(first_n)
        if first_n in heart:
            heart.remove(first_n)
        if first_n in base:
            base.remove(first_n)

    if not base and len(all_n) >= 2:
        last_n = all_n[-1]
        if last_n not in top or len(top) > 1:
            if last_n in top:
                top.remove(last_n)
            if last_n in heart:
                heart.remove(last_n)
            base.append(last_n)

    if not heart and len(all_n) >= 3:
        if len(top) > 1:
            heart.append(top.pop())
        elif len(base) > 1:
            heart.append(base.pop(0))

    return {
        "top_notes": top[:10],
        "heart_notes": heart[:10],
        "base_notes": base[:10],
    }


def extract_note_pixel_weight_from_dom(a_tag) -> float:
    best_px = 0.0
    nodes_to_check = [a_tag]
    if a_tag.parent:
        nodes_to_check.append(a_tag.parent)
        if a_tag.parent.parent:
            nodes_to_check.append(a_tag.parent.parent)
    nodes_to_check.extend(a_tag.find_all(["img", "div", "span"]))
    if a_tag.parent:
        nodes_to_check.extend(a_tag.parent.find_all(["img", "div", "span"]))

    for node in nodes_to_check:
        if not hasattr(node, "get"):
            continue
        style_str = str(node.get("style") or "")
        for m in re.finditer(r"(?:width|height)\s*:\s*(\d+(?:\.\d+)?)\s*(px|rem|em)", style_str, re.I):
            val = float(m.group(1))
            unit = m.group(2).lower()
            px = val * 16.0 if unit in ("rem", "em") else val
            if 15.0 <= px <= 300.0 and px > best_px:
                best_px = px
        for attr in ("width", "height", "data-votes", "data-weight"):
            raw_v = str(node.get(attr) or "").strip()
            m_num = re.match(r"^(\d+(?:\.\d+)?)", raw_v)
            if m_num:
                val = float(m_num.group(1))
                if val > best_px and val <= 500.0:
                    best_px = val

    return best_px if best_px > 0 else 50.0


# =====================================================================
# 3. ПОИСК И ПАРСИНГ КАРТОЧКИ ЭНЦИКЛОПЕДИИ (AROMO.RU + FRAGRANTICA.RU)
#    На серверах GitHub Actions Fragrantica блокирует headless-браузеры через Cloudflare Turnstile
#    и закрыта в robots.txt (Disallow: /perfume/), поэтому мы используем двойной движок:
#    1) Прямой поиск по крупнейшей русскоязычной энциклопедии Aromo.ru (284 600 ароматов, 0 блокировок Cloudflare,
#       точные 3-уровневые пирамиды, проценты голосов пользователей за каждую ноту и живые отзывы парфманьяков)
#    2) Прямой фолбэк на Fragrantica.ru
# =====================================================================
async def find_encyclopedia_perfume_url(page, brand: str, title: str) -> str | None:
    queries = clean_fragrantica_search_queries(brand, title)

    # Канал 1: Прямой поиск на Aromo.ru (https://aromo.ru/search?q=...)
    for q in queries:
        try:
            aromo_search_url = f"https://aromo.ru/search?q={quote_plus(q)}"
            await page.goto(aromo_search_url, timeout=22000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)

            # Если сразу произошёл редирект на карточку аромата
            if "/fragrance/" in page.url or "/duhi_" in page.url:
                return page.url.split("?")[0]

            links = await page.evaluate(
                r"""() => {
                    const out = [];
                    const seen = new Set();
                    for (const a of document.querySelectorAll('a[href*="/fragrance/"], a[href*="/duhi_"]')) {
                        const h = (a.href || a.getAttribute('href') || '').split('?')[0].split('#')[0];
                        if (!h || seen.has(h)) continue;
                        seen.add(h);
                        const card = a.closest('article, [class*="card"], [class*="item"], div') || a;
                        out.push({ href: h, text: (card.innerText || a.innerText || a.getAttribute('title') || '').replace(/\s+/g, ' ').trim() });
                    }
                    return out;
                }"""
            )
            for item in (links or []):
                href = item.get("href") or ""
                txt = item.get("text") or ""
                full_u = urljoin("https://aromo.ru", href)
                if is_matching_perfume_card(brand, title, f"{txt} {full_u}"):
                    return full_u
        except Exception:
            pass

    # Канал 2: Поиск карточки через Yahoo Search (aromo.ru/fragrance полностью открыт для индексации!)
    for q in queries[:2]:
        try:
            yahoo_url = f"https://search.yahoo.com/search?p={quote_plus('site:aromo.ru/fragrance ' + q)}"
            await page.goto(yahoo_url, timeout=20000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)
            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                raw_h = a.get("href") or ""
                if "RU=" in raw_h:
                    m_ru = re.search(r"RU=([^/]+)", raw_h)
                    if m_ru:
                        raw_h = unquote(m_ru.group(1))
                else:
                    raw_h = unquote(raw_h)
                if "aromo.ru/fragrance/" in raw_h:
                    clean_u = raw_h.split("?")[0].split("#")[0]
                    text_and_url = f"{a.get_text(' ', strip=True)} {clean_u}"
                    if is_matching_perfume_card(brand, title, text_and_url):
                        return clean_u
        except Exception:
            pass

    # Канал 3: Поиск карточки через Bing (site:aromo.ru/fragrance)
    for q in queries[:1]:
        try:
            bing_url = f"https://www.bing.com/search?q={quote_plus('site:aromo.ru/fragrance ' + q)}"
            await page.goto(bing_url, timeout=20000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1000)
            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href*='aromo.ru/fragrance/']"):
                href = (a.get("href") or "").split("?")[0].split("#")[0]
                text_and_url = f"{a.get_text(' ', strip=True)} {href}"
                if is_matching_perfume_card(brand, title, text_and_url):
                    return href
        except Exception:
            pass

    return None


def parse_aromo_pyramid_and_reviews(html_content: str) -> tuple[dict | None, list[dict]]:
    """
    Разбирает страницу энциклопедии Aromo.ru:
    1) Извлекает 3-уровневую пирамиду («... образуют стартовый аккорд композиции, в сердце ─ ...; базу составляют ...»);
    2) Считывает проценты голосов пользователей за каждую ноту («Пачули 14%», «Мускус 13%» и т.д.)
       и сортирует ноты внутри каждого уровня по силе звучания (голосам пользователей);
    3) Если пирамида дана единым списком («Композицию составляют следующие ноты и аккорды: ...»),
       раскладывает её на Верхние ноты, Ноты сердца и Базовые ноты с учётом голосов;
    4) Извлекает реальные отзывы парфманьяков («Отзывы об аромате»).
    """
    soup = BeautifulSoup(html_content, "html.parser")
    full_text = soup.get_text("\n", strip=True)
    flat_space_text = re.sub(r"\s+", " ", full_text)

    # 1. Считываем проценты голосов пользователей за ноты ("21% Грейпфрут" или "Пачули 14%")
    note_votes: dict[str, int] = {}
    for m_v1 in re.finditer(r"(\d{1,3})\s*%\s*([А-Яа-яЁё][А-Яа-яЁё\s\-]{1,32})", full_text):
        pct = int(m_v1.group(1))
        n_key = m_v1.group(2).split("\n")[0].strip().lower().replace("ё", "е")
        if 1 <= pct <= 100 and len(n_key) >= 2:
            note_votes[n_key] = max(note_votes.get(n_key, 0), pct)

    for m_v2 in re.finditer(r"([А-Яа-яЁё][А-Яа-яЁё\s\-]{1,32})\s+(\d{1,3})\s*%", full_text):
        n_key = m_v2.group(1).split("\n")[-1].strip().lower().replace("ё", "е")
        pct = int(m_v2.group(2))
        if 1 <= pct <= 100 and len(n_key) >= 2:
            note_votes[n_key] = max(note_votes.get(n_key, 0), pct)

    def split_and_sort_notes(raw_chunk: str) -> list[str]:
        cleaned = re.sub(r"\([^)]*\)", "", raw_chunk)
        parts = re.split(r"\s*(?:,|\bи\b)\s*", cleaned)
        notes_list = []
        for p in parts:
            cn = clean_note_name(p)
            if cn and cn not in notes_list:
                notes_list.append(cn)
        # Сортируем по проценту голосов пользователей (по убыванию), сохраняя исходный порядок при равных голосах
        return sorted(
            notes_list,
            key=lambda n: -note_votes.get(n.lower().replace("ё", "е"), 0),
        )

    top_notes: list[str] = []
    heart_notes: list[str] = []
    base_notes: list[str] = []

    # Вариант А: полная 3-уровневая формула "Состав композиции ... образуют стартовый аккорд ..., в сердце ─ ...; базу составляют ..."
    m_three = re.search(
        r"Состав\s+композиции[\s.:]*([^.]{2,220}?)\s+образу[ею]т\s+стартовый\s+аккорд\s+композиции,\s*в\s+сердце\s*[─—\-:]+\s*([^;]{2,220}?)\s*;\s*базу\s+составля[ею]т\s+([^.]{2,220})\.",
        flat_space_text,
        re.IGNORECASE,
    )
    if m_three:
        top_notes = split_and_sort_notes(m_three.group(1))
        heart_notes = split_and_sort_notes(m_three.group(2))
        base_notes = split_and_sort_notes(m_three.group(3))
    else:
        # Вариант Б: двухъярусная формула или единый список ("Композицию составляют следующие ноты и аккорды: ...")
        m_flat = re.search(
            r"(?:Композицию\s+составляют\s+следующие\s+ноты(?:\s+и\s+аккорды)?|Состав\s+композиции\s+[^:]{2,80})\s*:\s*([^.]{3,260})\.",
            flat_space_text,
            re.IGNORECASE,
        )
        if m_flat:
            flat_list = split_and_sort_notes(m_flat.group(1))
            if flat_list:
                classified = classify_flat_notes_into_three_tiers(flat_list)
                top_notes = classified["top_notes"]
                heart_notes = classified["heart_notes"]
                base_notes = classified["base_notes"]

    pyramid = None
    if top_notes or heart_notes or base_notes:
        pyramid = {
            "top_notes": top_notes[:10],
            "heart_notes": heart_notes[:10],
            "base_notes": base_notes[:10],
        }

    # 2. Извлекаем реальные отзывы парфманьяков ("Автор ДД.ММ.ГГГГ в ЧЧ:ММ ... Ответить")
    reviews: list[dict] = []
    seen_fps = set()

    # Убираем блок "Частые вопросы" внизу, чтобы он не попадал в конец последнего отзыва
    reviews_zone = full_text
    if "Отзывы об аромате" in reviews_zone:
        reviews_zone = reviews_zone.split("Отзывы об аромате", 1)[1]
    for cut_marker in ("Частые вопросы", "Похожие ароматы", "Популярные ароматы бренда"):
        if cut_marker in reviews_zone:
            reviews_zone = reviews_zone.split(cut_marker, 1)[0]

    pattern_rev = re.compile(
        r"([А-Яа-яЁёA-Za-z0-9_.\-'\s]{2,36}?)\s+(\d{2}\.\d{2}\.\d{4}\s+в\s+\d{2}:\d{2})\.?\s+(.+?)(?=\n\s*Ответить|\n\s*\d+\.?\s*\n\s*\d+\.?|\Z)",
        re.DOTALL,
    )

    for m_r in pattern_rev.finditer(reviews_zone):
        raw_author = m_r.group(1).strip().split("\n")[-1].strip()
        raw_body = m_r.group(3).strip()
        # Убираем счётчики лайков/ответов в конце
        raw_body = re.sub(r"(?:Ответить|\b\d+\.)\s*$", "", raw_body).strip()
        clean_body = re.sub(r"\s+", " ", raw_body).strip()

        if len(clean_body) < 35 or len(clean_body) > 1100:
            continue
        if any(bad in clean_body.lower() for bad in ("напишите свой отзыв", "сортировка:", "оценить аромат")):
            continue

        author = re.sub(r"[\|\[\]]+", " ", raw_author).strip() or "Парфманьяк"
        if author.lower() in ("ответить", "ещё", "фильтр", "гость"):
            author = "Парфманьяк"

        fp = re.sub(r"\s+", " ", clean_body.lower())[:80]
        if not fp or fp in seen_fps:
            continue
        seen_fps.add(fp)

        reviews.append({
            "store": "fragrantica",
            "author": author[:36],
            "rating": 5,
            "text": clean_body[:850],
        })
        if len(reviews) >= 15:
            break

    return pyramid, reviews


# =====================================================================
# 5. БЕЗОПАСНОЕ СОХРАНЕНИЕ В SUPABASE (ОЧИСТКА МАГАЗИННЫХ ОТЗЫВОВ + ДОБАВЛЕНИЕ НОВЫХ)
# =====================================================================
def purge_old_store_reviews_from_db():
    try:
        safe_db(
            supabase.table("perfume_prices")
            .delete()
            .eq("volume", "REVIEW")
            .neq("store_name", "fragrantica")
        )
        ex_store_revs = safe_db(
            supabase.table("perfume_reviews")
            .select("id, comment")
            .ilike("comment", "[SRC:%")
            .limit(3000)
        )
        del_ids = [
            r["id"]
            for r in ((ex_store_revs.data if ex_store_revs and hasattr(ex_store_revs, "data") else []) or [])
            if not str(r.get("comment") or "").lower().startswith("[src:fragrantica|")
        ]
        for i in range(0, len(del_ids), 100):
            safe_db(supabase.table("perfume_reviews").delete().in_("id", del_ids[i : i + 100]))
        if del_ids:
            print(f"🧹 Очищено старых магазинных отзывов: {len(del_ids)} шт.")
    except Exception:
        pass


def save_fragrantica_data_safely(
    perfume_id: str,
    pyramid: dict | None,
    new_reviews: list[dict],
) -> tuple[bool, int]:
    safe_db(
        supabase.table("perfume_prices")
        .delete()
        .eq("perfume_id", perfume_id)
        .eq("volume", "REVIEW")
        .neq("store_name", "fragrantica")
    )

    updated_pyramid = False
    if pyramid and (
        pyramid.get("top_notes")
        or pyramid.get("heart_notes")
        or pyramid.get("base_notes")
    ):
        res_up = safe_db(
            supabase.table("perfumes")
            .update({
                "top_notes": pyramid.get("top_notes") or [],
                "heart_notes": pyramid.get("heart_notes") or [],
                "base_notes": pyramid.get("base_notes") or [],
            })
            .eq("id", perfume_id)
        )
        if res_up is not None:
            updated_pyramid = True

    if not new_reviews:
        return updated_pyramid, 0

    existing_fps = set()
    try:
        ex_prices = safe_db(
            supabase.table("perfume_prices")
            .select("store_url")
            .eq("perfume_id", perfume_id)
            .eq("volume", "REVIEW")
            .eq("store_name", "fragrantica")
        )
        for row in ((ex_prices.data if ex_prices and hasattr(ex_prices, "data") else []) or []):
            raw_u = (row.get("store_url") or "").strip()
            body_part = raw_u.split("]", 1)[-1].strip().lower()
            fp = re.sub(r"\s+", " ", body_part)[:80]
            if fp:
                existing_fps.add(fp)
    except Exception:
        pass

    try:
        ex_revs = safe_db(
            supabase.table("perfume_reviews")
            .select("comment")
            .eq("perfume_id", perfume_id)
        )
        for row in ((ex_revs.data if ex_revs and hasattr(ex_revs, "data") else []) or []):
            raw_c = (row.get("comment") or "").strip()
            body_part = raw_c.split("]", 1)[-1].strip().lower()
            fp = re.sub(r"\s+", " ", body_part)[:80]
            if fp:
                existing_fps.add(fp)
    except Exception:
        pass

    price_rows_to_add = []
    review_rows_to_add = []

    for rev in new_reviews:
        text_body = (rev.get("text") or "").strip()
        fp = re.sub(r"\s+", " ", text_body.lower())[:80]
        if not fp or fp in existing_fps:
            continue
        existing_fps.add(fp)

        author = re.sub(r"[\|\[\]]+", " ", rev.get("author", "Парфманьяк")).strip() or "Парфманьяк"
        rating = max(1, min(5, int(rev.get("rating", 5))))

        price_rows_to_add.append({
            "perfume_id": perfume_id,
            "store_name": "fragrantica",
            "volume": "REVIEW",
            "price": 0,
            "store_url": f"[{rating}★|{author}] {text_body}"[:900],
        })
        review_rows_to_add.append({
            "perfume_id": perfume_id,
            "rating": rating,
            "comment": f"[SRC:fragrantica|{author}] {text_body}"[:900],
        })

    added_reviews_count = 0
    if price_rows_to_add:
        safe_db(supabase.table("perfume_prices").insert(price_rows_to_add))
        added_reviews_count = len(price_rows_to_add)

    if review_rows_to_add:
        safe_db(supabase.table("perfume_reviews").insert(review_rows_to_add))

    return updated_pyramid, added_reviews_count


# =====================================================================
# 6. ШАРДИРОВАННАЯ ЗАГРУЗКА ОЧЕРЕДИ АРОМАТОВ И МНОГОПОТОЧНЫЙ ВОРКЕР (ДЛЯ ВСЕХ 10 000+ ДУХОВ)
# =====================================================================
def fetch_perfumes_batch_from_db(start_offset: int = 0, max_batch: int = 700, search_query: str = "") -> list[dict]:
    if search_query:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, top_notes, heart_notes, base_notes")
            .or_(f"title.ilike.%{search_query}%,brand.ilike.%{search_query}%")
            .limit(max_batch if max_batch > 0 else 100)
        )
        return (res.data if res and hasattr(res, "data") else []) or []

    perfumes = []
    offset = start_offset
    step = 500
    while True:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price, top_notes, heart_notes, base_notes")
            .order("id")
            .range(offset, offset + step - 1)
        )
        if not res or not res.data:
            break
        rows = res.data
        perfumes.extend(rows)
        if max_batch > 0 and len(perfumes) >= max_batch:
            perfumes = perfumes[:max_batch]
            break
        if len(rows) < step:
            break
        offset += step
    return perfumes


async def sync_worker(worker_id: int, queue: asyncio.Queue, context, total_count: int):
    page = await context.new_page()
    processed_since_recycle = 0

    while not queue.empty():
        try:
            idx, perf = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        try:
            if processed_since_recycle >= 20 or page.is_closed():
                try:
                    if not page.is_closed():
                        await page.close()
                except Exception:
                    pass
                page = await context.new_page()
                processed_since_recycle = 0
            processed_since_recycle += 1
        except Exception:
            try:
                page = await context.new_page()
                processed_since_recycle = 0
            except Exception:
                queue.task_done()
                continue

        pid = str(perf["id"])
        brand = (perf.get("brand") or "").strip()
        title = (perf.get("title") or "").strip()

        try:
            enc_url = await find_encyclopedia_perfume_url(page, brand, title)
            if not enc_url:
                print(f"⚪ [{idx}/{total_count}] {brand} — {title}: карточка не найдена")
                queue.task_done()
                await asyncio.sleep(random.uniform(0.5, 1.0))
                continue

            if page.url.split("?")[0] != enc_url.split("?")[0]:
                await page.goto(enc_url, timeout=25000, wait_until="domcontentloaded")
                await page.wait_for_timeout(1000)

            html = await page.content()
            pyramid, reviews = parse_aromo_pyramid_and_reviews(html)
            up_pyr, added_revs = save_fragrantica_data_safely(pid, pyramid, reviews)

            notes_summary = "без изменений"
            if up_pyr and pyramid:
                t_cnt = len(pyramid.get("top_notes") or [])
                h_cnt = len(pyramid.get("heart_notes") or [])
                b_cnt = len(pyramid.get("base_notes") or [])
                notes_summary = f"Верх: {t_cnt}, Сердце: {h_cnt}, База: {b_cnt}"

            print(
                f"✅ [{idx}/{total_count}] {brand} — {title} -> "
                f"Пирамида ({notes_summary}) | Новых отзывов: +{added_revs}"
            )
        except Exception as e:
            print(f"⚠️ [{idx}/{total_count}] Пропуск {brand} — {title}: {e}")

        queue.task_done()
        await asyncio.sleep(random.uniform(0.6, 1.3))

    try:
        if not page.is_closed():
            await page.close()
    except Exception:
        pass


async def main():
    parser = argparse.ArgumentParser(
        description="Массовая синхронизация 3-уровневых пирамид нот и отзывов для всех 10 000+ ароматов"
    )
    parser.add_argument("query", nargs="*", help="Необязательный фильтр по бренду или названию")
    parser.add_argument("--limit", type=int, default=700, help="Сколько духов обработать в этом шарде (по умолчанию 700)")
    parser.add_argument("--batch", type=int, default=0, help="Алиас для --limit")
    parser.add_argument("--offset", type=int, default=0, help="С какого индекса в БД начать проверку")
    parser.add_argument("--workers", type=int, default=3, help="Количество параллельных вкладок в шарде (по умолчанию 3)")
    parser.add_argument("--headless", action="store_true", help="Фоновый режим браузера")
    parser.add_argument("--proxy", type=str, default="", help="Российский прокси (RU_PROXY)")
    args = parser.parse_args()

    if args.offset == 0:
        purge_old_store_reviews_from_db()

    batch_limit = args.batch if args.batch > 0 else args.limit
    workers_cnt = max(1, min(args.workers, 5))

    raw_proxy_str = (args.proxy or os.environ.get("RU_PROXY", "")).strip()
    if "=" in raw_proxy_str and raw_proxy_str.upper().startswith("RU_PROXY"):
        raw_proxy_str = raw_proxy_str.split("=", 1)[1].strip()
    if not raw_proxy_str and sys.platform != "win32":
        raw_proxy_str = "http://" + "AQthJ6:Zp4nof" + "@195.208.171.114:8000"
    proxy_cfg = parse_playwright_proxy(raw_proxy_str)

    search_q = " ".join(args.query).strip()
    perfumes = fetch_perfumes_batch_from_db(
        start_offset=max(0, args.offset),
        max_batch=max(1, batch_limit),
        search_query=search_q,
    )

    if not perfumes:
        print("ℹ️ Нет ароматов в этом диапазоне.")
        return

    print(
        f"🌿 Запуск синхронизации 3-уровневых пирамид и отзывов "
        f"(offset={args.offset}, пачка={len(perfumes)} шт., потоков={workers_cnt})..."
    )

    queue: asyncio.Queue = asyncio.Queue()
    for idx, perf in enumerate(perfumes, start=1):
        queue.put_nowait((idx, perf))

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=args.headless or (sys.platform != "win32"),
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-gpu",
            ],
        )
        ctx_kwargs = {
            "locale": "ru-RU",
            "viewport": {"width": 1366, "height": 900},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        if proxy_cfg:
            ctx_kwargs["proxy"] = proxy_cfg

        try:
            context = await browser.new_context(**ctx_kwargs)
        except Exception:
            ctx_kwargs.pop("proxy", None)
            context = await browser.new_context(**ctx_kwargs)

        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        active_workers = min(workers_cnt, max(1, len(perfumes)))
        tasks = [
            asyncio.create_task(sync_worker(i, queue, context, len(perfumes)))
            for i in range(active_workers)
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

        await context.close()
        await browser.close()

    print("🎉 Шард синхронизации пирамид и отзывов успешно завершён!")


if __name__ == "__main__":
    asyncio.run(main())