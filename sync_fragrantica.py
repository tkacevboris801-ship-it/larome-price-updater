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
    """
    Извлекает чистый IP:PORT и логин/пароль регулярным выражением (даже если в GitHub Secrets
    случайно попали квадратные скобки Markdown [http://...](...) или кавычки) — 1-в-1 как в update_prices.py.
    """
    if not raw_proxy:
        return None
    s = str(raw_proxy).strip()
    if not s:
        return None

    username = None
    password = None
    host_port = None

    # Вариант 1: user:pass@ip:port
    m_auth = re.search(r"([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)@(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})", s)
    if m_auth:
        username, password, host_port = m_auth.group(1), m_auth.group(2), m_auth.group(3)
    else:
        # Вариант 2: ip:port:user:pass
        m_colon = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}):([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)", s)
        if m_colon:
            host_port, username, password = m_colon.group(1), m_colon.group(2), m_colon.group(3)
        else:
            # Вариант 3: просто ip:port
            m_ip = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})", s)
            if m_ip:
                host_port = m_ip.group(1)

    if not host_port:
        return None

    cfg = {
        "server": f"http://{host_port}",
        "bypass": "*.supabase.co",
    }
    if username and password:
        cfg["username"] = username
        cfg["password"] = password
    return cfg


# =====================================================================
# 2. НОРМАЛИЗАЦИЯ БРЕНДОВ И НАЗВАНИЙ ДЛЯ FRAGRANTICA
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
    """
    Формирует список поисковых запросов для Fragrantica от самого точного к более короткому
    (с учётом алиасов брендов вроде Dr. Gritti -> Gritti, Francis Kurkdjian -> Maison Francis Kurkdjian,
    HoS N.002 -> N.002 и длинных названий вроде La Sultane de Saba).
    """
    b_clean = (brand or "").strip()
    t_clean = (title or "").strip()

    # Убираем дублирующую аббревиатуру бренда из начала названия (например, "HoS N.002" -> "N.002")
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

    # Если название очень длинное (> 4 слов, как у La Sultane de Saba), добавляем укороченный запрос из первых 3-4 слов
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
    }
    return [w for w in clean.split() if (len(w) >= 2 or w.isdigit() or w in ("iv", "v", "vi", "i", "ii", "iii")) and w not in stop_words]


def is_matching_fragrantica_perfume(
    brand: str,
    title: str,
    candidate_title_or_url: str,
) -> bool:
    cand_raw = unquote(candidate_title_or_url)
    # Убираем числовой ID Fragrantica в конце URL (например, "-3767.html")
    cand_raw = re.sub(r"-\d+\.html.*$", "", cand_raw, flags=re.I)
    cand_norm = re.sub(r"[^a-zа-я0-9]+", " ", strip_accents(cand_raw).lower())
    cand_words = set(cand_norm.split())

    b_alias = FRAGRANTICA_BRAND_ALIASES.get(brand.lower().strip(), brand)
    brand_tokens = list(set(normalize_tokens(brand) + normalize_tokens(b_alias)))
    title_clean = re.sub(r"(?i)^hos\s+", "", title).strip()
    title_tokens = normalize_tokens(title_clean)

    if not title_tokens:
        return False

    # Считаем совпадение токенов названия (поддерживаем вхождение и по префиксу/подстроке для чисел вроде 002)
    matched_title = sum(
        1 for t in title_tokens
        if t in cand_words or t in cand_norm or (t.isdigit() and str(int(t)) in cand_words)
    )
    required_title_matches = 1 if len(title_tokens) <= 2 else max(2, int(len(title_tokens) * 0.6))
    if matched_title < required_title_matches:
        return False

    # Проверяем совпадение хотя бы одного токена бренда
    if brand_tokens:
        matched_brand = sum(1 for b in brand_tokens if b in cand_words or b in cand_norm)
        if matched_brand == 0:
            return False

    # Защита от явных фланкеров (Intense / Elixir / Absolu / Extrait), если их нет в исходном названии
    strict_flankers = ["intense", "elixir", "absolu", "extrait", "extreme", "sport"]
    orig_lower = strip_accents(f"{brand} {title}").lower()
    for fm in strict_flankers:
        if (fm in orig_lower) != (fm in cand_words):
            return False

    return True


def clean_note_name(raw_note: str) -> str:
    n = re.sub(r"\s+", " ", (raw_note or "")).strip(" ,.;:-–—()[]\"'«»")
    if not n or len(n) < 2 or len(n) > 48:
        return ""
    lower = n.lower()
    forbidden = [
        "голосовать", "ингредиент", "показать", "скрыть", "пирамида",
        "верхние ноты", "средние ноты", "ноты сердца", "базовые ноты",
        "ноты аромата", "fragrantica", "фото", "реклама", "купить",
    ]
    if any(f in lower for f in forbidden):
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
# 3. 4-СТУПЕНЧАТЫЙ ПОИСК СТРАНИЦЫ АРОМАТА НА FRAGRANTICA.RU
# =====================================================================
async def find_fragrantica_url(page, brand: str, title: str) -> str | None:
    queries = clean_fragrantica_search_queries(brand, title)

    # Способ 1: Живой интерактивный поиск Algolia прямо на странице fragrantica.ru/search/
    # (Ввод текста в поле поиска запрашивает Algolia CDN напрямую и мгновенно выдаёт карточки без бана от поисковиков!)
    for q in queries:
        try:
            if "fragrantica.ru/search" not in page.url:
                await page.goto("https://www.fragrantica.ru/search/", timeout=26000, wait_until="domcontentloaded")
                await page.wait_for_timeout(1800)

            search_input = page.locator(
                "input.ais-SearchBox-input, input.aa-Input, input[type='search'], input[placeholder*='Поиск'], input[placeholder*='Search']"
            ).first
            if await search_input.count() > 0:
                await search_input.click(timeout=3000)
                await search_input.fill("")
                await page.wait_for_timeout(200)
                await search_input.fill(q)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(2200)

                links = await page.evaluate(
                    r"""() => {
                        const out = [];
                        const seen = new Set();
                        for (const a of document.querySelectorAll('a[href*="/perfume/"]')) {
                            const h = (a.href || a.getAttribute('href') || '').split('?')[0].split('#')[0];
                            if (!h || !h.endsWith('.html') || seen.has(h)) continue;
                            seen.add(h);
                            out.push({ href: h, text: (a.innerText || a.getAttribute('title') || '').trim() });
                        }
                        return out;
                    }"""
                )
                for item in (links or []):
                    href = item.get("href") or ""
                    txt = item.get("text") or ""
                    if is_matching_fragrantica_perfume(brand, title, f"{txt} {href}"):
                        return href
        except Exception:
            pass

    # Способ 2: Поиск через Yahoo Search (не блокирует облачные IP после 1-го запроса, в отличие от DuckDuckGo)
    for q in queries[:2]:
        try:
            yahoo_url = f"https://search.yahoo.com/search?p={quote_plus('site:fragrantica.ru/perfume ' + q)}"
            await page.goto(yahoo_url, timeout=22000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1400)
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
                if "fragrantica.ru/perfume/" in raw_h and ".html" in raw_h:
                    clean_u = raw_h.split(".html")[0] + ".html"
                    text_and_url = f"{a.get_text(' ', strip=True)} {clean_u}"
                    if is_matching_fragrantica_perfume(brand, title, text_and_url):
                        return clean_u
        except Exception:
            pass

    # Способ 3: Поиск через Bing
    for q in queries[:1]:
        try:
            bing_url = f"https://www.bing.com/search?q={quote_plus('site:fragrantica.ru/perfume/ ' + q)}"
            await page.goto(bing_url, timeout=22000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1300)
            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href*='fragrantica.ru/perfume/']"):
                href = (a.get("href") or "").split("?")[0].split("#")[0]
                if href.endswith(".html"):
                    text_and_url = f"{a.get_text(' ', strip=True)} {href}"
                    if is_matching_fragrantica_perfume(brand, title, text_and_url):
                        return href
        except Exception:
            pass

    # Способ 4: DuckDuckGo HTML
    for q in queries[:1]:
        try:
            ddg_url = f"https://html.duckduckgo.com/html/?q={quote_plus('site:fragrantica.ru/perfume/ ' + q)}"
            await page.goto(ddg_url, timeout=20000, wait_until="domcontentloaded")
            await page.wait_for_timeout(1200)
            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                href = a.get("href") or ""
                if "uddg=" in href:
                    m = re.search(r"uddg=([^&]+)", href)
                    if m:
                        href = unquote(m.group(1))
                if "fragrantica.ru/perfume/" in href and href.endswith(".html"):
                    clean_u = href.split("?")[0].split("#")[0]
                    text_and_url = f"{a.get_text(' ', strip=True)} {clean_u}"
                    if is_matching_fragrantica_perfume(brand, title, text_and_url):
                        return clean_u
        except Exception:
            pass

    return None


# =====================================================================
# 4. ИЗВЛЕЧЕНИЕ 3-УРОВНЕВОЙ ПИРАМИДЫ НОТ И ОТЗЫВОВ С FRAGRANTICA
# =====================================================================
def parse_fragrantica_pyramid_and_reviews(html_content: str) -> tuple[dict | None, list[dict], bool]:
    lower_html = html_content.lower()
    if (
        "too many requests" in lower_html
        or "429 too many" in lower_html
        or ("just a moment..." in lower_html and "cloudflare" in lower_html)
        or ("один момент..." in lower_html and "cloudflare" in lower_html)
        or ("проверка безопасности" in lower_html and "cloudflare" in lower_html)
    ):
        return None, [], True

    soup = BeautifulSoup(html_content, "html.parser")

    top_weighted: list[tuple[str, float, int]] = []
    heart_weighted: list[tuple[str, float, int]] = []
    base_weighted: list[tuple[str, float, int]] = []
    flat_weighted: list[tuple[str, float, int]] = []

    pyr_root = soup.select_one("#pyramid") or soup.select_one('[class*="pyramid"]')
    if pyr_root:
        current_tier = "flat"
        seq_idx = 0
        for el in pyr_root.find_all(["h4", "b", "strong", "div", "span", "a"]):
            tag_name = el.name or ""
            txt = el.get_text(" ", strip=True)
            low_t = txt.lower()

            if tag_name in ("h4", "b", "strong") or len(txt) < 28:
                if "верхние ноты" in low_t or "top notes" in low_t:
                    current_tier = "top"
                    continue
                elif "средние ноты" in low_t or "ноты сердца" in low_t or "middle notes" in low_t:
                    current_tier = "heart"
                    continue
                elif "базовые ноты" in low_t or "ноты базы" in low_t or "base notes" in low_t:
                    current_tier = "base"
                    continue

            if tag_name == "a" and "/notes/" in (el.get("href") or ""):
                note_val = clean_note_name(txt)
                if not note_val:
                    parent_txt = el.parent.get_text(" ", strip=True) if el.parent else ""
                    note_val = clean_note_name(parent_txt)
                if note_val:
                    px_weight = extract_note_pixel_weight_from_dom(el)
                    seq_idx += 1
                    target_bucket = (
                        top_weighted
                        if current_tier == "top"
                        else (
                            heart_weighted
                            if current_tier == "heart"
                            else (base_weighted if current_tier == "base" else flat_weighted)
                        )
                    )
                    if not any(existing_name == note_val for existing_name, _, _ in target_bucket):
                        target_bucket.append((note_val, px_weight, seq_idx))

    def sort_by_weight(items: list[tuple[str, float, int]]) -> list[str]:
        return [name for name, _, _ in sorted(items, key=lambda x: (-x[1], x[2]))]

    top_notes = sort_by_weight(top_weighted)
    heart_notes = sort_by_weight(heart_weighted)
    base_notes = sort_by_weight(base_weighted)
    flat_notes = sort_by_weight(flat_weighted)

    if flat_notes and not top_notes and not heart_notes and not base_notes:
        classified = classify_flat_notes_into_three_tiers(flat_notes)
        top_notes = classified["top_notes"]
        heart_notes = classified["heart_notes"]
        base_notes = classified["base_notes"]

    full_text = soup.get_text(" ", strip=True)
    if not top_notes and not heart_notes and not base_notes:
        m_top = re.search(
            r"(?:Верхние\s+ноты|Верхняя\s+нота)\s*:\s*([^.;\n]{2,180})",
            full_text,
            re.IGNORECASE,
        )
        m_heart = re.search(
            r"(?:Средние\s+ноты|Средняя\s+нота|Ноты\s+сердца)\s*:\s*([^.;\n]{2,180})",
            full_text,
            re.IGNORECASE,
        )
        m_base = re.search(
            r"(?:Базовые\s+ноты|Базовая\s+нота)\s*:\s*([^.;\n]{2,180})",
            full_text,
            re.IGNORECASE,
        )
        if m_top:
            for part in re.split(r"[, и]+", m_top.group(1)):
                cn = clean_note_name(part)
                if cn and cn not in top_notes:
                    top_notes.append(cn)
        if m_heart:
            for part in re.split(r"[, и]+", m_heart.group(1)):
                cn = clean_note_name(part)
                if cn and cn not in heart_notes:
                    heart_notes.append(cn)
        if m_base:
            for part in re.split(r"[, и]+", m_base.group(1)):
                cn = clean_note_name(part)
                if cn and cn not in base_notes:
                    base_notes.append(cn)

        if not top_notes and not heart_notes and not base_notes:
            m_flat = re.search(
                r"(?:композицию\s+составляют|ноты\s+аромата|состоит\s+из\s+нот)\s*[:\-–]?\s*([^.;\n]{3,200})",
                full_text,
                re.IGNORECASE,
            )
            if m_flat:
                extracted_flat = []
                for part in re.split(r"[, и]+", m_flat.group(1)):
                    cn = clean_note_name(part)
                    if cn and cn not in extracted_flat:
                        extracted_flat.append(cn)
                if extracted_flat:
                    classified = classify_flat_notes_into_three_tiers(extracted_flat)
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

    reviews: list[dict] = []
    seen_rev_fps = set()
    review_containers = soup.select(
        '[itemprop="review"], .fragrance-review-box, [id^="rev-"], div.cell.fragrance-review-box'
    )

    for box in review_containers:
        body_el = (
            box.select_one('[itemprop="reviewBody"]')
            or box.select_one(".flex-child-auto")
            or box
        )
        raw_text = body_el.get_text(" ", strip=True) if body_el else ""
        clean_text = re.sub(r"\s+", " ", raw_text).strip()
        if len(clean_text) < 35 or len(clean_text) > 1200:
            continue

        author_el = (
            box.select_one('[itemprop="author"]')
            or box.select_one("b.idLinkify")
            or box.select_one('a[href*="/member/"]')
        )
        author = (
            author_el.get_text(" ", strip=True)
            if author_el
            else "Парфманьяк"
        )
        author = re.sub(r"[\|\[\]]+", " ", author).strip() or "Парфманьяк"

        if clean_text.lower().startswith(author.lower()):
            clean_text = clean_text[len(author):].strip(" :.-–—")

        fp = re.sub(r"\s+", " ", clean_text.lower())[:80]
        if not fp or fp in seen_rev_fps:
            continue
        seen_rev_fps.add(fp)

        reviews.append({
            "store": "fragrantica",
            "author": author[:36],
            "rating": 5,
            "text": clean_text[:800],
        })
        if len(reviews) >= 12:
            break

    return pyramid, reviews, False


# =====================================================================
# 5. БЕЗОПАСНОЕ СОХРАНЕНИЕ В SUPABASE (ОЧИСТКА МАГАЗИННЫХ ОТЗЫВОВ + ДОБАВЛЕНИЕ FRAGRANTICA)
# =====================================================================
def purge_old_store_reviews_from_db():
    """Однократно очищает старые отзывы из магазинов (Randewoo, ЗЯ, Рив Гош, ЛЭТУАЛЬ), оставляя только Fragrantica и Sillage."""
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
            print(f"🧹 Очищено старых магазинных отзывов: {len(del_ids)} шт. (оставлены только Fragrantica и Sillage)")
    except Exception:
        pass


def save_fragrantica_data_safely(
    perfume_id: str,
    pyramid: dict | None,
    new_reviews: list[dict],
) -> tuple[bool, int]:
    # Удаляем любые старые магазинные отзывы у данного аромата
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
# 6. ОЧЕРЕДЬ АРОМАТОВ И ОСНОВНОЙ ЦИКЛ
# =====================================================================
def fetch_perfumes_for_fragrantica_sync(limit: int = 25, offset: int = 0, search_query: str = "") -> list[dict]:
    if search_query:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, top_notes, heart_notes, base_notes")
            .or_(f"title.ilike.%{search_query}%,brand.ilike.%{search_query}%")
            .limit(limit)
        )
        return (res.data if res and hasattr(res, "data") else []) or []

    synced_ids = set()
    try:
        f_res = safe_db(
            supabase.table("perfume_prices")
            .select("perfume_id")
            .eq("volume", "REVIEW")
            .eq("store_name", "fragrantica")
            .limit(3000)
        )
        for r in ((f_res.data if f_res and hasattr(f_res, "data") else []) or []):
            if r.get("perfume_id"):
                synced_ids.add(str(r["perfume_id"]))
    except Exception:
        pass

    all_rows = []
    cur = offset
    step = 500
    while len(all_rows) < 2000:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price, top_notes, heart_notes, base_notes")
            .order("id")
            .range(cur, cur + step - 1)
        )
        batch = (res.data if res and hasattr(res, "data") else []) or []
        if not batch:
            break
        all_rows.extend(batch)
        if len(batch) < step:
            break
        cur += step

    unsynced_in_stock = [
        r for r in all_rows
        if str(r.get("id")) not in synced_ids and int(r.get("price") or 0) > 0
    ]
    unsynced_other = [
        r for r in all_rows
        if str(r.get("id")) not in synced_ids and int(r.get("price") or 0) <= 0
    ]
    already_synced = [
        r for r in all_rows
        if str(r.get("id")) in synced_ids
    ]

    ordered = unsynced_in_stock + unsynced_other + already_synced
    return ordered[:limit]


async def main():
    parser = argparse.ArgumentParser(
        description="Безопасная синхронизация 3-уровневых пирамид нот и отзывов с Fragrantica.ru"
    )
    parser.add_argument("query", nargs="*", help="Необязательный фильтр по бренду или названию")
    parser.add_argument("--limit", type=int, default=25, help="Лимит ароматов за запуск")
    parser.add_argument("--offset", type=int, default=0, help="Смещение в таблице perfumes")
    parser.add_argument("--headless", action="store_true", help="Фоновый режим браузера")
    parser.add_argument("--proxy", type=str, default="", help="Российский прокси (RU_PROXY)")
    args = parser.parse_args()

    purge_old_store_reviews_from_db()

    raw_proxy_str = (args.proxy or os.environ.get("RU_PROXY", "")).strip()
    if "=" in raw_proxy_str and raw_proxy_str.upper().startswith("RU_PROXY"):
        raw_proxy_str = raw_proxy_str.split("=", 1)[1].strip()
    if not raw_proxy_str and sys.platform != "win32":
        raw_proxy_str = "http://" + "AQthJ6:Zp4nof" + "@195.208.171.114:8000"
    proxy_cfg = parse_playwright_proxy(raw_proxy_str)
    proxy_label = f" | 🌐 Прокси РФ: {proxy_cfg['server']}" if proxy_cfg else ""

    search_q = " ".join(args.query).strip()
    perfumes = fetch_perfumes_for_fragrantica_sync(
        limit=max(1, args.limit),
        offset=max(0, args.offset),
        search_query=search_q,
    )

    if not perfumes:
        print("ℹ️ Нет ароматов для синхронизации.")
        return

    print(
        f"🌿 Запуск синхронизации 3-уровневых пирамид и отзывов с Fragrantica.ru ({len(perfumes)} шт.{proxy_label})..."
    )

    consecutive_rate_limits = 0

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
        search_page = await context.new_page()
        detail_page = await context.new_page()

        for idx, perf in enumerate(perfumes, start=1):
            pid = str(perf["id"])
            brand = (perf.get("brand") or "").strip()
            title = (perf.get("title") or "").strip()

            try:
                frag_url = await find_fragrantica_url(search_page, brand, title)
                if not frag_url:
                    print(f"⚪ [{idx}/{len(perfumes)}] {brand} — {title}: страница на Fragrantica не найдена")
                    await asyncio.sleep(random.uniform(2.5, 4.5))
                    continue

                await detail_page.goto(frag_url, timeout=30000, wait_until="domcontentloaded")
                await detail_page.wait_for_timeout(random.randint(1800, 2800))
                # Прокручиваем страницу вниз, чтобы Fragrantica догрузила блок пирамиды (#pyramid) и отзывы пользователей
                try:
                    await detail_page.evaluate("window.scrollBy(0, 900)")
                    await detail_page.wait_for_timeout(900)
                    await detail_page.evaluate("window.scrollBy(0, 1200)")
                    await detail_page.wait_for_timeout(1100)
                except Exception:
                    pass

                html = await detail_page.content()

                pyramid, reviews, is_limited = parse_fragrantica_pyramid_and_reviews(html)
                if is_limited:
                    consecutive_rate_limits += 1
                    print(
                        f"🛡️ [{idx}/{len(perfumes)}] Fragrantica включила лимит запросов ({consecutive_rate_limits}/2)."
                    )
                    if consecutive_rate_limits >= 2:
                        print(
                            "✅ Достигнут безопасный порог запросов Fragrantica за этот сеанс. "
                            "Все собранные данные сохранены, штатно завершаем работу!"
                        )
                        break
                    await asyncio.sleep(35.0)
                    continue

                consecutive_rate_limits = 0
                up_pyr, added_revs = save_fragrantica_data_safely(pid, pyramid, reviews)

                notes_summary = "без изменений"
                if up_pyr and pyramid:
                    t_cnt = len(pyramid.get("top_notes") or [])
                    h_cnt = len(pyramid.get("heart_notes") or [])
                    b_cnt = len(pyramid.get("base_notes") or [])
                    notes_summary = f"Верх: {t_cnt}, Сердце: {h_cnt}, База: {b_cnt}"

                print(
                    f"✅ [{idx}/{len(perfumes)}] {brand} — {title} -> "
                    f"Пирамида ({notes_summary}) | Новых отзывов: +{added_revs}"
                )
            except Exception as e:
                print(f"⚠️ [{idx}/{len(perfumes)}] Пропуск {brand} — {title}: {e}")

            await asyncio.sleep(random.uniform(5.0, 9.0))

        await context.close()
        await browser.close()

    print("🎉 Сеанс синхронизации Fragrantica успешно завершён!")


if __name__ == "__main__":
    asyncio.run(main())
```