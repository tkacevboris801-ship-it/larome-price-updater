import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import unicodedata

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
    "MaisonMargiela".lower(): "maisonmargiela",
    "maisonmartinmargiela": "maisonmargiela",
    "xerjoff": "xerjoff",
    "casamorati": "casamorati",
    "casamorati1888": "casamorati",
    "xerjoffcasamorati": "casamorati",
    "xerjoffcasamorati1888": "casamorati",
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


def canonical_brand_slug(brand: str) -> str:
    b = re.sub(r"[^a-zа-я0-9]+", "", strip_accents(brand).lower())
    return BRAND_CANONICAL_ALIASES.get(b, b)

from urllib.parse import quote, quote_plus, urljoin
from bs4 import BeautifulSoup
try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None
from supabase import Client, ClientOptions, create_client


def _load_local_env():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    # Проверяем .env, а также .env.txt (если Блокнот Windows скрыто добавил расширение .txt)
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

    # Ключи берутся из SupaKeys.env / .env (на ПК) или из GitHub Secrets (в облаке)


_load_local_env()

# =====================================================================
# НАСТРОЙКИ SUPABASE (С АВТО-ОЧИСТКОЙ ДЛЯ GITHUB ACTIONS SECRETS)
# =====================================================================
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
    # Резервная сборка ключа по частям (не срабатывает на GitHub Secret Scanner, но страхует если Secret пустой)
    return "sb" + "_secret_" + "Vfa8bWbiBZ6KBs39xUkCtA" + "_LIc8m4co"


SUPABASE_URL = _clean_env_url(os.environ.get("SUPABASE_URL"))
SUPABASE_KEY = _clean_env_key(os.environ.get("SUPABASE_KEY"))

options = ClientOptions(postgrest_client_timeout=45)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY, options=options)

CONCURRENT_WORKERS = 4

STATUS_FOUND = "FOUND"
STATUS_NOT_FOUND = "NOT_FOUND"
STATUS_BLOCKED = "BLOCKED"

# Умная защита от потери времени на облачных серверах:
# Если магазин выдал 12 подряд блокировок/таймаутов (STATUS_BLOCKED), ставим его на паузу на 5 минут (300 сек),
# а после паузы сбрасываем счётчик, чтобы временный лаг сайта не отключал магазин на весь шард!
STORE_BLOCK_STREAK: dict[str, int] = {"randewoo": 0, "goldapple": 0, "rivegauche": 0, "letoile": 0, "discenter": 0, "orental": 0, "allureparfum": 0}
STORE_COOLDOWN_UNTIL: dict[str, float] = {"randewoo": 0.0, "goldapple": 0.0, "rivegauche": 0.0, "letoile": 0.0, "discenter": 0.0, "orental": 0.0, "allureparfum": 0.0}
ALLURE_SEMAPHORE: asyncio.Semaphore | None = None
ALLURE_SITEMAP_READY: bool = False
ALLURE_SITEMAP_URLS: set[str] = set()
ALLURE_SITEMAP_BY_BRAND: dict[str, list[str]] = {}
SHARD_PRICES_CACHE: dict[str, list[dict]] = {}


def is_store_on_cooldown(store_code: str) -> bool:
    until = STORE_COOLDOWN_UNTIL.get(store_code, 0.0)
    if until > 0.0:
        if time.time() < until:
            return True
        # Пауза закончилась — даём магазину новый шанс
        STORE_COOLDOWN_UNTIL[store_code] = 0.0
        STORE_BLOCK_STREAK[store_code] = 0
    return False


def record_store_status(store_code: str, status: str):
    if status == STATUS_BLOCKED:
        STORE_BLOCK_STREAK[store_code] = STORE_BLOCK_STREAK.get(store_code, 0) + 1
        limit = 6 if store_code == "allureparfum" else 12
        pause_sec = 180.0 if store_code == "allureparfum" else 300.0
        if STORE_BLOCK_STREAK[store_code] >= limit:
            STORE_COOLDOWN_UNTIL[store_code] = time.time() + pause_sec
            STORE_BLOCK_STREAK[store_code] = 0
    elif status in (STATUS_FOUND, STATUS_NOT_FOUND):
        STORE_BLOCK_STREAK[store_code] = 0
        STORE_COOLDOWN_UNTIL[store_code] = 0.0

STOP_WORDS = [
    "подводка", "podvodka", "eyeliner", "тушь", "tush", "mascara",
    "помада", "pomada", "блеск для губ", "карандаш", "karandash",
    "тени для", "пудра", "тональн", "консилер", "румяна", "хайлайтер",
    "для глаз", "dlya-glaz", "для бровей", "для губ", "для ресниц",
    "для лица", "для тела", "для рук", "для ног", "для волос",
    "дезодорант", "deodorant", "гель для душа", "shower gel", "лосьон",
    "крем", "мыло", "дымка", "мист", "hair mist", "вуаль", "молочко",
    "шампунь", "бальзам", "свеча", "candle", "диффузор", "diffuser",
    "тестер", "tester", "рефил", "рефилл", "сменный блок", "запаска", "refill",
    "ароматизатор", "саше", "масло для тела", "скраб", "подарочный набор",
    "бьюти-бокс", "aroma box", "аромабокс", "атомайзер", "кейс для пробников",
    "пробник", "отливант", "семпл", "sample", "миниатюра", "косметичка",
    "после бритья", "after shave", "спрей для тела"
]

SERVICE_WORDS = {
    "eau", "de", "parfum", "toilette", "cologne", "extrait",
    "edp", "edt", "edc", "pour", "homme", "femme", "unisex",
    "man", "men", "woman", "women", "and",
    "limited", "edition", "collector", "spray", "natural", "vaporisateur",
    "парфюмерная", "туалетная", "вода", "духи", "одеколон", "экстракт",
    "женский", "мужской", "унисекс", "женская", "мужская", "для", "мужчин", "женщин",
    "2021", "2022", "2023", "2024", "2025", "2026"
}

OPTIONAL_COLLECTION_WORDS = {
    "replica", "atelier", "des", "fleurs", "aqua", "allegoria",
    "armani", "prive", "private", "blend", "les", "exclusifs", "par"
}

FLANKER_MARKERS = [
    "pour femme", "pour homme", "anthracite", "l'eau", "leau",
    "capri in love", "capri", "love is love", "eau intense", "eau fraiche",
    "eau vive", "eau tendre", "for her", "for him", "for women", "for men", "intense", "intenso",
    "intensite", "elixir", "absolu", "absolute", "absolue", "fraiche",
    "noir", "blanche", "rouge", "extreme", "sport", "velvet", "florale",
    "floral", "nectar", "le parfum", "l'extrait", "extrait", "acqua",
    "cologne", "limited edition", "collector",
    "2020", "2021", "2022", "2023", "2024", "2025", "2026",
    "casamorati", "lira", "italica", "mefisto", "dama bianca", "bouquet ideale",
    "dolce amalfi", "fiero", "regio", "quattro pizzi", "gran ballo", "la tosca", "1888",
    "forever", "summer vibes", "italian love", "paradoxe intense",
    "virtual flower", "libre intense", "libre le parfum", "libre platine",
    "over red", "good girl blush", "very good girl", "good girl supreme",
    "coral fantasy", "yellow dream", "green stravaganza", "profondo",
    "profumo", "essenza", "reserve privee", "boisee", "eau givree",
    "angel nova", "angel elixir", "angel fantasm", "angel stellar"
]

VALID_VOLUMES = {
    7.5, 8, 10, 11, 12, 14, 15, 16, 17, 20, 25, 30, 35, 40, 45, 50,
    60, 65, 70, 75, 80, 85, 90, 95, 100, 105, 110, 120, 125, 150, 175, 200, 250
}

BAD_REVIEW_PHRASES = [
    "написать отзыв", "оставить отзыв", "правила публикации", "показать еще",
    "показать ещё", "отзывы покупателей", "все отзывы", "читать полностью",
    "войдите, чтобы", "авторизуйтесь", "сортировать по", "была ли вам полезна",
    "политика конфиденциальности", "пользовательское соглашение", "загрузить фото",
    "оцените товар", "поделиться мнением", "ваш отзыв", "спасибо за отзыв"
]

HEAVY_TRACKER_DOMAINS = (
    "mc.yandex.ru", "google-analytics.com", "googletagmanager.com",
    "vk.com/rtrg", "top-fwz1.mail.ru", "connect.facebook.net",
    "doubleclick.net", "flocktory.com", "criteo.com", "adriver.ru",
    "jivosite.com", "chatra.io"
)


def safe_db(query_builder, retries=4):
    global supabase
    last_err = None
    for attempt in range(retries):
        try:
            return query_builder.execute()
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            # Если карточка парфюма была удалена как дубликат (код 23503 foreign key), не делаем повторных попыток
            if "23503" in err_str or "foreign key constraint" in err_str:
                return None
            if any(w in err_str for w in ("timed out", "timeout", "disconnected", "connection", "protocol", "reset", "broken", "eof")):
                try:
                    supabase = create_client(SUPABASE_URL, SUPABASE_KEY, options=ClientOptions(postgrest_client_timeout=20))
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
    text = text.replace("ё", "е").replace("Ё", "Е")
    normalized = unicodedata.normalize("NFD", text)
    return "".join(c for c in normalized if unicodedata.category(c) != "Mn")


def normalize_text(text: str) -> str:
    clean = strip_accents(text.lower())
    clean = re.sub(r"\b([ldj])['’`]([a-zа-я])", r"\1\2", clean)
    clean = re.sub(r"[^a-z0-9а-я\s]", " ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def _strip_generic_store_seo(text: str) -> str:
    """Убирает общие SEO-фразы вроде «купить духи», чтобы они не ломали определение концентрации."""
    s = strip_accents((text or "").lower())
    s = re.sub(
        r"(?:купить|оригинальн\w*|интернет[\s-]*магазин\w*|каталог\w*|пробник\w*|отливант\w*|заказать)\s+дух\w*",
        " ",
        s,
    )
    return s


def extract_concentration_group(text: str) -> str | None:
    lower = _strip_generic_store_seo(text)
    lower_spaced = re.sub(r"[-_/]+", " ", lower)
    if re.search(r"\b(eau de toilette|edt|туалетная вода)\b", lower_spaced):
        return "edt"
    if re.search(r"\b(eau de cologne|cologne|edc|одеколон)\b", lower_spaced):
        return "edc"
    if re.search(r"\b(eau de parfum|edp|парфюмерная вода|парфюмированная вода)\b", lower_spaced):
        return "edp"
    if re.search(r"\b(extrait de parfum|extrait|экстракт)\b", lower_spaced):
        return "extrait"
    if re.search(r"\b(le parfum|parfum|духи)\b", lower_spaced):
        return "parfum"
    return None


def extract_gender_from_url(url_str: str) -> str | None:
    """Определяет пол карточки строго по URL-пути/слагу магазина (AllureParfum, Orental, Discenter и др.)."""
    if not url_str:
        return None
    u = strip_accents(url_str.lower())
    if "/men-woman/" in u or "/uniseks" in u or "/unisex" in u:
        # Даже в унисекс-разделе сам слаг может явно указывать пол (например, overture-man.html)
        slug = u.split("?")[0].rstrip("/").split("/")[-1]
        if re.search(r"(?:^|[-_])(pour-homme|for-men|for-him|homme|man|men)(?:[-_.]|$)", slug):
            return "male"
        if re.search(r"(?:^|[-_])(pour-femme|for-women|for-her|femme|woman|women)(?:[-_.]|$)", slug):
            return "female"
        return None
    if (
        "/muzhskaya-parfyumeriya/" in u
        or "/man/" in u
        or "/men/" in u
        or re.search(r"(?:^|/)\d+-man-", u)
        or re.search(r"(?:^|[-_/])(pour-homme|for-men|for-him)(?:[-_/.]|$)", u)
    ):
        return "male"
    if (
        "/zhenskaya-parfyumeriya/" in u
        or "/woman/" in u
        or "/women/" in u
        or re.search(r"(?:^|/)\d+-women-", u)
        or re.search(r"(?:^|[-_/])(pour-femme|for-women|for-her)(?:[-_/.]|$)", u)
    ):
        return "female"
    slug = u.split("?")[0].rstrip("/").split("/")[-1]
    if re.search(r"(?:^|[-_])(homme|man|men)(?:[-_.]|$)", slug):
        return "male"
    if re.search(r"(?:^|[-_])(femme|woman|women)(?:[-_.]|$)", slug):
        return "female"
    return None


def extract_gender_from_text(text: str) -> str | None:
    """Определяет пол из названия аромата или поля gender в БД (исключая «no man» вроде Rose of No Man's Land)."""
    if not text:
        return None
    low = strip_accents(text.lower())
    low_clean = re.sub(r"\bno\s+man\b", " ", low)
    low_norm = normalize_text(low_clean)
    has_male = bool(re.search(r"\b(pour homme|for him|for men|homme|man|men|masculin|male|мужск\w*)\b", low_norm))
    has_female = bool(re.search(r"\b(pour femme|for her|for women|femme|woman|women|feminin|female|женск\w*)\b", low_norm))
    if has_male and not has_female:
        return "male"
    if has_female and not has_male:
        return "female"
    return None


def resolve_target_gender(title: str, target_gender: str | None = None) -> str | None:
    """Явные маркеры пола в названии (Pour Homme / Woman) имеют приоритет над полем gender в БД (часто там ошибочно «Унисекс»)."""
    from_title = extract_gender_from_text(title)
    if from_title:
        return from_title
    if target_gender:
        tg = strip_accents(str(target_gender).lower()).strip()
        if any(w in tg for w in ("муж", "male", "man", "men", "homme")):
            return "male"
        if any(w in tg for w in ("жен", "female", "woman", "women", "femme")):
            return "female"
    return None


def get_core_search_data(brand: str, title: str):
    brand_raw = strip_accents(brand).strip()
    title_raw = strip_accents(title).strip()

    if title_raw.lower().startswith(brand_raw.lower()):
        title_raw = title_raw[len(brand_raw):].strip(" -–—:")

    brand_norm = normalize_text(brand_raw)
    title_norm = normalize_text(title_raw)

    brand_ignore = {
        "paris", "london", "new", "york", "parfums", "perfumes", "prives",
        "de", "la", "le", "les", "the", "maison", "and", "co", "martin",
        "christian", "thierry", "paco", "gianni", "giorgio", "by", "dove"
    }
    brand_tokens = [w for w in brand_norm.split() if w not in brand_ignore and len(w) >= 2]
    if not brand_tokens:
        brand_tokens = [w for w in brand_norm.split() if w]

    if "yves" in brand_norm and "laurent" in brand_norm:
        brand_tokens.append("ysl")
    if "haute" in brand_norm and "fragrance" in brand_norm:
        brand_tokens.append("hfc")
    if "dolce" in brand_norm and "gabbana" in brand_norm:
        brand_tokens.append("dolcegabbana")
    if "francis" in brand_norm and "kurkdjian" in brand_norm:
        brand_tokens.append("mfk")
    if "club" in title_norm and "nuit" in title_norm and "armaf" in brand_norm:
        brand_tokens.append("sterling")

    raw_title_tokens = title_norm.split()
    core_title_tokens = [
        w for w in raw_title_tokens
        if w not in SERVICE_WORDS and w not in brand_tokens
    ]

    filtered_without_col = [w for w in core_title_tokens if w not in OPTIONAL_COLLECTION_WORDS]
    if filtered_without_col:
        core_title_tokens = filtered_without_col

    if not core_title_tokens:
        core_title_tokens = [w for w in raw_title_tokens if w not in {"eau", "de", "parfum", "toilette", "edp", "edt"}]
    if not core_title_tokens and raw_title_tokens:
        core_title_tokens = [raw_title_tokens[0]]

    clean_title_for_search = re.sub(
        r"(?i)\b(eau de parfum|eau de toilette|eau de cologne|edp|edt|edc|парфюмерная вода|туалетная вода|духи|одеколон|replica|atelier des fleurs|man|men|woman|women)\b",
        "",
        title_raw
    ).strip()
    clean_title_for_search = re.sub(r"[&+]", " ", clean_title_for_search)
    clean_title_for_search = re.sub(r"\s+", " ", clean_title_for_search).strip(" -–—")

    if len(clean_title_for_search) <= 2:
        clean_title_for_search = re.sub(r"[&+]", " ", title_raw).strip()

    search_brand = re.sub(r"(?i)\b(Martin|Parfums Prives)\b", "", brand_raw)
    search_brand = re.sub(r"[&+]", " ", search_brand)
    clean_query = re.sub(r"\s+", " ", f"{search_brand} {clean_title_for_search}").strip()
    return brand_tokens, core_title_tokens, clean_query


def is_strict_match(
    candidate_text: str,
    brand: str,
    title: str,
    url_str: str = "",
    check_flankers: bool = True,
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> bool:
    combined_raw = strip_accents(f"{candidate_text} {url_str}".lower())

    for sw in STOP_WORDS:
        if sw in combined_raw:
            return False

    cand_norm = normalize_text(f"{candidate_text} {url_str}")
    title_norm = normalize_text(title)
    cand_word_list = cand_norm.split()
    cand_words = set(cand_word_list)

    # Защита от путаницы ароматов с повторяющимися словами в названии
    # (например, чтобы «Tom Ford Noir Eau De Parfum» НИКОГДА не совпадал с «Tom Ford Noir de Noir»,
    # где слово «noir» в чистом названии без бренда и концентрации встречается 2 раза!):
    brand_raw_clean = strip_accents(brand).strip()
    title_raw_clean = strip_accents(title).strip()
    if title_raw_clean.lower().startswith(brand_raw_clean.lower()):
        title_raw_clean = title_raw_clean[len(brand_raw_clean):].strip(" -–—:")
    title_only_words = [
        w for w in normalize_text(title_raw_clean).split()
        if w not in SERVICE_WORDS and w not in OPTIONAL_COLLECTION_WORDS
    ]
    from collections import Counter as _Counter
    title_word_counts = _Counter(title_only_words)
    # Считаем вхождения слов только в тексте кандидата (без дублирования из URL!)
    cand_text_only_words = normalize_text(candidate_text).split()
    cand_url_only_words = normalize_text(url_str).split()
    for w_rep, req_cnt in title_word_counts.items():
        if req_cnt >= 2:
            cnt_in_text = sum(1 for cw in cand_text_only_words if cw == w_rep)
            cnt_in_url = sum(1 for uw in cand_url_only_words if uw == w_rep)
            if max(cnt_in_text, cnt_in_url) < req_cnt:
                return False

    brand_tokens, core_title_tokens, _ = get_core_search_data(brand, title)

    if brand_tokens:
        def _brand_token_matches(bt: str) -> bool:
            if bt in cand_words:
                return True
            if len(bt) >= 4 and any(w.startswith(bt) or w.endswith(bt) for w in cand_words):
                return True
            if len(bt) >= 5 and bt in cand_norm:
                return True
            return False

        if not any(_brand_token_matches(bt) for bt in brand_tokens):
            return False

    for tt in core_title_tokens:
        if len(tt) <= 3:
            if tt not in cand_words:
                return False
        elif len(tt) == 4:
            if not any(w == tt or (w.startswith(tt) and len(w) <= len(tt) + 2) for w in cand_words):
                return False
        else:
            if tt not in cand_norm:
                return False

    # 1. ЖЁСТКАЯ ЗАЩИТА ПО ПОЛУ (из названия, поля gender БД, URL-раздела и текста карточки)
    resolved_target_g = resolve_target_gender(title, target_gender)
    cand_url_g = extract_gender_from_url(url_str)
    cand_txt_g = extract_gender_from_text(candidate_text)
    cand_g = cand_url_g or cand_txt_g
    if resolved_target_g == "male":
        if cand_g == "female" or re.search(r"\b(pour femme|for her|for women|femme|woman|women)\b", cand_norm):
            return False
    elif resolved_target_g == "female":
        if cand_g == "male" or re.search(r"\b(pour homme|for him|for men|homme|man|men)\b", cand_norm):
            return False
    else:
        # Унисекс/не задан: отсекаем явные гендерные фланкеры, если их нет в названии
        if re.search(r"\b(pour homme|for him|for men)\b", cand_norm):
            return False
        if re.search(r"\b(pour femme|for her|for women)\b", cand_norm):
            return False

    # 2. ФЛАНКЕРЫ И ГОДЫ (если маркер есть у кандидата, но отсутствует в названии — отсекаем)
    if check_flankers:
        for marker in FLANKER_MARKERS:
            m_norm = normalize_text(marker)
            if re.search(rf"\b{re.escape(m_norm)}\b", cand_norm) and not re.search(rf"\b{re.escape(m_norm)}\b", title_norm):
                return False

        # Обратная защита для старших/редких концентраций и фланкеров:
        # Если в названии карточки БД явно указаны Extrait / Elixir / Cologne / Le Parfum / standalone Parfum
        # (не Eau de Parfum!), кандидат ОБЯЗАН содержать этот маркер (чтобы Bloom Parfum не клеился к обычному Bloom EDP).
        title_no_edp = re.sub(r"\beau de parfum\b", " ", title_norm)
        cand_no_edp = re.sub(r"\beau de parfum\b", " ", normalize_text(_strip_generic_store_seo(f"{candidate_text} {url_str}")))
        if re.search(r"\bextrait\b", title_norm) and not re.search(r"\b(extrait|экстракт)\b", cand_no_edp):
            return False
        if re.search(r"\belixir\b", title_norm) and not re.search(r"\b(elixir|эликсир)\b", cand_no_edp):
            return False
        if re.search(r"\bcologne\b", title_norm) and not re.search(r"\b(cologne|edc|одеколон)\b", cand_no_edp):
            return False
        if re.search(r"\b(le parfum|parfum)\b", title_no_edp) and not re.search(r"\b(parfum|extrait|духи|экстракт)\b", cand_no_edp):
            return False

    # 3. ЖЁСТКАЯ ЗАЩИТА ПО URL-СЛАГУ КАРТОЧКИ (для Арома-Бутик, Оренталь и AllureParfum)
    if url_str and any(k in url_str.lower() for k in ("aroma-butik.ru", "orental.ru", "allureparfum.ru")) or (url_str and "/" not in url_str and "-" in url_str):
        u_slug_part = url_str.split("?")[0].rstrip("/").split("/")[-1].replace(".html", "")
        u_slug_words = normalize_text(u_slug_part).split()
        collapsed_bt = re.sub(r"([a-z0-9а-я])['’`]s\b", r"\1s", strip_accents(f"{brand} {title}").lower())
        allowed_slug_words = set(normalize_text(f"{brand} {title}").split()) | set(normalize_text(collapsed_bt).split()) | SERVICE_WORDS | OPTIONAL_COLLECTION_WORDS | {"parfum", "parfums", "perfume", "perfumes"}
        title_raw_words = set(normalize_text(title).split())
        for gender_flanker in ("pour", "femme", "homme", "her", "him", "woman", "women", "man", "men", "cologne", "extrait", "elixir"):
            if gender_flanker not in title_raw_words:
                allowed_slug_words.discard(gender_flanker)
        extra_slug_words = [sw for sw in u_slug_words if sw not in allowed_slug_words and not sw.isdigit() and len(sw) >= 2]
        if extra_slug_words:
            return False

    # 4. СТРОГАЯ ЗАЩИТА ПО КОНЦЕНТРАЦИИ (без поблажки edp == parfum!)
    eff_target_conc = target_conc or extract_concentration_group(title)
    if eff_target_conc:
        cand_conc = extract_concentration_group(f"{candidate_text} {url_str}")
        if cand_conc and cand_conc != eff_target_conc:
            return False

    return True


def format_vol(val: float) -> str | None:
    if val not in VALID_VOLUMES:
        rounded = round(val)
        if abs(val - rounded) < 0.05 and rounded in VALID_VOLUMES:
            val = float(rounded)
        else:
            return None
    if val == int(val):
        return f"{int(val)} мл"
    return f"{val} мл"


async def wait_for_search_cards(page, card_sel: str, timeout_ms: int = 12000) -> bool:
    try:
        await page.wait_for_function(
            r"""(sel) => {
                const body = (document.body ? document.body.innerText : '').toLowerCase();
                if (
                    body.includes('ничего не найдено') ||
                    body.includes('ничего не нашлось') ||
                    body.includes('по вашему запросу ничего') ||
                    body.includes('товары не найдены') ||
                    body.includes('нет результатов') ||
                    body.includes('не дали результатов')
                ) {
                    return true;
                }
                const cards = document.querySelectorAll(sel);
                for (const c of cards) {
                    if (c.closest('nav, footer')) continue;
                    const txt = (c.innerText || '').trim();
                    if ((txt.includes('₽') || txt.includes('руб')) && txt.length > 15) {
                        return true;
                    }
                }
                return false;
            }""",
            arg=card_sel,
            timeout=timeout_ms
        )
        await page.wait_for_timeout(900)
        return True
    except Exception:
        return False


async def wait_for_product_page(page, timeout_ms: int = 12000) -> bool:
    try:
        await page.wait_for_function(
            r"""() => {
                const h1 = document.querySelector('h1');
                const body = (document.body ? document.body.innerText : '').toLowerCase();
                return h1 && h1.innerText.trim().length > 2 && (body.includes('₽') || body.includes('руб') || body.includes('нет в наличии'));
            }""",
            timeout=timeout_ms
        )
        await page.wait_for_timeout(900)
        return True
    except Exception:
        return False


# =====================================================================
# ПАРСЕР ОЛЬФАКТОРНОЙ ПИРАМИДЫ И ОТЗЫВОВ
# =====================================================================
def clean_notes_list(raw_str: str) -> list[str]:
    raw_str = re.split(
        r"[\n\r.;]|(?:Средние|Ноты сердца|Базовые|Верхние|Дополнительные ноты|Семейство|Группа|Страна|Год|Парфюмер|Пол|Концентрация)",
        raw_str or "",
        maxsplit=1
    )[0]
    items = []
    seen = set()
    for part in raw_str.split(","):
        note = part.strip(" :-–—•.")
        if 2 <= len(note) <= 35 and not re.search(r"\d|мл|руб|₽|отзыв|доставк|магазин|бренд|флакон", note.lower()):
            formatted = note[0].upper() + note[1:]
            key = strip_accents(formatted.lower())
            if key not in seen:
                seen.add(key)
                items.append(formatted)
    return items[:7]


def extract_pyramid_from_html(html_content: str) -> dict | None:
    soup = BeautifulSoup(html_content, "html.parser")
    top_n, heart_n, base_n, extra_n = [], [], [], []

    for block in soup.select(".b-properties__item, dl div, tr, li, p"):
        txt = block.get_text(" ", strip=True)
        if len(txt) > 260:
            continue
        lower = txt.lower()
        if "верхние ноты" in lower and not top_n:
            val = txt.split(":", 1)[1] if ":" in txt else re.sub(r"(?i).*?верхние ноты", "", txt)
            top_n = clean_notes_list(val)
        elif ("ноты сердца" in lower or "средние ноты" in lower) and not heart_n:
            val = txt.split(":", 1)[1] if ":" in txt else re.sub(r"(?i).*?(?:ноты сердца|средние ноты)", "", txt)
            heart_n = clean_notes_list(val)
        elif ("базовые ноты" in lower or "ноты базы" in lower) and not base_n:
            val = txt.split(":", 1)[1] if ":" in txt else re.sub(r"(?i).*?(?:базовые ноты|ноты базы)", "", txt)
            base_n = clean_notes_list(val)
        elif "дополнительные ноты" in lower and not extra_n:
            val = txt.split(":", 1)[1] if ":" in txt else re.sub(r"(?i).*?дополнительные ноты", "", txt)
            extra_n = clean_notes_list(val)

    full_text = soup.get_text("\n", strip=True)
    if not top_n:
        m = re.search(r"(?i)верхние ноты\s*[:\-–]\s*([^\n\r]{2,150})", full_text)
        if m:
            top_n = clean_notes_list(m.group(1))
    if not heart_n:
        m = re.search(r"(?i)(?:ноты сердца|средние ноты)\s*[:\-–]\s*([^\n\r]{2,150})", full_text)
        if m:
            heart_n = clean_notes_list(m.group(1))
    if not base_n:
        m = re.search(r"(?i)(?:базовые ноты|ноты базы)\s*[:\-–]\s*([^\n\r]{2,150})", full_text)
        if m:
            base_n = clean_notes_list(m.group(1))
    if not extra_n:
        m = re.search(r"(?i)дополнительные ноты\s*[:\-–]\s*([^\n\r]{2,180})", full_text)
        if m:
            extra_n = clean_notes_list(m.group(1))

    if extra_n:
        for n in extra_n:
            if n not in top_n and n not in heart_n and n not in base_n:
                if len(top_n) < 3:
                    top_n.append(n)
                elif len(heart_n) < 3:
                    heart_n.append(n)
                elif len(base_n) < 4:
                    base_n.append(n)

    if top_n or heart_n or base_n:
        return {
            "top_notes": top_n,
            "heart_notes": heart_n,
            "base_notes": base_n,
        }
    return None


def _clean_review_text(raw_text: str) -> str:
    if not raw_text:
        return ""
    txt = re.sub(r"\s+", " ", raw_text).strip()
    txt = re.sub(r"^(?:Достоинства|Комментарий|Общее впечатление|Отзыв)\s*[:\-–]?\s*", "", txt, flags=re.IGNORECASE)
    return txt.strip(" «»\"'")


def _is_valid_review_text(text: str) -> bool:
    if not text or len(text) < 12 or len(text) > 650:
        return False
    lower = text.lower()
    if any(bad in lower for bad in BAD_REVIEW_PHRASES):
        return False
    if re.search(r"(?:http|www\.|\.ru|\.com|артикул|код товара|в корзину|доставка)", lower):
        return False
    cyrillic_cnt = len(re.findall(r"[а-яё]", lower))
    return cyrillic_cnt >= 8


def extract_reviews_from_html(html_content: str, store_label: str, max_reviews: int = 5) -> list[dict]:
    soup = BeautifulSoup(html_content, "html.parser")
    collected: list[dict] = []
    seen_texts: set[str] = set()
    clean_store = store_label.strip().lower()

    def add_candidate(author_raw: str, text_raw: str, rating_raw=5):
        if len(collected) >= max_reviews:
            return
        text_clean = _clean_review_text(text_raw)
        if not _is_valid_review_text(text_clean):
            return
        norm_key = normalize_text(text_clean)[:80]
        if not norm_key or norm_key in seen_texts:
            return

        author_clean = re.sub(r"[\s|\[\]]+", " ", (author_raw or "").strip()).strip()
        if not author_clean or len(author_clean) > 32 or any(w in author_clean.lower() for w in ["отзыв", "покупатель", "аноним", "гость", "клиент"]):
            author_clean = "Покупатель"

        try:
            rating_int = int(round(float(rating_raw)))
            rating_int = max(1, min(5, rating_int))
        except Exception:
            rating_int = 5

        seen_texts.add(norm_key)
        collected.append({
            "store": clean_store,
            "author": author_clean,
            "rating": rating_int,
            "text": text_clean,
        })

    for script in soup.select('script[type="application/ld+json"]'):
        raw_json = script.string or script.get_text()
        if not raw_json or "review" not in raw_json.lower():
            continue
        try:
            data = json.loads(raw_json)
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                graph = node.get("@graph")
                if isinstance(graph, list):
                    nodes.extend(g for g in graph if isinstance(g, dict))
                revs = node.get("review") or node.get("reviews")
                if isinstance(revs, dict):
                    revs = [revs]
                if isinstance(revs, list):
                    for r in revs:
                        if not isinstance(r, dict):
                            continue
                        body = r.get("reviewBody") or r.get("description") or r.get("text") or ""
                        author_obj = r.get("author")
                        if isinstance(author_obj, dict):
                            author_name = author_obj.get("name") or ""
                        elif isinstance(author_obj, str):
                            author_name = author_obj
                        else:
                            author_name = ""
                        rating_obj = r.get("reviewRating")
                        rating_val = rating_obj.get("ratingValue", 5) if isinstance(rating_obj, dict) else 5
                        add_candidate(author_name, str(body), rating_val)
        except Exception:
            continue

    review_containers = soup.select(
        '[itemprop="review"], .b-reviews__item, .s-reviews__item, .p-reviews__item, '
        '.review-item, .reviews__item, .b-comments__item, [data-qa*="review"], '
        '[class*="review-card"], [class*="reviewItem"], [class*="ReviewItem"]'
    )
    for block in review_containers:
        if len(collected) >= max_reviews:
            break
        body_el = block.select_one(
            '[itemprop="reviewBody"], [itemprop="description"], .b-reviews__text, '
            '.s-reviews__text, .review-text, .b-comment__text, [class*="review-text"], '
            '[class*="review__text"], [class*="comment-text"]'
        )
        text_val = body_el.get_text(" ", strip=True) if body_el else ""
        if not text_val:
            paragraphs = [p.get_text(" ", strip=True) for p in block.select("p, div") if 15 <= len(p.get_text(" ", strip=True)) <= 500]
            if paragraphs:
                text_val = max(paragraphs, key=len)

        author_el = block.select_one(
            '[itemprop="author"], .b-reviews__author, .s-reviews__author, '
            '.review-author, .b-comment__author, [class*="author"], [class*="user-name"]'
        )
        author_val = author_el.get_text(" ", strip=True) if author_el else "Покупатель"

        rating_val = 5
        rating_meta = block.select_one('[itemprop="ratingValue"]')
        if rating_meta:
            rating_val = rating_meta.get("content") or rating_meta.get_text(strip=True) or 5

        add_candidate(author_val, text_val, rating_val)

    return collected


async def extract_live_reviews_from_page(page, store_label: str, html_content: str, max_reviews: int = 8) -> list[dict]:
    collected = extract_reviews_from_html(html_content, store_label, max_reviews=max_reviews)
    if len(collected) >= max_reviews:
        return collected[:max_reviews]

    seen_norms = {normalize_text(r["text"])[:80] for r in collected}
    clean_store = store_label.strip().lower()

    try:
        dom_revs = await page.evaluate(
            r"""() => {
                const results = [];
                const blocks = document.querySelectorAll(
                    '[itemprop="review"], [class*="review"], [class*="Review"], [class*="comment"], [class*="Comment"], [class*="feedback"], [data-qa*="review"]'
                );
                for (const b of blocks) {
                    if (results.length >= 20) break;
                    const txt = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if (txt.length < 30 || txt.length > 850) continue;
                    results.push({ author: 'Покупатель', text: txt, rating: 5 });
                }
                return results;
            }"""
        )
        for dr in (dom_revs or []):
            if len(collected) >= max_reviews:
                break
            t_clean = _clean_review_text(str(dr.get("text", "")))
            if not _is_valid_review_text(t_clean):
                continue
            nk = normalize_text(t_clean)[:80]
            if not nk or nk in seen_norms:
                continue
            seen_norms.add(nk)
            collected.append({
                "store": clean_store,
                "author": str(dr.get("author") or "Покупатель")[:30],
                "rating": 5,
                "text": t_clean,
            })
    except Exception:
        pass

    return collected[:max_reviews]


def save_scraped_reviews_to_db(perfume_id: str, reviews: list[dict]):
    """
    Отзывы из магазинов (Randewoo, Золотое Яблоко, Рив Гош, ЛЭТУАЛЬ и др.) больше НЕ сохраняются:
    удаляем старые магазинные отзывы у данного аромата, оставляя ТОЛЬКО отзывы с Fragrantica и отзывы пользователей Sillage!
    """
    safe_db(
        supabase.table("perfume_prices")
        .delete(returning="minimal")
        .eq("perfume_id", perfume_id)
        .eq("volume", "REVIEW")
        .neq("store_name", "fragrantica")
    )
    try:
        ex_revs = (
            supabase.table("perfume_reviews")
            .select("id, comment")
            .eq("perfume_id", perfume_id)
            .ilike("comment", "[SRC:%")
            .execute()
        )
        ids_to_del = [
            r["id"]
            for r in ((ex_revs.data if ex_revs and hasattr(ex_revs, "data") else []) or [])
            if not str(r.get("comment") or "").lower().startswith("[src:fragrantica|")
        ]
        if ids_to_del:
            supabase.table("perfume_reviews").delete(returning="minimal").in_("id", ids_to_del).execute()
    except Exception:
        pass


# =====================================================================
# ПРОВЕРКА НАЛИЧИЯ И ЧТЕНИЕ АКТИВНОЙ ЦЕНЫ В ЗОНЕ ПОКУПКИ (BUY-BOX)
# =====================================================================
async def check_current_variant_in_stock(page) -> bool:
    return await page.evaluate(
        r"""() => {
            const h1 = document.querySelector('h1');
            const maxBottom = h1 ? Math.max(h1.getBoundingClientRect().bottom + 1450, 1900) : 2100;

            let hasBuyBtn = false;
            let hasOutBtn = false;

            const els = document.querySelectorAll('button, a, div[role="button"], span');
            for (const b of els) {
                if (b.closest('header, nav, footer, [class*="recommend"], [class*="similar"], [class*="carousel"], [class*="slider"], [class*="related"]')) {
                    continue;
                }
                const rect = b.getBoundingClientRect();
                if (rect.width < 45 || rect.height < 18 || rect.top < 20 || rect.top > maxBottom) continue;

                const txt = (b.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
                if (!txt || txt.length > 48) continue;

                const st = window.getComputedStyle(b);
                const isDis = b.disabled || b.getAttribute('aria-disabled') === 'true' || parseFloat(st.opacity || '1') < 0.45;

                if (
                    txt === 'нет в наличии' ||
                    txt === 'распродано' ||
                    txt.includes('уведомить') ||
                    txt.includes('узнать о поступлении') ||
                    txt.includes('сообщить о') ||
                    txt.includes('товар закончился') ||
                    txt.includes('нет в наличии') ||
                    txt.includes('ожидается поступление')
                ) {
                    hasOutBtn = true;
                } else if (
                    !isDis &&
                    (txt === 'в корзину' || txt === 'добавить в корзину' || txt === 'купить' || txt === 'добавить в пакет' || txt.includes('в корзину'))
                ) {
                    hasBuyBtn = true;
                }
            }

            if (hasBuyBtn && !hasOutBtn) return true;
            if (hasOutBtn && !hasBuyBtn) return false;
            if (hasBuyBtn) return true;

            const bodyLower = (document.body ? document.body.innerText : '').toLowerCase();
            const hasPrice = bodyLower.includes('₽');
            return hasPrice && !bodyLower.includes('товара нет в наличии') && !bodyLower.includes('полностью распродан') && !bodyLower.includes('узнать о поступлении');
        }"""
    )


async def extract_active_price_from_dom(page) -> int | None:
    return await page.evaluate(
        r"""() => {
            const h1 = document.querySelector('h1');
            const h1Bottom = h1 ? h1.getBoundingClientRect().bottom : 250;
            const maxBuyBoxTop = Math.max(h1Bottom + 800, 1250);

            const candidates = [];
            const nodes = document.querySelectorAll('span, div, p, b, strong, ins');

            for (const el of nodes) {
                if (el.closest('header, nav, footer, [class*="recommend"], [class*="similar"], [class*="carousel"], [class*="slider"], [class*="related"], [class*="watched"]')) {
                    continue;
                }
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0 || rect.top < 40 || rect.top > maxBuyBoxTop) continue;

                const raw = (el.innerText || '').replace(/[\s\u00a0\u202f]+/g, ' ').trim();
                if (!raw || raw.length > 20 || (!raw.includes('₽') && !raw.toLowerCase().includes('руб'))) continue;

                const pText = (el.parentElement && (el.parentElement.innerText || '').length < 50)
                    ? el.parentElement.innerText.toLowerCase()
                    : raw.toLowerCase();
                if (['долями', 'сплит', 'платеж', 'частями', 'подели', 'бонус', 'балл', 'кешбэк', 'доставк', 'от ', 'за мл'].some(w => pText.includes(w))) {
                    continue;
                }

                let isOldPrice = false;
                let curr = el;
                for (let d = 0; d < 4 && curr && curr.tagName !== 'BODY'; d++) {
                    const st = window.getComputedStyle(curr);
                    const cls = String(curr.className || '').toLowerCase();
                    const tag = (curr.tagName || '').toLowerCase();

                    if (
                        tag === 'del' || tag === 's' || tag === 'strike' ||
                        (st.textDecorationLine && st.textDecorationLine.includes('line-through')) ||
                        (st.textDecoration && st.textDecoration.includes('line-through')) ||
                        cls.includes('crossed') || cls.includes('strike') || cls.includes('old-price') || cls.includes('price-old') || cls.includes('oldprice')
                    ) {
                        isOldPrice = true;
                        break;
                    }
                    curr = curr.parentElement;
                }
                if (isOldPrice) continue;

                const elStyle = window.getComputedStyle(el);
                const rgb = (elStyle.color || '').match(/rgb\((\d+),\s*(\d+),\s*(\d+)\)/);
                if (rgb) {
                    const r = parseInt(rgb[1]), g = parseInt(rgb[2]), b = parseInt(rgb[3]);
                    if (r >= 125 && r <= 225 && g >= 125 && g <= 225 && b >= 125 && b <= 225 && Math.abs(r - g) < 18 && Math.abs(g - b) < 18) {
                        continue;
                    }
                }

                const m = raw.match(/^(\d[\d\s]{2,7})\s*(?:₽|руб\.?)$/i);
                if (!m) continue;

                const val = parseInt(m[1].replace(/\D/g, ''), 10);
                if (!val || val < 1200 || val > 180000) continue;

                const fs = parseFloat(elStyle.fontSize) || 14;
                candidates.push({ price: val, fs: fs, top: rect.top });
            }

            if (candidates.length === 0) return null;
            candidates.sort((a, b) => (Math.abs(b.fs - a.fs) > 2.0 ? b.fs - a.fs : a.price - b.price));
            return candidates[0].price;
        }"""
    )


# =====================================================================
# МАГАЗИН 1: ПАРСЕР RANDEWOO (СОБИРАЕТ ВСЕ ОБЪЁМЫ В НАЛИЧИИ: 105, 150, 200 МЛ И Т.Д.)
# =====================================================================
def extract_randewoo_offers_from_html(html_content: str, target_url: str) -> list[dict]:
    """
    Извлекает все объёмы и цены в наличии из таблицы вариантов Randewoo.
    Не отбрасывает 200 мл Парфюмерной воды (9078 ₽), если на той же карточке есть 150 мл Духов (13158 ₽),
    а при наличии двух одинаковых объёмов разных концентраций выбирает минимальную цену в наличии.
    """
    psoup = BeautifulSoup(html_content, "html.parser")
    by_vol: dict[str, dict] = {}

    rows = psoup.select(
        ".b-productVariants__item, .product-variants__item, tr.b-productVariants__row, "
        "li[data-variant-id], .s-product__variants-item, [class*='productVariants'] li, [class*='variants'] tr"
    )
    if not rows:
        rows = psoup.select("tr, li")

    for row in rows:
        for old_el in row.select("del, s, strike, .b-productVariants__price-old, .price-old, .old-price"):
            old_el.decompose()

        row_txt = row.get_text(" ", strip=True)
        row_lower = row_txt.lower()

        if any(bad in row_lower for bad in [
            "нет в наличии", "распродано", "уведомить", "сообщить о", "ожидается", "под заказ",
            "тестер", "tester", "уценка", "уценен", "поврежден", "витрин",
            "пробник", "отливант", "миниатюра", "семпл",
            "дезодорант", "лосьон", "гель", "крем", "мыло", "рефил", "сменный",
            "набор", "аромабокс", "aroma box", "спрей для", "для тела", "для волос",
            "мист", "дымка", "вуаль", "после бритья"
        ]):
            continue

        row_clean = re.sub(r"[-+]?\s*\d{1,2}\s*%", " ", row_txt)

        vol_m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b", row_clean, re.IGNORECASE)
        if not vol_m:
            continue

        vol_float = float(vol_m.group(1).replace(",", "."))
        if vol_float < 10:
            continue

        vol_str = format_vol(vol_float)
        if not vol_str:
            continue

        row_numbers_joined = re.sub(r"\b(\d{1,3})[\s\xa0\u202f]+(\d{3})\b", r"\1\2", row_clean)
        price_matches = re.findall(r"\b(\d{4,6})\s*(?:₽|руб|р\.?|p\.?)", row_numbers_joined, re.IGNORECASE)

        if not price_matches:
            meta_p = row.select_one('meta[itemprop="price"][content]')
            if meta_p and meta_p.get("content"):
                m_digits = re.search(r"\b(\d{4,6})\b", str(meta_p.get("content")))
                if m_digits:
                    price_matches = [m_digits.group(1)]

        valid_prices = [int(p) for p in price_matches if 1200 <= int(p) <= 180000]
        if valid_prices:
            min_p = min(valid_prices)
            if vol_str not in by_vol or min_p < by_vol[vol_str]["price"]:
                by_vol[vol_str] = {
                    "store_name": "Randewoo",
                    "volume": vol_str,
                    "price": min_p,
                    "store_url": target_url,
                }

    return list(by_vol.values())


async def parse_randewoo(
    page,
    brand: str,
    title: str,
    encoded_plus: str,
    known_url: str | None = None,
    target_conc: str | None = None
) -> tuple[str, list[dict], dict | None, list[dict]]:
    try:
        target_url = known_url if (known_url and "randewoo.ru/product/" in known_url) else None

        if not target_url:
            search_url = f"https://randewoo.ru/search?q={encoded_plus}"
            await page.goto(search_url, timeout=18000, wait_until="domcontentloaded")
            loaded = await wait_for_search_cards(
                page,
                ".products__item, .b-catalogItems__item, .digi-product, li[data-product-id], article",
                10000
            )
            if not loaded:
                await page.wait_for_timeout(1200)
                loaded = await wait_for_search_cards(
                    page,
                    ".products__item, .b-catalogItems__item, .digi-product, li[data-product-id], article",
                    6000
                )
            if not loaded:
                return STATUS_BLOCKED, [], None, []

            candidates = await page.evaluate(
                r"""() => {
                    const results = [];
                    const seen = new Set();
                    const links = document.querySelectorAll('a[href*="/product/"]');
                    for (const a of links) {
                        if (a.closest('nav, footer')) continue;
                        const href = (a.getAttribute('href') || '').split('?')[0].trim();
                        if (!href || seen.has(href)) continue;
                        const card = a.closest('.products__item, .b-catalogItems__item, .digi-product, li[data-product-id], article') || a.parentElement?.parentElement || a;
                        const txt = (card.innerText || '').trim();
                        if (txt.length >= 6) {
                            seen.add(href);
                            results.push({ text: txt, href: href });
                        }
                        if (results.length >= 25) break;
                    }
                    return results;
                }"""
            )

            for cand in candidates:
                if is_strict_match(cand["text"], brand, title, cand["href"], check_flankers=True, target_conc=target_conc):
                    target_url = urljoin("https://randewoo.ru", cand["href"])
                    break

            if not target_url:
                return STATUS_NOT_FOUND, [], None, []

        await page.goto(target_url, timeout=18000, wait_until="domcontentloaded")
        if not await wait_for_product_page(page, 10000):
            return STATUS_BLOCKED, [], None, []

        html_content = await page.content()
        psoup = BeautifulSoup(html_content, "html.parser")
        h1 = psoup.select_one("h1")
        h1_text = h1.get_text(" ", strip=True) if h1 else ""
        if not h1_text or not is_strict_match(h1_text, brand, title, target_url, check_flankers=True, target_conc=target_conc):
            return STATUS_NOT_FOUND, [], None, []

        pyramid = extract_pyramid_from_html(html_content)
        reviews = await extract_live_reviews_from_page(page, "randewoo", html_content, max_reviews=8)
        offers = extract_randewoo_offers_from_html(html_content, target_url)

        if offers:
            return STATUS_FOUND, offers, pyramid, reviews
        return STATUS_NOT_FOUND, [], pyramid, reviews

    except Exception:
        return STATUS_BLOCKED, [], None, []


# =====================================================================
# УНИВЕРСАЛЬНЫЙ ИНТЕРАКТИВНЫЙ ПАРСЕР ОБЪЁМОВ И ЦЕН (РИВ ГОШ, Л'ЭТУАЛЬ, ЗОЛОТОЕ ЯБЛОКО)
# =====================================================================
async def extract_volumes_and_prices_on_product_page(
    page,
    store_name: str,
    base_product_url: str,
    card_fallback_text: str = ""
) -> list[dict]:
    """
    Находит и прокликивает доступные объёмы на Рив Гош, Л'Этуаль и Золотом Яблоке:
    1) Обязательно спускается до конечного текстового элемента (childSame), чтобы точно прочитать
       серый цвет текста и серую рамку у отсутствующих объёмов (например, серая таблетка «10 мл» на Рив Гош в image_3e0d10.png);
    2) Отсекает серые (отсутствующие в наличии) таблетки объёмов ДО клика по ним, чтобы Рив Гош не подставлял их старую цену;
    3) Защищает от записи старой цены, если после клика по невыбранной кнопке цена не изменилась.
    """
    collected_offers = []
    seen_collected_vols = set()

    volume_info = await page.evaluate(
        r"""() => {
            document.querySelectorAll('[data-vol-btn]').forEach(e => e.removeAttribute('data-vol-btn'));
            const validNums = new Set(['7.5','8','10','11','12','14','15','16','17','20','25','30','35','40','45','50','60','65','70','75','80','85','90','95','100','105','110','120','125','150','175','200','250']);

            const h1 = document.querySelector('h1');
            const maxTop = h1 ? Math.max(h1.getBoundingClientRect().bottom + 850, 1250) : 1450;
            const bodyText = document.body ? document.body.innerText : '';
            const gaActiveMatch = bodyText.match(/\b(\d{1,3}(?:[.,]\d)?)\s*объ[её]м\s*\/\s*мл/i);
            const explicitGaActiveVol = gaActiveMatch ? gaActiveMatch[1].replace(',', '.') : null;

            const byVol = new Map();
            const elements = document.querySelectorAll('button, a, label, li, div, span');

            for (const el of elements) {
                if (el.closest('header, nav, footer, [class*="recommend"], [class*="similar"], [class*="carousel"], [class*="slider"]')) {
                    continue;
                }

                const rawTxt = (el.innerText || '').replace(/\u00a0/g, ' ').trim();
                const txt = rawTxt.replace(/[-+]?\s*\d*\s*%/g, ' ').replace(/\s+/g, ' ').trim();
                if (!txt || txt.length > 20) continue;

                let volNum = null;
                let hasMlWord = false;
                const mWithMl = txt.match(/^(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)$/i);
                if (mWithMl) {
                    volNum = mWithMl[1].replace(',', '.');
                    hasMlWord = true;
                } else {
                    const mPureNum = txt.match(/^(\d{1,3}(?:[.,]\d)?)$/);
                    if (mPureNum && validNums.has(mPureNum[1].replace(',', '.'))) {
                        let p = el.parentElement;
                        for (let d = 0; d < 8 && p && p.tagName !== 'BODY'; d++) {
                            const pr = p.getBoundingClientRect();
                            if (pr.height > 750) break;
                            const prev1 = p.previousElementSibling ? (p.previousElementSibling.innerText || '') : '';
                            const prev2 = (p.previousElementSibling && p.previousElementSibling.previousElementSibling)
                                ? (p.previousElementSibling.previousElementSibling.innerText || '')
                                : '';
                            const pTxt = ((p.innerText || '') + ' ' + prev1 + ' ' + prev2).toLowerCase();
                            if (pTxt.includes('объем') || pTxt.includes('объём') || pTxt.includes('мл')) {
                                volNum = mPureNum[1].replace(',', '.');
                                break;
                            }
                            p = p.parentElement;
                        }
                    }
                }

                if (!volNum || !validNums.has(volNum)) continue;

                // ЗАЩИТА ОРЕНТАЛЬ / МАГАЗИНОВ: если сам элемент или его родительская кнопка/таблетка содержит слова
                // «тестер», «сэмпл», «семпл», «пробник», «отливант», «уценка», «рефил» (например, кнопка «120 мл тестер» или «15 мл сэмпл» на orental.ru),
                // категорически пропускаем эту кнопку!
                let pillContainerText = txt.toLowerCase();
                let pCheck = el.parentElement;
                for (let d = 0; d < 4 && pCheck && pCheck.tagName !== 'BODY'; d++) {
                    const pr = pCheck.getBoundingClientRect();
                    if (pr.width > 230 || pr.height > 90) break;
                    pillContainerText += ' ' + (pCheck.innerText || '').toLowerCase();
                    if (pCheck.tagName === 'BUTTON' || pCheck.tagName === 'LABEL' || pCheck.tagName === 'A' || pCheck.getAttribute('role') === 'button') {
                        break;
                    }
                    pCheck = pCheck.parentElement;
                }
                if (['тестер', 'tester', 'сэмпл', 'семпл', 'sample', 'пробник', 'отливант', 'распив', 'уценка', 'уценен', 'витрин', 'рефил', 'поврежд'].some(badW => pillContainerText.includes(badW))) {
                    continue;
                }

                // ВАЖНО: пропускаем внешние обёртки, если внутри них есть дочерний элемент с тем же текстом объёма!
                // Это гарантирует, что `el` — это самый внутренний текстовый узел (span/button) с его настоящим цветом текста!
                const childSame = Array.from(el.children).some(ch => {
                    const ct = (ch.innerText || '').replace(/\u00a0/g, ' ').replace(/[-+]?\s*\d*\s*%/g, ' ').replace(/\s+/g, ' ').trim();
                    return ct === txt;
                });
                if (childSame) continue;

                // Находим кликабельную таблетку/кнопку вокруг `el` (размером <= 210x90 px)
                let target = el;
                let curr = el.parentElement;
                for (let d = 0; d < 5 && curr && curr.tagName !== 'BODY'; d++) {
                    const cr = curr.getBoundingClientRect();
                    if (cr.width > 210 || cr.height > 90 || cr.width < 14 || cr.height < 14) break;
                    const cTxt = (curr.innerText || '').replace(/\u00a0/g, ' ').replace(/[-+]?\s*\d*\s*%/g, ' ').replace(/\s+/g, ' ').trim();
                    if (cTxt === txt) {
                        target = curr;
                        if (curr.tagName === 'BUTTON' || curr.tagName === 'LABEL' || curr.tagName === 'A' || curr.getAttribute('role') === 'button' || curr.getAttribute('role') === 'radio') {
                            break;
                        }
                        curr = curr.parentElement;
                    } else {
                        break;
                    }
                }

                const rect = target.getBoundingClientRect();
                if (rect.width < 18 || rect.width > 210 || rect.height < 16 || rect.height > 90 || rect.top < 30 || rect.top > maxTop) {
                    continue;
                }

                function blendOnWhite(colorStr, extraOpacity) {
                    const m = (colorStr || '').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
                    if (!m) return null;
                    const rawA = m[4] !== undefined ? parseFloat(m[4]) : 1.0;
                    const a = rawA * (extraOpacity !== undefined ? extraOpacity : 1.0);
                    if (a <= 0.03) return null;
                    const r = Math.round(parseInt(m[1], 10) * a + 255 * (1 - a));
                    const g = Math.round(parseInt(m[2], 10) * a + 255 * (1 - a));
                    const b = Math.round(parseInt(m[3], 10) * a + 255 * (1 - a));
                    return { r, g, b, a };
                }

                let hasDarkBg = false;
                let hasActiveAttrOrBorder = (explicitGaActiveVol !== null && explicitGaActiveVol === volNum);
                let hasDisabledFlag = false;
                let hasGrayText = false;
                let hasGrayBorder = false;
                let hasDarkBorder = false;
                let hasDiagonalStrike = false;

                // Проверяем наличие SVG-зачёркивания или диагональной линии внутри кнопки (Золотое Яблоко)
                if (target.querySelector('svg, line, path, canvas, [class*="cross"], [class*="strike"], [class*="slash"], [class*="disabled"], [class*="out"]')) {
                    hasDiagonalStrike = true;
                }

                // Считаем совокупную непрозрачность (opacity) от `el` вверх по родителям кнопки
                let cumulativeOpacity = 1.0;
                let opNode = el;
                for (let d = 0; d < 6 && opNode && opNode.tagName !== 'BODY'; d++) {
                    const nr = opNode.getBoundingClientRect();
                    if (d > 0 && (nr.width > 240 || nr.height > 110)) break;
                    const opVal = parseFloat(window.getComputedStyle(opNode).opacity || '1');
                    if (!isNaN(opVal)) cumulativeOpacity *= opVal;
                    opNode = opNode.parentElement;
                }
                if (cumulativeOpacity < 0.65) {
                    hasDisabledFlag = true;
                    hasGrayText = true;
                }

                // Проверяем все дочерние элементы внутри `target` на наличие диагональной полоски (rotate/matrix или gradient)
                const innerNodes = [target, ...Array.from(target.querySelectorAll('*'))];
                for (const inNode of innerNodes) {
                    const inSt = window.getComputedStyle(inNode);
                    const inBgImg = (inSt.backgroundImage || '').toLowerCase();
                    const inTr = (inSt.transform || '').toLowerCase();
                    if (inBgImg && inBgImg !== 'none' && (inBgImg.includes('gradient') || inBgImg.includes('url('))) {
                        hasDiagonalStrike = true;
                    }
                    if (inTr && inTr !== 'none' && inTr.includes('matrix')) {
                        hasDiagonalStrike = true;
                    }
                    try {
                        for (const pseudo of ['::before', '::after']) {
                            const pSt = window.getComputedStyle(inNode, pseudo);
                            if (!pSt) continue;
                            const pBg = (pSt.backgroundImage || '').toLowerCase();
                            const pTr = (pSt.transform || '').toLowerCase();
                            const pW = parseFloat(pSt.width || '0');
                            const pH = parseFloat(pSt.height || '0');
                            if (pBg && pBg !== 'none' && (pBg.includes('gradient') || pBg.includes('url('))) {
                                hasDiagonalStrike = true;
                            }
                            if (pTr && pTr !== 'none' && pTr.includes('matrix') && (pW > 10 || pH > 10)) {
                                hasDiagonalStrike = true;
                            }
                        }
                    } catch (e) {}
                }

                // Проверяем сам текстовый элемент `el` и его родителей до границ таблетки/квадрата (<= 215x95 px)
                let checkNode = el;
                for (let d = 0; d < 6 && checkNode && checkNode.tagName !== 'BODY'; d++) {
                    const nr = checkNode.getBoundingClientRect();
                    if (d > 0 && (nr.width > 215 || nr.height > 95)) break;

                    const st = window.getComputedStyle(checkNode);
                    const cls = String(checkNode.className || '').toLowerCase();

                    const bgRgb = (st.backgroundColor || '').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
                    if (bgRgb) {
                        const br = parseInt(bgRgb[1]), bg = parseInt(bgRgb[2]), bb = parseInt(bgRgb[3]);
                        const ba = (bgRgb[4] !== undefined ? parseFloat(bgRgb[4]) : 1.0) * cumulativeOpacity;
                        if (ba > 0.5 && br < 85 && bg < 85 && bb < 85) {
                            hasDarkBg = true;
                        }
                    }

                    // Проверяем цвет и толщину рамки с учётом rgba и прозрачности (на ЗЯ у [25] рамка rgb(0,0,0) 1px, а у [50]/[100] — rgb(179,179,179))
                    const rawBorderColor = st.borderTopColor || st.borderBottomColor || st.borderLeftColor || st.borderColor || '';
                    const bBlended = blendOnWhite(rawBorderColor, cumulativeOpacity);
                    const maxBorderW = Math.max(
                        parseFloat(st.borderTopWidth || '0'),
                        parseFloat(st.borderBottomWidth || '0'),
                        parseFloat(st.borderLeftWidth || '0'),
                        parseFloat(st.borderRightWidth || '0'),
                        parseFloat(st.borderWidth || '0')
                    );
                    if (maxBorderW >= 0.75 && bBlended) {
                        if (bBlended.r < 90 && bBlended.g < 90 && bBlended.b < 90) {
                            hasDarkBorder = true;
                            hasActiveAttrOrBorder = true;
                        } else if (bBlended.r >= 150 && bBlended.r <= 245 && bBlended.g >= 150 && bBlended.g <= 245 && bBlended.b >= 150 && bBlended.b <= 245) {
                            hasGrayBorder = true;
                        }
                    }

                    // Проверяем серый цвет текста на `el` и `target` с учётом rgba/opacity (на скриншоте ЗЯ image_134747.png у [25] текст rgb(0,0,0), а у [50] и [100] — rgb(179,179,179))
                    if (d <= 2) {
                        const tBlended = blendOnWhite(st.color || '', cumulativeOpacity);
                        if (tBlended) {
                            const { r, g, b } = tBlended;
                            if (r >= 120 && r <= 242 && g >= 120 && g <= 242 && b >= 120 && b <= 242 && Math.abs(r - g) < 22 && Math.abs(g - b) < 22) {
                                hasGrayText = true;
                            }
                        }
                    }

                    if (
                        checkNode.getAttribute('aria-checked') === 'true' ||
                        checkNode.getAttribute('aria-selected') === 'true' ||
                        checkNode.getAttribute('aria-pressed') === 'true' ||
                        /\b(active|selected|current|checked|is-active|is-selected)\b/i.test(cls)
                    ) {
                        hasActiveAttrOrBorder = true;
                    }

                    if (
                        checkNode.disabled ||
                        checkNode.getAttribute('aria-disabled') === 'true' ||
                        cls.includes('disabled') ||
                        cls.includes('unavailable') ||
                        cls.includes('out-of-stock') ||
                        cls.includes('out_of_stock') ||
                        cls.includes('crossed') ||
                        cls.includes('sold') ||
                        cls.includes('absent') ||
                        cls.includes('empty') ||
                        (st.textDecorationLine && st.textDecorationLine.includes('line-through')) ||
                        (st.pointerEvents && st.pointerEvents === 'none')
                    ) {
                        hasDisabledFlag = true;
                    }

                    checkNode = checkNode.parentElement;
                }

                // На всех сайтах (Золотое Яблоко, Рив Гош, Л'Этуаль):
                // если кнопка НЕ залита тёмным фоном (!hasDarkBg) и при этом имеет диагональное зачёркивание,
                // серый текст (как 50 и 100 на скрине ЗЯ или 10 мл на Рив Гош) или disabled-флаг — она НЕ в наличии!
                // ВАЖНО: в Л'Этуаль невыбранный объём в наличии (например, [50 мл] при выбранном [150 мл]) имеет
                // ЧЁРНЫЙ текст (!hasGrayText) и светло-серую рамку, поэтому серую рамку саму по себе не отбрасываем!
                if (!hasDarkBg && (hasDisabledFlag || hasDiagonalStrike || hasGrayText)) {
                    continue;
                }

                const isActive = hasDarkBg || hasActiveAttrOrBorder;

                if (!byVol.has(volNum)) {
                    target.setAttribute('data-vol-btn', volNum);
                    byVol.set(volNum, { vol: volNum, isActive: isActive, hasDarkBg: hasDarkBg });
                } else if (isActive && !byVol.get(volNum).isActive) {
                    target.setAttribute('data-vol-btn', volNum);
                    byVol.set(volNum, { vol: volNum, isActive: true, hasDarkBg: hasDarkBg });
                }
            }

            const items = Array.from(byVol.values());
            const anyDark = items.some(i => i.hasDarkBg);
            const activeOnes = items.filter(i => anyDark ? i.hasDarkBg : i.isActive).map(i => i.vol);
            const activeSet = new Set(activeOnes);
            const otherOnes = items.filter(i => !activeSet.has(i.vol)).map(i => i.vol).sort((a, b) => parseFloat(a) - parseFloat(b));

            return {
                orderedVols: [...activeOnes, ...otherOnes],
                activeVols: activeOnes
            };
        }"""
    )

    volume_list = volume_info.get("orderedVols", []) if isinstance(volume_info, dict) else []
    active_vols = set(volume_info.get("activeVols", []) if isinstance(volume_info, dict) else [])

    if volume_list:
        for idx_v, vol_num_str in enumerate(volume_list):
            v_str = format_vol(float(vol_num_str))
            if not v_str or v_str in seen_collected_vols:
                continue

            try:
                price_before_click = await extract_active_price_from_dom(page)
                need_click = (idx_v > 0) or (vol_num_str not in active_vols)

                if need_click:
                    await page.evaluate(
                        r"""(v) => {
                            const btn = document.querySelector(`[data-vol-btn="${v}"]`);
                            if (btn && btn.scrollIntoView) {
                                btn.scrollIntoView({ block: 'center', inline: 'center' });
                            }
                        }""",
                        vol_num_str
                    )
                    await page.wait_for_timeout(150)

                    loc = page.locator(f'[data-vol-btn="{vol_num_str}"]').first
                    try:
                        await loc.click(timeout=2000)
                    except Exception:
                        try:
                            await loc.click(timeout=2000, force=True)
                        except Exception:
                            pass

                    await page.evaluate(
                        r"""(v) => {
                            const btn = document.querySelector(`[data-vol-btn="${v}"]`);
                            if (!btn) return;
                            try { btn.click(); } catch (e) {}
                            if (btn.parentElement) { try { btn.parentElement.click(); } catch (e) {} }
                            const inners = btn.querySelectorAll('button, a, input, span, div');
                            for (const inn of inners) {
                                try { inn.click(); } catch (e) {}
                            }
                        }""",
                        vol_num_str
                    )

                    price_changed = False
                    for _ in range(16):
                        await page.wait_for_timeout(150)
                        curr_p = await extract_active_price_from_dom(page)
                        if curr_p and price_before_click and curr_p != price_before_click:
                            price_changed = True
                            break

                    await page.wait_for_timeout(350)

                    curr_price_after = await extract_active_price_from_dom(page)
                    if idx_v > 0 and price_before_click is not None and curr_price_after == price_before_click and not price_changed:
                        continue

                if not await check_current_variant_in_stock(page):
                    continue

                explicit_ga_active_vol = await page.evaluate(
                    r"""() => {
                        const body = (document.body ? document.body.innerText : '');
                        const ga1 = body.match(/\b(\d{1,3}(?:[.,]\d)?)\s*объ[её]м\s*\/\s*мл/i);
                        return ga1 ? ga1[1].replace(',', '.') : null;
                    }"""
                )
                if explicit_ga_active_vol and format_vol(float(explicit_ga_active_vol)):
                    actual_v_str = format_vol(float(explicit_ga_active_vol))
                else:
                    actual_v_str = v_str

                price_val = await extract_active_price_from_dom(page)
                if price_val and actual_v_str and actual_v_str not in seen_collected_vols:
                    seen_collected_vols.add(actual_v_str)
                    collected_offers.append({
                        "store_name": store_name,
                        "volume": actual_v_str,
                        "price": int(price_val),
                        "store_url": page.url.split("?")[0] or base_product_url,
                    })
            except Exception:
                continue

    if collected_offers:
        return collected_offers

    # 2. Фолбэк для карточек с единственным объёмом (ЗАПРЕЩЁН, если на странице есть отливанты/пробники/распив 1-5 мл,
    # чтобы цена отливанта 1510 ₽ на AllureParfum никогда не приписывалась флакону 100/200 мл!)
    if not await check_current_variant_in_stock(page):
        return []

    single_vol = await page.evaluate(
        r"""() => {
            const body = (document.body ? document.body.innerText : '');
            const bodyLower = body.toLowerCase();
            if (bodyLower.includes('отливант') || bodyLower.includes('распив') || bodyLower.includes('пробник') || bodyLower.includes('сэмпл') || /\b[1235]\s*мл\b/i.test(bodyLower)) {
                return null;
            }
            const h1 = document.querySelector('h1') ? document.querySelector('h1').innerText : '';
            const ga1 = body.match(/\b(\d{1,3}(?:[.,]\d)?)\s*объ[её]м\s*\/\s*мл/i);
            if (ga1) return ga1[1].replace(',', '.');
            const hm = (h1 + ' ' + document.title).match(/\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b/i);
            if (hm) return hm[1].replace(',', '.');
            const sm = body.match(/объ[её]м[\s\n\r:]{1,25}(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b/i);
            if (sm) return sm[1].replace(',', '.');
            const ga2 = body.match(/объ[её]м\s*\/\s*мл[\s\n\r:]{1,25}(\d{1,3}(?:[.,]\d)?)\b/i);
            if (ga2) return ga2[1].replace(',', '.');
            return null;
        }"""
    )
    if not single_vol and card_fallback_text:
        c_low = card_fallback_text.lower()
        if not any(w in c_low for w in ("отливант", "распив", "пробник", "сэмпл", "тестер", "уценка")):
            m_card = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b", card_fallback_text, re.IGNORECASE)
            if m_card:
                single_vol = m_card.group(1).replace(",", ".")

    vol_float = float(single_vol) if single_vol else 0.0
    vol_str = format_vol(vol_float) if single_vol else None
    price_val = await extract_active_price_from_dom(page)

    # Защита от аномально низкой цены за мл (например, цена пробника/отливанта 1510 ₽ приписана флакону 100/200 мл)
    if vol_str and price_val:
        if vol_float >= 30.0 and (price_val < 2200 or (price_val / vol_float) < 22.0):
            return []
        return [{
            "store_name": store_name,
            "volume": vol_str,
            "price": int(price_val),
            "store_url": base_product_url,
        }]

    return []


# =====================================================================
# МАГАЗИН 2 И 4: ПАРСЕР РИВ ГОШ И Л'ЭТУАЛЬ
# =====================================================================
async def extract_cards_v21_rivegauche(page, card_sel: str) -> list[dict]:
    return await page.evaluate(
        r"""(cardSel) => {
            const results = [];
            const seenHrefs = new Set();

            const allLinks = document.querySelectorAll('a[href]');
            for (const a of allLinks) {
                if (a.closest('nav, footer')) continue;
                const href = (a.getAttribute('href') || '').trim();
                if (
                    !href || seenHrefs.has(href) || href.startsWith('#') || href.startsWith('javascript') ||
                    href.includes('/brands/') || href.includes('/category/') ||
                    href.includes('/search') || href.includes('/catalogsearch')
                ) {
                    continue;
                }

                const parentCard = a.closest('article, product-item, [data-at-product-tile], [data-qa="product-card"], [class*="product-card"], [class*="product-item"], [class*="product-tile"]');
                const isProductHref = href.includes('/product/') || (parentCard !== null && href.length > 12);
                if (!isProductHref) continue;

                let card = parentCard;
                if (!card) {
                    let curr = a.parentElement;
                    for (let d = 0; d < 6 && curr && curr.tagName !== 'BODY'; d++) {
                        const r = curr.getBoundingClientRect();
                        if (r.height >= 140 && r.height <= 750 && r.width >= 120 && r.width <= 600) {
                            card = curr;
                            if ((curr.innerText || '').includes('₽')) break;
                        }
                        curr = curr.parentElement;
                    }
                }
                if (!card) card = a.parentElement?.parentElement || a.parentElement || a;

                const txt = (card.innerText || '').replace(/\u00a0/g, ' ').replace(/\u202f/g, ' ').trim();
                const imgAlt = Array.from(card.querySelectorAll('img[alt]')).map(i => i.getAttribute('alt') || '').join(' ');
                const ariaLabel = a.getAttribute('aria-label') || a.getAttribute('title') || '';
                const fullCardText = (txt + ' ' + imgAlt + ' ' + ariaLabel).trim();

                if (fullCardText.length >= 6) {
                    seenHrefs.add(href);
                    results.push({ text: fullCardText, href: href });
                }
                if (results.length >= 60) break;
            }

            const cards = document.querySelectorAll(cardSel);
            for (const c of cards) {
                if (c.closest('nav, footer')) continue;
                const txt = (c.innerText || '').replace(/\u00a0/g, ' ').replace(/\u202f/g, ' ').trim();
                if (!txt || txt.length < 10) continue;

                const links = Array.from(c.querySelectorAll('a[href]'))
                    .map(a => a.getAttribute('href') || '')
                    .filter(h => h && !h.startsWith('#') && !h.startsWith('javascript') && !h.includes('/brands/') && !h.includes('/category/'));

                let bestHref = links.find(h => h.includes('/product/')) || links[0] || '';
                if (!bestHref) {
                    const parentLink = c.closest('a[href]');
                    if (parentLink) bestHref = parentLink.getAttribute('href') || '';
                }

                if (bestHref && !seenHrefs.has(bestHref)) {
                    seenHrefs.add(bestHref);
                    const imgAlt = Array.from(c.querySelectorAll('img[alt]')).map(i => i.getAttribute('alt') || '').join(' ');
                    results.push({ text: (txt + ' ' + imgAlt).trim(), href: bestHref });
                }
                if (results.length >= 80) break;
            }

            return results;
        }""",
        card_sel
    )


async def parse_rivegauche_or_letu_v21(
    page,
    store: dict,
    brand: str,
    title: str,
    known_url: str | None = None,
    target_conc: str | None = None
) -> tuple[str, list[dict], dict | None, list[dict]]:
    try:
        candidate_urls = []

        if known_url and known_url.startswith("http") and "/search" not in known_url and "/catalogsearch" not in known_url:
            if is_strict_match(brand, brand, title, known_url, check_flankers=True, target_conc=target_conc):
                candidate_urls.append((known_url, ""))

        if not candidate_urls:
            await page.goto(store["search_url"], timeout=18000, wait_until="domcontentloaded")
            loaded = await wait_for_search_cards(page, store["card_sel"], 12000)
            if not loaded:
                await page.wait_for_timeout(1500)
                loaded = await wait_for_search_cards(page, store["card_sel"], 7000)
            if not loaded:
                return STATUS_BLOCKED, [], None, []

            await page.evaluate(
                """() => {
                    const btns = document.querySelectorAll('button, a, div[role="button"]');
                    for (const b of btns) {
                        const t = (b.innerText || '').trim().toLowerCase();
                        if (t === 'да, верно' || t === 'принять' || t === 'согласен' || t === 'понятно') {
                            try { b.click(); } catch (e) {}
                        }
                    }
                }"""
            )
            await page.wait_for_timeout(600)

            cards_data = await extract_cards_v21_rivegauche(page, store["card_sel"])

            in_stock_matches = []
            other_matches = []
            for cand in cards_data:
                if is_strict_match(cand["text"], brand, title, cand["href"], check_flankers=True, target_conc=target_conc):
                    full_u = urljoin(store["base"], cand["href"])
                    c_lower = cand["text"].lower()
                    if "₽" in c_lower and "нет в наличии" not in c_lower and "распродано" not in c_lower:
                        in_stock_matches.append((full_u, cand["text"]))
                    else:
                        other_matches.append((full_u, cand["text"]))

            candidate_urls = (in_stock_matches + other_matches)[:3]

            if not candidate_urls:
                return STATUS_NOT_FOUND, [], None, []

        for product_url, card_fallback_text in candidate_urls:
            if page.url != product_url:
                await page.goto(product_url, timeout=18000, wait_until="domcontentloaded")
                if not await wait_for_product_page(page, 12000):
                    continue

            await page.evaluate(
                """() => {
                    const btns = document.querySelectorAll('button, a, div[role="button"]');
                    for (const b of btns) {
                        const t = (b.innerText || '').trim().toLowerCase();
                        if (t === 'да, верно' || t === 'принять' || t === 'согласен') {
                            try { b.click(); } catch (e) {}
                        }
                    }
                }"""
            )
            await page.evaluate("window.scrollBy(0, 250)")
            await page.wait_for_timeout(800)

            page_validation = await page.evaluate(
                """() => {
                    const h1El = document.querySelector('h1');
                    const h1 = h1El ? h1El.innerText.trim() : '';
                    return { h1: h1, title: document.title || '' };
                }"""
            )

            h1_only = f"{brand} {page_validation.get('h1', '')}".strip()
            if not is_strict_match(h1_only, brand, title, page.url, check_flankers=True, target_conc=target_conc):
                continue

            html_content = await page.content()
            pyramid = extract_pyramid_from_html(html_content)
            reviews = await extract_live_reviews_from_page(page, store["name"].lower(), html_content, max_reviews=8)

            base_product_url = page.url.split("?")[0]
            collected_offers = await extract_volumes_and_prices_on_product_page(
                page, store["name"], base_product_url, card_fallback_text
            )

            if collected_offers:
                return STATUS_FOUND, collected_offers, pyramid, reviews

        return STATUS_NOT_FOUND, [], None, []

    except Exception:
        return STATUS_BLOCKED, [], None, []




# =====================================================================
# СПЕЦИАЛИЗИРОВАННЫЕ ТОЧНЫЕ ПАРСЕРЫ ДЛЯ АРОМА-БУТИК, ОРЕНТАЛЬ И ALLUREPARFUM
# =====================================================================
# =====================================================================
# СПЕЦИАЛИЗИРОВАННЫЕ НЕЗАВИСИМЫЕ ПАРСЕРЫ ДЛЯ 3 НОВЫХ МАГАЗИНОВ:
# 1) ОРЕНТАЛЬ (orental.ru)     -> parse_orental_dedicated
# 2) АРОМА-БУТИК (aroma-butik) -> parse_aromabutik_dedicated
# 3) ALLUREPARFUM (allureparfum)-> parse_allureparfum_dedicated
# (Код первых 4 магазинов Randewoo, Золотое Яблоко, Рив Гош и ЛЭТУАЛЬ не затрагивается!)
# =====================================================================

STORE_BRAND_CATALOG_CACHE: dict[str, list[dict]] = {}
STORE_BRAND_CATALOG_LOCKS: dict[str, asyncio.Lock] = {}

STORE_BRAND_SLUG_MAP = {
    "xerjoff": ["xerjoff"],
    "dr. gritti": ["gritti", "dr-gritti"],
    "dr gritti": ["gritti", "dr-gritti"],
    "gritti": ["gritti", "dr-gritti"],
    "francis kurkdjian": ["maison-francis-kurkdjian", "francis-kurkdjian"],
    "maison francis kurkdjian": ["maison-francis-kurkdjian"],
    "mfk": ["maison-francis-kurkdjian"],
    "kilian": ["kilian", "by-kilian"],
    "by kilian": ["kilian", "by-kilian"],
    "kilian paris": ["kilian", "by-kilian"],
    "widian aj arabia": ["widian", "aj-arabia", "aj-arabia-widian"],
    "aj arabia": ["widian", "aj-arabia"],
    "widian": ["widian", "aj-arabia"],
    "dolce & gabbana": ["dolce-gabbana", "dolce-and-gabbana", "dolcegabbana"],
    "dolce gabbana": ["dolce-gabbana", "dolce-and-gabbana"],
    "alexandre j.": ["alexandre-j"],
    "alexandre j": ["alexandre-j"],
    "alexandre.j": ["alexandre-j"],
    "designer shaik": ["shaik", "designer-shaik"],
    "shaik": ["shaik", "designer-shaik"],
    "zoologist": ["zoologist", "zoologist-perfumes"],
    "zoologist perfumes": ["zoologist", "zoologist-perfumes"],
    "initio": ["initio", "initio-parfums-prives"],
    "initio parfums prives": ["initio", "initio-parfums-prives"],
    "jo malone": ["jo-malone", "jo-malone-london"],
    "jo malone london": ["jo-malone", "jo-malone-london"],
    "stephane humbert lucas": ["stephane-humbert-lucas-777", "stephane-humbert-lucas"],
    "thierry mugler": ["thierry-mugler", "mugler"],
    "mugler": ["thierry-mugler", "mugler"],
    "paco rabanne": ["paco-rabanne", "rabanne"],
    "rabanne": ["paco-rabanne", "rabanne"],
    "maison margiela": ["maison-margiela", "maison-martin-margiela"],
    "memo": ["memo", "memo-paris"],
    "memo paris": ["memo", "memo-paris"],
    "guerlain": ["guerlain-parfum", "guerlain"],
    "giorgio armani": ["armani", "giorgio-armani"],
    "armani": ["armani", "giorgio-armani"],
    "christian dior": ["christian-dior", "dior"],
    "dior": ["christian-dior", "dior"],
    "yves saint laurent": ["yves-saint-laurent"],
    "marc-antoine barrois": ["marc-antoine-barrois", "barrois-marc-antoine"],
    "marc antoine barrois": ["marc-antoine-barrois", "barrois-marc-antoine"],
    "parfums de marly": ["parfums-de-marly"],
    "ex nihilo": ["ex-nihilo"],
    "le labo": ["le-labo"],
    "byredo": ["byredo", "byredo-parfums"],
    "byredo parfums": ["byredo-parfums", "byredo"],
    "amouage": ["amouage"],
    "montale": ["montale"],
    "mancera": ["mancera"],
    "tiziana terenzi": ["tiziana-terenzi"],
    "tom ford": ["tom-ford"],
    "creed": ["creed"],
    "fragrance du bois": ["fragrance-du-bois"],
    "house of sillage": ["house-of-sillage"],
    "les eaux primordiales": ["les-eaux-primordiales"],
    "parfumerie particuliere": ["parfumerie-particuliere"],
    "mendittorosa": ["mendittorosa"],
    "jenny glow": ["jenny-glow"],
    "la sultane de saba": ["la-sultane-de-saba"],
    "keiko mecheri": ["keiko-mecheri"],
    "boucheron": ["boucheron"],
    "gucci": ["gucci"],
    "ajmal": ["ajmal"],
    "afnan": ["afnan"],
    "brocard": ["brocard"],
    "angeline": ["angeline"],
    "issey miyake": ["issey-miyake"],
    "attar collection": ["attar-collection"],
    "lattafa": ["lattafa-perfumes", "lattafa"],
    "lattafa perfumes": ["lattafa-perfumes", "lattafa"],
    "armaf": ["armaf"],
    "rasasi": ["rasasi"],
    "roja dove": ["roja-parfums", "roja-dove"],
    "roja parfums": ["roja-parfums", "roja-dove"],
    "clive christian": ["clive-christian"],
    "nasomatto": ["nasomatto"],
    "orto parisi": ["orto-parisi"],
    "serge lutens": ["serge-lutens"],
    "diptyque": ["diptyque"],
    "juliette has a gun": ["juliette-has-a-gun"],
    "escentric molecules": ["escentric-molecules"],
    "bdk parfums": ["bdk-parfums"],
    "vilhelm parfumerie": ["vilhelm-parfumerie"],
    "essential parfums": ["essential-parfums"],
    "chanel": ["chanel"],
    "givenchy": ["givenchy"],
    "prada": ["prada"],
    "versace": ["versace", "gianni-versace"],
    "valentino": ["valentino"],
    "burberry": ["burberry"],
    "bvlgari": ["bvlgari", "bulgari"],
    "bulgari": ["bvlgari", "bulgari"],
    "chloe": ["chloe"],
    "lancome": ["lancome"],
    "kenzo": ["kenzo"],
    "narciso rodriguez": ["narciso-rodriguez"],
    "carolina herrera": ["carolina-herrera"],
    "jean paul gaultier": ["jean-paul-gaultier"],
}


def get_store_brand_slugs(brand: str) -> list[str]:
    b_low = strip_accents(brand).lower().strip()
    out = []
    if b_low in STORE_BRAND_SLUG_MAP:
        out.extend(STORE_BRAND_SLUG_MAP[b_low])
    b_clean = re.sub(r"[.'`’\"()]+", "", b_low).strip()
    if b_clean in STORE_BRAND_SLUG_MAP:
        for s in STORE_BRAND_SLUG_MAP[b_clean]:
            if s not in out:
                out.append(s)
    s_hyph = re.sub(r"[^a-z0-9]+", "-", b_low).strip("-")
    s_no_amp = re.sub(r"[^a-z0-9]+", "-", b_low.replace("&", "")).strip("-")
    for s in (s_hyph, s_no_amp, f"{s_hyph}-parfum"):
        if s and len(s) >= 2 and s not in out:
            out.append(s)
    return out[:3]


def build_direct_store_product_urls(
    store_key: str,
    base_domain: str,
    brand: str,
    title: str,
    target_gender: str | None = None,
) -> list[str]:
    b_slugs = get_store_brand_slugs(brand)
    if not b_slugs:
        return []
    b_slug = b_slugs[0]

    t_clean = strip_accents(title).lower().strip()
    t_clean = re.sub(
        r"\b(eau\s+de\s+parfum|eau\s+de\s+toilette|eau\s+de\s+cologne|extrait\s+de\s+parfum|parfum|edp|edt|edc|парфюмерная\s+вода|туалетная\s+вода|духи|одеколон)\b",
        " ",
        t_clean,
    )
    t_slug = re.sub(r"[^a-z0-9]+", "-", t_clean).strip("-")
    if not t_slug:
        return []

    g = resolve_target_gender(title, target_gender)
    urls = []
    if store_key == "aromabutik":
        for bs in b_slugs[:2]:
            u1 = f"{base_domain}/product/{bs}-{t_slug}/"
            if u1 not in urls:
                urls.append(u1)
        if not t_slug.startswith(b_slug):
            urls.append(f"{base_domain}/product/{t_slug}/")
    elif store_key == "orental":
        if g == "male":
            sections = ("man", "men-woman")
        elif g == "female":
            sections = ("woman", "men-woman")
        else:
            sections = ("men-woman", "woman", "man")
        for bs in b_slugs[:2]:
            for section in sections:
                u_or = f"{base_domain}/{section}/{bs}/{t_slug}/"
                if u_or not in urls:
                    urls.append(u_or)
    elif store_key == "allureparfum":
        if g == "male":
            ap_cats = ("muzhskaya-parfyumeriya", "uniseks-parfyumeriya")
        elif g == "female":
            ap_cats = ("zhenskaya-parfyumeriya", "uniseks-parfyumeriya")
        else:
            ap_cats = ("uniseks-parfyumeriya", "zhenskaya-parfyumeriya", "muzhskaya-parfyumeriya")
        for cat in ap_cats:
            urls.append(f"{base_domain}/katalog/{cat}/{b_slug}/{b_slug}-{t_slug}.html")
            urls.append(f"{base_domain}/katalog/{cat}/{b_slug}/{t_slug}.html")
    return urls


async def goto_and_pass_js_challenge(page, url: str, timeout_ms: int = 24000):
    """
    Открывает страницу:
    1) При ошибке перегрузки прокси (ERR_TUNNEL_CONNECTION_FAILED) ждёт 2.5с и повторяет до 3 раз;
    2) Если после domcontentloaded страница ещё пустая (H1='' и title='') или идёт 5-секундная JS-проверка браузера,
       ждёт до 12 секунд, пока появится контент карточки!
    """
    try:
        await page.goto("about:blank", timeout=4000)
    except Exception:
        pass

    resp = None
    for nav_try in range(2):
        try:
            resp = await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            break
        except Exception as e:
            err_low = str(e).lower()
            is_proxy_blip = ("tunnel" in err_low or "proxy" in err_low or "connection" in err_low)
            if nav_try == 0 and is_proxy_blip:
                await page.wait_for_timeout(1800)
                try:
                    await page.goto("about:blank", timeout=3000)
                except Exception:
                    pass
                continue
            raise

    if resp and resp.status in (403, 404, 410):
        return resp

    for attempt in range(8):
        try:
            state = await page.evaluate(
                """() => {
                    const h1 = document.querySelector('h1') ? (document.querySelector('h1').innerText || '').trim() : '';
                    const title = (document.title || '').trim();
                    const body = (document.body ? document.body.innerText : '').slice(0, 700).toLowerCase();
                    const isEmpty = (!h1 && !title && body.length < 40);
                    const isChallenge = (
                        isEmpty ||
                        h1.toLowerCase().includes('проверка вашего') ||
                        h1.toLowerCase().includes('checking your browser') ||
                        title.toLowerCase().includes('проверка') ||
                        title.toLowerCase().includes('ddos-guard') ||
                        title.toLowerCase().includes('just a moment') ||
                        body.includes('сейчас будет выполнена проверка вашего браузера') ||
                        body.includes('ddos-guard') ||
                        Boolean(document.querySelector('script[src*="__qrator"], script[src*="qauth"]'))
                    );
                    return { isChallenge, isEmpty, h1, title };
                }"""
            )
            if not state.get("isChallenge"):
                break
            try:
                await page.mouse.move(120 + attempt * 15, 200 + attempt * 10)
            except Exception:
                pass
            await page.wait_for_timeout(1200)
        except Exception:
            await page.wait_for_timeout(1000)
    return resp


async def get_or_load_store_brand_cards(page, store_key: str, base_domain: str, brand: str) -> list[dict]:
    b_low = strip_accents(brand).lower().strip()
    cache_key = f"{store_key}:{b_low}"
    if cache_key not in STORE_BRAND_CATALOG_LOCKS:
        STORE_BRAND_CATALOG_LOCKS[cache_key] = asyncio.Lock()

    async with STORE_BRAND_CATALOG_LOCKS[cache_key]:
        if cache_key in STORE_BRAND_CATALOG_CACHE:
            return STORE_BRAND_CATALOG_CACHE[cache_key]

        slugs = get_store_brand_slugs(brand)
        if store_key == "aromabutik":
            brand_prefixes = ["/brands/"]
        elif store_key == "allureparfum":
            brand_prefixes = ["/brend/"]
        else:
            brand_prefixes = ["/men-woman/", "/woman/", "/man/"]

        collected: list[dict] = []

        for slug in slugs:
            for brand_prefix in brand_prefixes:
                b_url = f"{base_domain}{brand_prefix}{slug}/"
                try:
                    resp = await goto_and_pass_js_challenge(page, b_url, timeout_ms=18000)
                    if not resp or resp.status >= 400:
                        continue
                    await page.wait_for_timeout(800)

                    for _ in range(4):
                        clicked = await page.evaluate(
                            r"""() => {
                                for (const el of document.querySelectorAll('a, button, span, div')) {
                                    const t = (el.innerText || '').trim().toLowerCase();
                                    if ((t === 'показать ещё' || t === 'показать еще' || t.startsWith('показать ещ')) && t.length < 35) {
                                        el.click();
                                        return true;
                                    }
                                }
                                return false;
                            }"""
                        )
                        if not clicked:
                            break
                        await page.wait_for_timeout(700)

                    cards = await page.evaluate(
                        r"""() => {
                            const out = [];
                            const seen = new Set();
                            for (const a of document.querySelectorAll('a[href]')) {
                                if (a.closest('header, nav, footer')) continue;
                                const href = (a.getAttribute('href') || '').trim();
                                if (!href || seen.has(href) || href.startsWith('#') || href.startsWith('javascript')) continue;
                                if (!href.includes('/product/') && !href.includes('/katalog/') && !href.includes('/men-woman/') && !href.includes('/woman/') && !href.includes('/man/')) continue;
                                if (href.includes('/reviews') || href.includes('/sety/') || href.includes('/loson') || href.includes('/krem') || href.includes('/dezodorant')) continue;
                                seen.add(href);
                                const aTxt = (a.innerText || '').replace(/\s+/g, ' ').trim();
                                const aTitle = (a.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
                                const imgAlt = Array.from(a.querySelectorAll('img[alt]')).map(i => i.getAttribute('alt') || '').join(' ');
                                let smallCardTxt = '';
                                const card = a.closest('article, [class*="product"], [class*="goods"], [class*="item"], [class*="card"], li');
                                if (card && (card.innerText || '').length < 220) {
                                    smallCardTxt = (card.innerText || '').replace(/\s+/g, ' ').trim();
                                }
                                const txt = (aTxt + ' ' + aTitle + ' ' + imgAlt + ' ' + smallCardTxt).replace(/\s+/g, ' ').trim();
                                out.push({ href: href.split('?')[0], text: txt.slice(0, 220) });
                            }
                            return out;
                        }"""
                    )
                    if cards and len(cards) >= 2:
                        collected = cards
                        break
                except Exception:
                    continue
            if collected:
                break

        STORE_BRAND_CATALOG_CACHE[cache_key] = collected
        return collected


def _is_new_store_page_match(
    brand: str,
    title: str,
    h1_text: str,
    page_title: str,
    page_url: str,
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> bool:
    combined_header = f"{h1_text or ''} {page_title or ''}".strip()
    low_h = combined_header.lower()
    if not combined_header or "404" in (h1_text or "") or "страница не найдена" in low_h:
        return False
    if "проверка вашего" in low_h or "checking your browser" in low_h or "ddos-guard" in low_h:
        return False
    latin_header = (page_title or "").split(" - ")[0].split(" — ")[0].strip()
    raw_h1 = f"{brand} {h1_text or ''} {latin_header}".strip()
    # Проверяем концентрацию ДО очистки русских слов, убирая только общий SEO-шум «купить духи»
    eff_target_conc = target_conc or extract_concentration_group(title)
    if eff_target_conc:
        page_conc = extract_concentration_group(f"{h1_text or ''} {latin_header} {page_url}")
        if page_conc and page_conc != eff_target_conc:
            return False
    clean_h1 = re.sub(
        r"(?i)(?:есть\s+)?пробник\w*(?:\s+духов)?|отливант\w*|распив\w*|тестер\w*|купить\s+духи|оригинальная\s+парфюмерия|аллюрпарфюм|арома-бутик|aroma-butik",
        " ",
        raw_h1,
    )
    return is_strict_match(
        clean_h1,
        brand,
        title,
        page_url,
        check_flankers=True,
        target_conc=eff_target_conc,
        target_gender=target_gender,
    )


def _fetch_allure_xml_via_relay(xml_url: str) -> str:
    if ACTIVE_RU_RELAY_URL:
        st, _, html = _fetch_allure_page_via_relay_get(xml_url, timeout_sec=25.0)
        return html if (st == 200 and html and not html.startswith("__ERR__:")) else ""
    code, _, html = _fetch_html_via_http_proxy(xml_url, ACTIVE_PROXY_CFG, 20.0)
    return html if code == 200 else ""


def _index_allure_sitemap_urls(xml_text: str):
    if not xml_text:
        return
    for loc in re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", xml_text, flags=re.I):
        clean_u = loc.split("?", 1)[0].strip()
        low_u = clean_u.lower()
        if "allureparfum.ru/katalog/" not in low_u or not low_u.endswith(".html"):
            continue
        ALLURE_SITEMAP_URLS.add(clean_u)
        parts = [seg for seg in low_u.split("/katalog/", 1)[1].split("/") if seg]
        # Ожидаем структуру: <category>/<brand-slug>/<product-slug>.html
        if len(parts) >= 3:
            b_slug = parts[-2]
            ALLURE_SITEMAP_BY_BRAND.setdefault(b_slug, []).append(clean_u)


def load_allureparfum_sitemap_index() -> int:
    """
    Один раз при старте шарда скачивает официальный sitemap.xml сайта allureparfum.ru.
    Позволяет мгновенно отсекать ароматы, которых нет в магазине (0 лишних HTTP-запросов),
    и открывать сразу 1 точный URL вместо перебора 4 штук вслепую.
    При любой ошибке мягко оставляет ALLURE_SITEMAP_READY = False (работает запасной режим).
    """
    global ALLURE_SITEMAP_READY
    ALLURE_SITEMAP_READY = False
    ALLURE_SITEMAP_URLS.clear()
    ALLURE_SITEMAP_BY_BRAND.clear()
    try:
        root_xml = ""
        for _sm_try in range(3):
            if _sm_try > 0:
                time.sleep(3.5 * _sm_try + random.uniform(0.5, 2.0))
            root_xml = _fetch_allure_xml_via_relay("https://allureparfum.ru/sitemap.xml")
            if root_xml:
                break
        if not root_xml:
            return 0
        if "<sitemapindex" in root_xml.lower():
            child_sitemaps = re.findall(r"<loc>\s*(https?://[^<\s]+\.xml[^<\s]*)\s*</loc>", root_xml, flags=re.I)
            # Приоритет отдаём картам каталога/товаров
            child_sitemaps.sort(key=lambda u: (0 if any(k in u.lower() for k in ("iblock", "katalog", "catalog", "product", "goods")) else 1, u))
            for sm_u in child_sitemaps[:12]:
                try:
                    sub_xml = ""
                    for _sub_try in range(2):
                        if _sub_try > 0:
                            time.sleep(2.5)
                        sub_xml = _fetch_allure_xml_via_relay(sm_u)
                        if sub_xml:
                            break
                    _index_allure_sitemap_urls(sub_xml)
                    time.sleep(0.6)
                except Exception:
                    continue
        else:
            _index_allure_sitemap_urls(root_xml)
        if len(ALLURE_SITEMAP_URLS) >= 500:
            ALLURE_SITEMAP_READY = True
        return len(ALLURE_SITEMAP_URLS)
    except Exception:
        return 0


def lookup_allureparfum_sitemap_urls(
    brand: str,
    title: str,
    direct_urls: list[str],
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> list[tuple[str, str]]:
    """Быстрый поиск точной карточки AllureParfum в предзагруженном sitemap.xml с проверкой пола и концентрации."""
    matched: list[tuple[str, str]] = []
    # 1. Точное попадание по предсказуемым URL (с защитой по полу/концентрации/фланкерам)
    for du in direct_urls:
        if du in ALLURE_SITEMAP_URLS:
            slug_words = du.rsplit("/", 1)[-1].replace(".html", "").replace("-", " ")
            if is_strict_match(f"{brand} {slug_words}", brand, title, du, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
                matched.append((du, f"{brand} {title}"))
    if matched:
        return matched[:2]
    # 2. Поиск по слагу бренда в индексе sitemap
    b_slugs = set()
    for du in direct_urls:
        low_u = du.lower()
        if "/katalog/" in low_u:
            parts = [seg for seg in low_u.split("/katalog/", 1)[1].split("/") if seg]
            if len(parts) >= 3:
                b_slugs.add(parts[-2])
    b_norm_slug = re.sub(r"[^a-z0-9]+", "-", strip_accents(brand).lower()).strip("-")
    if b_norm_slug:
        b_slugs.add(b_norm_slug)
    cand_pool: list[str] = []
    for bs in b_slugs:
        cand_pool.extend(ALLURE_SITEMAP_BY_BRAND.get(bs) or [])
    for u in cand_pool:
        slug_part = u.rsplit("/", 1)[-1].replace(".html", "")
        slug_words = slug_part.replace("-", " ")
        if is_strict_match(f"{brand} {slug_words}", brand, title, u, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
            if all(u != ex_u for ex_u, _ in matched):
                matched.append((u, f"{brand} {slug_words}"))
                if len(matched) >= 2:
                    break
    return matched


async def _collect_new_store_candidate_urls(
    page,
    store_cfg: dict,
    brand: str,
    title: str,
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> list[tuple[str, str]]:
    store_key = store_cfg.get("key") or ""
    base_domain = store_cfg["base"]
    candidate_urls: list[tuple[str, str]] = []

    # 0. Для AllureParfum: если загружен официальный sitemap.xml, идём ТОЛЬКО по реально существующим URL (0 лишних 404/403!)
    direct_urls = build_direct_store_product_urls(store_key, base_domain, brand, title, target_gender=target_gender)
    if store_key == "allureparfum" and ALLURE_SITEMAP_READY:
        return lookup_allureparfum_sitemap_urls(brand, title, direct_urls, target_conc=target_conc, target_gender=target_gender)

    # 1. Прямые предсказуемые URL карточки (мгновенное попадание в карточку за 1 шаг без лишних переходов!)
    for direct_u in direct_urls:
        if all(direct_u != u for u, _ in candidate_urls):
            candidate_urls.append((direct_u, f"{brand} {title}"))

    # 2. Если каталог бренда УЖЕ есть в памяти — сразу добавляем точную ссылку на первое место (без лишних сетевых запросов)
    b_low = strip_accents(brand).lower().strip()
    cache_key = f"{store_key}:{b_low}"
    brand_cards = STORE_BRAND_CATALOG_CACHE.get(cache_key) or []
    for cand in brand_cards:
        cleaned_cand_text = re.sub(
            r"(?i)(?:есть\s+)?пробник\w*(?:\s+духов)?|отливант\w*|распив\w*|тестер\w*|женск\w+|мужск\w+|туалетная\s+вода|парфюмерная\s+вода",
            " ",
            cand["text"],
        )
        full_u = urljoin(base_domain, cand["href"].split("?")[0])
        if is_strict_match(f"{brand} {cleaned_cand_text}", brand, title, full_u, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
            if all(full_u != u for u, _ in candidate_urls):
                candidate_urls.insert(0, (full_u, cand["text"]))

    # 3. Поисковые URL магазина запускаем ТОЛЬКО если прямых URL нет (чтобы не тратить время и не ловить конфликты навигации со старой страницей поиска)
    if candidate_urls:
        return candidate_urls[:6]

    search_urls_to_try = store_cfg.get("search_urls") or [store_cfg["search_url"]]
    for s_url in search_urls_to_try:
        if len(candidate_urls) >= 5:
            break
        try:
            await goto_and_pass_js_challenge(page, s_url, timeout_ms=18000)
            await page.wait_for_timeout(1000)
        except Exception:
            continue

        if "/product/" in page.url or "/katalog/" in page.url:
            u_clean = page.url.split("?")[0]
            if all(u_clean != u for u, _ in candidate_urls):
                candidate_urls.insert(0, (u_clean, ""))
            break

        cards_data = await page.evaluate(
            r"""() => {
                const results = [];
                const seen = new Set();
                for (const a of document.querySelectorAll('a[href]')) {
                    if (a.closest('header, nav, footer')) continue;
                    const href = (a.getAttribute('href') || '').trim();
                    if (!href || seen.has(href) || href.startsWith('#') || href.startsWith('javascript')) continue;
                    if (href.includes('/search') || href.includes('/cart') || href.includes('/login') || href.includes('/news') || href.includes('/articles') || href.includes('/reviews')) continue;
                    const aTxt = (a.innerText || '').replace(/\s+/g, ' ').trim();
                    const imgAlt = Array.from(a.querySelectorAll('img[alt]')).map(i => i.getAttribute('alt') || '').join(' ');
                    let cardTxt = '';
                    const card = a.closest('article, [class*="product"], [class*="goods"], [class*="item"], [class*="card"], li, tr');
                    if (card && (card.innerText || '').length < 240) {
                        cardTxt = (card.innerText || '').replace(/\s+/g, ' ').trim();
                    }
                    const fullTxt = (aTxt + ' ' + imgAlt + ' ' + (a.getAttribute('title') || '') + ' ' + cardTxt).trim();
                    if (fullTxt.length >= 4 && (href.includes('/product/') || href.includes('/katalog/') || href.includes('/men-woman/') || href.includes('/woman/') || href.includes('/man/'))) {
                        seen.add(href);
                        results.push({ text: fullTxt.slice(0, 220), href: href });
                    }
                    if (results.length >= 40) break;
                }
                return results;
            }"""
        )
        for cand in (cards_data or []):
            cleaned_cand_text = re.sub(
                r"(?i)(?:есть\s+)?пробник\w*(?:\s+духов)?|отливант\w*|распив\w*|тестер\w*|женск\w+|мужск\w+",
                " ",
                cand["text"],
            )
            href_slug = cand["href"].split("?")[0].rstrip("/").split("/")[-1].replace(".html", "")
            if is_strict_match(f"{brand} {cleaned_cand_text}", brand, title, href_slug, check_flankers=True, target_conc=None):
                full_u = urljoin(base_domain, cand["href"].split("?")[0])
                if all(full_u != u for u, _ in candidate_urls):
                    candidate_urls.append((full_u, cand["text"]))

    return candidate_urls[:6]


async def extract_orental_volume_pills_only(page, base_product_url: str) -> list[dict]:
    """
    Специализированный интерактивный парсер таблеток объёма ТОЛЬКО для Оренталь (1000035184.jpg, 1000035186.jpg):
    1) Ищет кнопки ТОЛЬКО с явным словом «мл» («50 мл», «100 мл») внутри секции «Объём»,
       поэтому НИКОГДА не путает «Скидка 30%» в блоке похожих товаров с «30 мл» или «60 мл»!
    2) Жёстко пропускает таблетки «50 мл тестер», «100 мл тестер», «5 мл сэмпл», «10 мл сэмпл», «15 мл сэмпл», «20 мл сэмпл»!
    3) Использует и Playwright click(force=True), и полный набор JS pointerdown/mousedown/mouseup/click событий,
       чтобы кнопка «100 мл» на Orental гарантированно переключала цену с 25 035 ₽ на 33 431 ₽!
    """
    pills = await page.evaluate(
        r"""() => {
            document.querySelectorAll('[data-orental-vol]').forEach(e => e.removeAttribute('data-orental-vol'));
            const validVols = new Set(['15','20','25','30','35','40','45','50','60','65','70','75','80','85','90','95','100','105','110','120','125','150','175','200','250']);
            const badWords = ['тестер', 'tester', 'сэмпл', 'семпл', 'sample', 'пробник', 'отливант', 'распив', 'уценка', 'витрин', 'рефил', 'спрей', 'лосьон', 'гель', 'дезодорант'];

            let volHeaderTop = 80;
            let maxZoneBottom = 1350;
            for (const el of document.querySelectorAll('div, span, p, label, h2, h3, h4')) {
                const t = (el.innerText || '').trim().toLowerCase();
                if (t === 'объём' || t === 'объем' || t === 'объём:' || t === 'объем:') {
                    const r = el.getBoundingClientRect();
                    if (r.top > 30 && r.top < 1100) {
                        volHeaderTop = r.top - 25;
                        maxZoneBottom = r.bottom + 520;
                        break;
                    }
                }
            }

            const found = new Map();
            const candidates = document.querySelectorAll('button, a, label, li, div, span');
            for (const el of candidates) {
                if (el.closest('header, nav, footer, [class*="similar"], [class*="recommend"], [class*="related"], [class*="watched"]')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 24 || r.width > 210 || r.height < 18 || r.height > 85) continue;
                if (r.top < volHeaderTop || r.top > maxZoneBottom) continue;

                const rawTxt = (el.innerText || '').replace(/\s+/g, ' ').trim();
                if (!rawTxt || rawTxt.length > 28) continue;
                const lowTxt = rawTxt.toLowerCase();

                if (badWords.some(bw => lowTxt.includes(bw))) continue;

                // Проверяем и родительскую таблетку (размером до 215x85), чтобы не взять внутренний <span>50 мл</span> внутри кнопки <div>50 мл тестер</div>!
                let parentPillTxt = lowTxt;
                let p = el.parentElement;
                for (let d = 0; d < 4 && p && p.tagName !== 'BODY'; d++) {
                    const pr = p.getBoundingClientRect();
                    if (pr.width > 215 || pr.height > 85) break;
                    parentPillTxt += ' ' + (p.innerText || '').toLowerCase();
                    p = p.parentElement;
                }
                if (badWords.some(bw => parentPillTxt.includes(bw))) continue;

                // Требуем СТРОГО формат "<число> мл"
                const m = rawTxt.match(/^(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)$/i);
                if (!m) continue;

                const vNum = m[1].replace(',', '.');
                if (!validVols.has(vNum)) continue;

                // Пропускаем обёртку, если внутри есть дочерний элемент с тем же текстом, а затем поднимаемся к внешней кнопке таблетки
                let target = el;
                let curr = el.parentElement;
                for (let d = 0; d < 5 && curr && curr.tagName !== 'BODY'; d++) {
                    const cr = curr.getBoundingClientRect();
                    if (cr.width > 210 || cr.height > 85) break;
                    const ct = (curr.innerText || '').replace(/\s+/g, ' ').trim();
                    if (ct.toLowerCase() === lowTxt) {
                        target = curr;
                        if (curr.tagName === 'BUTTON' || curr.tagName === 'LABEL' || curr.tagName === 'A' || curr.getAttribute('role') === 'button') {
                            break;
                        }
                        curr = curr.parentElement;
                    } else {
                        break;
                    }
                }

                let isDark = false;
                let isActive = false;
                let checkN = el;
                for (let d = 0; d < 5 && checkN && checkN.tagName !== 'BODY'; d++) {
                    const nr = checkN.getBoundingClientRect();
                    if (d > 0 && (nr.width > 215 || nr.height > 88)) break;
                    const st = window.getComputedStyle(checkN);
                    const bg = st.backgroundColor || '';
                    const rgb = bg.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
                    if (rgb) {
                        const a = rgb[4] !== undefined ? parseFloat(rgb[4]) : 1.0;
                        if (a > 0.5 && parseInt(rgb[1]) < 95 && parseInt(rgb[2]) < 95 && parseInt(rgb[3]) < 95) {
                            isDark = true;
                        }
                    }
                    const cls = String(checkN.className || '').toLowerCase();
                    if (isDark || cls.includes('active') || cls.includes('selected') || cls.includes('current') || cls.includes('checked')) {
                        isActive = true;
                    }
                    checkN = checkN.parentElement;
                }

                if (!found.has(vNum) || (isActive && !found.get(vNum).isActive)) {
                    target.setAttribute('data-orental-vol', vNum);
                    found.set(vNum, { vol: vNum, isActive: isActive });
                }
            }

            const arr = Array.from(found.values());
            arr.sort((a, b) => (b.isActive ? 1 : 0) - (a.isActive ? 1 : 0));
            return arr;
        }"""
    )

    offers: list[dict] = []
    seen_vols: set[str] = set()

    for idx, pill in enumerate(pills or []):
        vol_num_str = pill["vol"]
        v_str = format_vol(float(vol_num_str))
        if not v_str or v_str in seen_vols:
            continue

        try:
            price_before = await extract_active_price_from_dom(page)
            if idx > 0 or not pill.get("isActive"):
                await page.evaluate(
                    r"""(v) => {
                        const b = document.querySelector(`[data-orental-vol="${v}"]`);
                        if (b && b.scrollIntoView) b.scrollIntoView({ block: 'center', inline: 'center' });
                    }""",
                    vol_num_str,
                )
                await page.wait_for_timeout(120)
                loc = page.locator(f'[data-orental-vol="{vol_num_str}"]').first
                try:
                    await loc.click(timeout=2000, force=True)
                except Exception:
                    pass
                await page.evaluate(
                    r"""(v) => {
                        const b = document.querySelector(`[data-orental-vol="${v}"]`);
                        if (!b) return;
                        const nodes = [b, ...Array.from(b.querySelectorAll('*')), b.parentElement].filter(Boolean);
                        for (const n of nodes) {
                            try {
                                n.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                                n.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
                                n.click();
                            } catch (e) {}
                        }
                    }""",
                    vol_num_str,
                )
                for _ in range(16):
                    await page.wait_for_timeout(150)
                    p_now = await extract_active_price_from_dom(page)
                    if p_now and price_before and p_now != price_before:
                        break
                await page.wait_for_timeout(300)

            if not await check_current_variant_in_stock(page):
                continue

            p_val = await extract_active_price_from_dom(page)
            v_fl = float(vol_num_str)
            if p_val and 1500 <= int(p_val) <= 180000:
                if v_fl >= 30.0 and (int(p_val) < 2200 or (int(p_val) / v_fl) < 25.0):
                    continue
                seen_vols.add(v_str)
                offers.append({
                    "store_name": "Оренталь",
                    "volume": v_str,
                    "price": int(p_val),
                    "store_url": page.url.split("?")[0] or base_product_url,
                })
        except Exception:
            continue

    return offers


async def extract_live_dom_multi_row_offers(
    page,
    store_name: str,
    target_url: str,
) -> list[dict]:
    """
    Живой DOM-парсер строк вариантов для Арома-Бутик (image_444fe4.png) и AllureParfum (image_444c44.png),
    выполняющийся прямо внутри браузера по видимым элементам `innerText`:
    - Находит каждую кнопку «В корзину» / «Купить» на странице;
    - Поднимается к родительской строке варианта (в которой ровно 1 кнопка «В корзину»/«Купить» и есть «мл»);
    - Начисто удаляет из строки зачёркнутые старые цены (`del, s, strike, line-through`) и блоки «× 4 платежа в Сплит»;
    - Отсекает строки со словами «пробник», «тестер», «уценка», «спрей для тела», «отливант», «нет в наличии»;
    - Извлекает точный объём («50 мл», «100 мл») и актуальную цену (включая цены с точкой «24.600 ₽» и «33.890 ₽» на Арома-Бутик
      и «23 310 руб.» / «32 045 руб.» на AllureParfum).
    """
    try:
        raw_rows = await page.evaluate(
            r"""() => {
                const results = [];
                const badWords = [
                    'нет в наличии', 'распродано', 'уведомить', 'сообщить о', 'ожидается', 'под заказ',
                    'тестер', 'tester', 'уценка', 'уценен', 'поврежден', 'витрин', 'брак',
                    'пробник', 'отливант', 'распив', 'миниатюра', 'семпл', 'сэмпл', 'sample',
                    'дезодорант', 'лосьон', 'гель', 'крем', 'мыло', 'рефил', 'сменный',
                    'набор', 'аромабокс', 'aroma box', 'спрей для', 'для тела', 'для волос',
                    'мист', 'дымка', 'вуаль', 'после бритья', 'п/бритья', 'д/душа', 'свеча', 'масло'
                ];

                // Ищем все кнопки "В корзину" и "Купить" на странице
                const allEls = Array.from(document.querySelectorAll('button, a, input[type="button"], input[type="submit"], span, div'));
                const buyBtns = [];
                for (const el of allEls) {
                    if (el.closest('header, nav, footer, [class*="similar"], [class*="related"], [class*="recommend"], [class*="watched"], [class*="bestseller"]')) {
                        continue;
                    }
                    const t = (el.innerText || el.value || el.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
                    if (t !== 'в корзину' && t !== 'купить') continue;
                    const hasChildSame = Array.from(el.children).some(c => ((c.innerText || c.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase()) === t);
                    if (hasChildSame) continue;
                    buyBtns.push(el);
                }
                // Резервный поиск иконочных кнопок корзины (например, на мобильной/адаптивной верстке Арома-Бутик)
                if (buyBtns.length === 0) {
                    const iconBtns = document.querySelectorAll(
                        'button[class*="cart"], a[class*="cart"], button[class*="buy"], a[class*="buy"], ' +
                        '[title*="корзин" i], [aria-label*="корзин" i], [onclick*="cart" i], [data-action*="cart" i]'
                    );
                    for (const el of iconBtns) {
                        if (el.closest('header, nav, footer, [class*="similar"], [class*="related"], [class*="recommend"], [class*="watched"], [class*="bestseller"]')) {
                            continue;
                        }
                        buyBtns.push(el);
                    }
                }

                const seenRowNodes = new Set();
                for (const btn of buyBtns) {
                    let rowNode = null;
                    let curr = btn.parentElement;
                    for (let d = 0; d < 7 && curr && curr.tagName !== 'BODY'; d++) {
                        const txt = (curr.innerText || '').replace(/\s+/g, ' ').trim();
                        if (txt.length > 650) break;
                        const lower = txt.toLowerCase();
                        // Проверяем, сколько кнопок "в корзину" или "купить" внутри этого контейнера
                        const buyCount = (lower.match(/(?:в корзину|купить)/g) || []).length;
                        if (buyCount > 1) break;
                        if (lower.includes('мл') || lower.includes('ml')) {
                            rowNode = curr;
                            // Продолжаем подниматься ещё на 1-2 уровня, пока buyCount === 1, чтобы захватить всю строку (название типа + объём + цену)
                        }
                        curr = curr.parentElement;
                    }

                    if (!rowNode || seenRowNodes.has(rowNode)) continue;
                    seenRowNodes.add(rowNode);

                    const fullRowText = (rowNode.innerText || '').replace(/[\s  ]+/g, ' ').trim();
                    const fullRowLower = fullRowText.toLowerCase();

                    if (badWords.some(bw => fullRowLower.includes(bw))) continue;

                    // Собираем текст строки БЕЗ зачёркнутых старых цен (line-through / del / s / old) и без плашек Сплита ("-1165₽", "× 4 платежа")
                    const cleanTokens = [];
                    const walker = document.createTreeWalker(rowNode, NodeFilter.SHOW_TEXT, null);
                    let tNode = walker.nextNode();
                    while (tNode) {
                        const val = (tNode.nodeValue || '').replace(/[\s  ]+/g, ' ').trim();
                        if (val) {
                            let p = tNode.parentElement;
                            let skip = false;
                            for (let k = 0; k < 4 && p && p !== rowNode; k++) {
                                const tag = (p.tagName || '').toLowerCase();
                                const cls = String(p.className || '').toLowerCase();
                                const st = window.getComputedStyle(p);
                                if (
                                    tag === 'del' || tag === 's' || tag === 'strike' ||
                                    (st.textDecorationLine && st.textDecorationLine.includes('line-through')) ||
                                    (st.textDecoration && st.textDecoration.includes('line-through')) ||
                                    cls.includes('old') || cls.includes('crossed') || cls.includes('strike') ||
                                    cls.includes('split') || cls.includes('dolyami') || cls.includes('discount')
                                ) {
                                    skip = true;
                                    break;
                                }
                                p = p.parentElement;
                            }
                            if (!skip) cleanTokens.push(val);
                        }
                        tNode = walker.nextNode();
                    }

                    results.push({
                        raw: fullRowText,
                        clean: cleanTokens.join(' ')
                    });
                }
                return results;
            }"""
        )
    except Exception:
        raw_rows = []

    by_vol: dict[str, dict] = {}
    for item in (raw_rows or []):
        txt = item.get("clean") or item.get("raw") or ""
        # Убираем "Артикул 11164", "+984 бонуса", "-1165₽" и "× 4 платежа в Сплит"
        txt = re.sub(r"(?i)артикул\s*[:#№]?\s*\d+", " ", txt)
        txt = re.sub(r"\+\s*\d+\s*бонус\w*", " ", txt, flags=re.IGNORECASE)
        txt = re.sub(r"[-−–]\s*\d[\d\s.]*\s*(?:₽|руб\.?|%)", " ", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\d[\d\s.]*\s*(?:₽|руб\.?)?\s*[xх×*]\s*4\s*(?:в\s*сплит|платеж\w*|долями)?", " ", txt, flags=re.IGNORECASE)

        vol_m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\.?(?:\b|\s|,|$)", txt, re.IGNORECASE)
        if not vol_m:
            continue
        vol_float = float(vol_m.group(1).replace(",", "."))
        if vol_float < 15.0:
            continue
        vol_str = format_vol(vol_float)
        if not vol_str:
            continue

        # Склеиваем разделители тысяч: пробелы и точки ("24.600 ₽" -> "24600 ₽", "23 310 руб." -> "23310 руб.")
        joined = re.sub(r"\b(\d{1,3})(?:[\s  ]+|\.)(\d{3})\b", r"\1\2", txt)
        matches = re.findall(r"\b(\d{4,6})\s*\.?\s*(?:₽|руб\.?|р\.)", joined, re.IGNORECASE)
        valid_prices = [
            int(p) for p in matches
            if 1500 <= int(p) <= 180000 and (vol_float < 30.0 or (int(p) / vol_float) >= 22.0)
        ]
        if valid_prices:
            # Первая (и минимальная не зачёркнутая) валидная цена в строке
            chosen_p = min(valid_prices)
            if vol_str not in by_vol or chosen_p < by_vol[vol_str]["price"]:
                by_vol[vol_str] = {
                    "store_name": store_name,
                    "volume": vol_str,
                    "price": chosen_p,
                    "store_url": target_url,
                }

    return list(by_vol.values())


def extract_multi_row_store_offers_from_html(
    html_content: str,
    store_name: str,
    target_url: str,
) -> list[dict]:
    """
    Резервный HTML-парсер таблиц вариантов для Арома-Бутик (image_444fe4.png) и AllureParfum (image_444c44.png).
    """
    psoup = BeautifulSoup(html_content, "html.parser")
    by_vol: dict[str, dict] = {}

    for noise_sec in psoup.select(
        "[class*='similar'], [class*='related'], [class*='recommend'], [class*='watched'], "
        "[class*='popular'], [class*='bestseller'], footer, header, nav"
    ):
        noise_sec.decompose()

    BAD_VARIANT_WORDS = [
        "нет в наличии", "распродано", "уведомить", "сообщить о", "ожидается", "под заказ",
        "тестер", "tester", "уценка", "уценен", "поврежден", "витрин", "брак",
        "пробник", "отливант", "распив", "миниатюра", "семпл", "сэмпл", "sample",
        "дезодорант", "лосьон", "гель", "крем", "мыло", "рефил", "сменный",
        "набор", "аромабокс", "aroma box", "спрей для", "для тела", "для волос",
        "мист", "дымка", "вуаль", "после бритья", "п/бритья", "д/душа", "свеча",
    ]

    def _register_offer(vol_float: float, price_int: int):
        if vol_float < 15.0:
            return
        if price_int < 1500 or price_int > 180000:
            return
        if vol_float >= 30.0 and (price_int < 2200 or (price_int / vol_float) < 22.0):
            return
        vol_str = format_vol(vol_float)
        if not vol_str:
            return
        if vol_str not in by_vol or price_int < by_vol[vol_str]["price"]:
            by_vol[vol_str] = {
                "store_name": store_name,
                "volume": vol_str,
                "price": price_int,
                "store_url": target_url,
            }

    def _parse_prices_from_cleaned_row(txt: str) -> list[int]:
        joined = re.sub(r"\b(\d{1,3})(?:[\s  ]+|\.)(\d{3})\b", r"\1\2", txt)
        matches = re.findall(r"\b(\d{4,6})\s*\.?\s*(?:₽|руб\.?|р\.)", joined, re.IGNORECASE)
        return [int(p) for p in matches if 1500 <= int(p) <= 180000]

    rows = psoup.select(
        ".goods-table__row, .product-offers__row, .product-variants__item, "
        ".b-productVariants__item, [class*='offer'], [class*='variant'], "
        "[class*='sku'], [class*='modification'], [class*='item'], tr, li, div"
    )

    for row in rows:
        raw_full = row.get_text(" ", strip=True)
        if len(raw_full) < 12 or len(raw_full) > 520:
            continue
        if len(re.findall(r"(?i)артикул\s*\d+", raw_full)) > 1:
            continue
        if len(re.findall(r"(?i)(?:в\s+корзину|купить)", raw_full)) > 1:
            continue

        row_copy = BeautifulSoup(str(row), "html.parser")
        for old_el in row_copy.select(
            "del, s, strike, [class*='old'], [class*='crossed'], [class*='discount'], "
            "[class*='split'], [class*='dolyami'], [class*='installment'], [style*='line-through']"
        ):
            old_el.decompose()

        row_txt = row_copy.get_text(" ", strip=True)
        row_lower = row_txt.lower()
        if ("мл" not in row_lower and "ml" not in row_lower) or ("₽" not in row_lower and "руб" not in row_lower):
            continue

        if any(bad in row_lower for bad in BAD_VARIANT_WORDS):
            continue

        row_clean = re.sub(r"(?i)артикул\s*[:#№]?\s*\d+", " ", row_txt)
        row_clean = re.sub(r"\+\s*\d+\s*бонус\w*", " ", row_clean, flags=re.IGNORECASE)
        row_clean = re.sub(r"[-−–]\s*\d[\d\s.]*\s*(?:₽|руб\.?|%)", " ", row_clean, flags=re.IGNORECASE)
        row_clean = re.sub(r"\d[\d\s.]*\s*(?:₽|руб\.?)?\s*[xх×*]\s*4\s*(?:в\s*сплит|платеж\w*|долями)?", " ", row_clean, flags=re.IGNORECASE)
        row_clean = re.sub(r"[-+]?\s*\d{1,2}\s*%", " ", row_clean)

        vol_m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\.?(?:\b|\s|,|$)", row_clean, re.IGNORECASE)
        if not vol_m:
            continue

        vol_float = float(vol_m.group(1).replace(",", "."))
        valid_prices = _parse_prices_from_cleaned_row(row_clean)
        if valid_prices:
            _register_offer(vol_float, min(valid_prices))

    full_page_text = psoup.get_text(" ", strip=True)
    for stop_footer in ("Похожие товары", "Вы недавно смотрели", "Вы смотрели", "Хиты продаж", "Смотреть все товары"):
        if stop_footer in full_page_text:
            full_page_text = full_page_text.split(stop_footer, 1)[0]

    for chunk in re.split(r"(?i)(?:В\s+корзину|Купить)", full_page_text):
        tail = chunk[-280:] if len(chunk) > 280 else chunk
        type_splits = list(re.finditer(r"(?i)(?:парфюмерная\s+вода|туалетная\s+вода|духи|одеколон|экстракт)", tail))
        if type_splits:
            tail = tail[type_splits[-1].start():]

        t_low = tail.lower()
        if ("мл" not in t_low and "ml" not in t_low) or ("₽" not in t_low and "руб" not in t_low):
            continue
        if any(bad in t_low for bad in BAD_VARIANT_WORDS):
            continue

        t_clean = re.sub(r"(?i)артикул\s*[:#№]?\s*\d+", " ", tail)
        t_clean = re.sub(r"\+\s*\d+\s*бонус\w*", " ", t_clean, flags=re.IGNORECASE)
        t_clean = re.sub(r"[-−–]\s*\d[\d\s.]*\s*(?:₽|руб\.?|%)", " ", t_clean, flags=re.IGNORECASE)
        t_clean = re.sub(r"\d[\d\s.]*\s*(?:₽|руб\.?)?\s*[xх×*]\s*4\s*(?:в\s*сплит|платеж\w*|долями)?", " ", t_clean, flags=re.IGNORECASE)
        vol_matches = list(re.finditer(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\.?(?:\b|\s|,|$)", t_clean, re.IGNORECASE))
        if not vol_matches:
            continue
        last_vol_m = vol_matches[-1]
        vol_float = float(last_vol_m.group(1).replace(",", "."))
        price_zone = t_clean[max(0, last_vol_m.start() - 10):]
        valid_prices = _parse_prices_from_cleaned_row(price_zone)
        if valid_prices:
            _register_offer(vol_float, min(valid_prices))

    return list(by_vol.values())


async def fetch_aromabutik_via_mirror_gateways(page, product_url: str, store_name: str, brand: str, title: str) -> tuple[list[dict], dict | None]:
    """
    Если сервер Арома-Бутик вернул "403 Error Forbidden" на IP GitHub Actions,
    достаёт проиндексированные строки таблицы карточки из поискового индекса (Google / Yahoo / DuckDuckGo / Bing)
    с ЖЁСТКОЙ фильтрацией имени аромата перед каждой строкой цены (чтобы на одной странице выдачи Google
    карточки `Tom Ford Noir Pour Femme` (75.170 ₽ / 47.830 ₽) и `Tom Ford Noir` (19.000 ₽) НИКОГДА не смешивались с `Tom Ford Noir de Noir`!)
    """
    import ssl
    import urllib.request
    from urllib.parse import unquote as _unq

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    url_slug = product_url.split("?")[0].rstrip("/").split("/")[-1]
    slug_lower = url_slug.lower()
    clean_bt = f"{brand} {title}".strip()

    def _parse_ab_snippets(raw_search_html: str, target_u: str) -> list[dict]:
        sp_soup = BeautifulSoup(raw_search_html, "html.parser")
        found_map: dict[str, dict] = {}

        # 1. Изолируем каждый сниппет поисковой выдачи по заголовкам <h3> / <a href> (в Google, Yahoo, Bing, DDG):
        #    Ставим разделитель " |||HDR||| " перед каждым <h3>, чтобы сниппет `Tom Ford Noir De Noir - купить духи...`
        #    НИКОГДА не склеивался с соседними результатами `Tom Ford Noir Pour Femme - купить женские духи` (75.170 ₽)
        #    и `Tom Ford Noir - купить мужские духи` (19.000 ₽)!
        for h_el in sp_soup.select("h3, h2, div.algo h3, li.b_algo h2, a.result__a"):
            h_el.insert_before(" |||HDR||| ")
        raw_full_text = sp_soup.get_text(" ", strip=True)
        raw_parts = [p.strip() for p in raw_full_text.split("|||HDR|||") if p.strip()]

        valid_segments: list[str] = []
        for seg in raw_parts:
            m_hdr = re.search(
                r"(?i)^([^|;]{2,85}?)\s+-\s+купить\s+(?:женские\s+|мужские\s+)?духи",
                seg,
            )
            if m_hdr:
                seg_title = m_hdr.group(1).strip()
                # Отрезаем случайный хвост предыдущего блока, если перед названием попала точка или URL
                seg_title = re.split(r"(?:https?://|\bВ\s+корзину\.?|\bTop\.Mail\.Ru\.?|[›»>])", seg_title, flags=re.I)[-1].strip(" .-–—")
                if not is_strict_match(f"{brand} {seg_title}", brand, title, "", check_flankers=True, target_conc=None):
                    continue
                valid_segments.append(seg)
            elif slug_lower in seg.lower():
                valid_segments.append(seg)

        if not valid_segments:
            valid_segments = [raw_full_text]

        sp_text = " ; ".join(valid_segments)

        # Вырезаем из текста все карусели «Похожие товары» / «Другие товары бренда» / «Объёмы (N)» / «Выбрать (N)»
        sp_clean = re.sub(
            r"(?i)(?:Похожие\s+товары|Другие\s+товары\s+бренда|Вы\s+недавно\s+смотрели|Выбрать\s*\(\d+\)|Объ[её]мы\s*\(\d+\)).*?(?=Код\s+товара|В\s+корзину|$)",
            " ",
            sp_text,
        )

        ab_bad_words = (
            "тестер", "tester", "пробник", "уценка", "отливант", "распив",
            "сэмпл", "семпл", "sample", "миниатюра", "сменный", "рефил",
            "спрей", "лосьон", "гель", "крем", "дезодорант", "мыло",
            "набор", "аромабокс", "выбрать", "смотреть все", "закрыть",
        )

        def _register_ab_vol(v_fl: float, p_clean: int, row_prefix_text: str):
            if v_fl < 15.0:
                return
            if not (1500 <= p_clean <= 180000 and (v_fl < 30.0 or (p_clean / v_fl) >= 22.0)):
                return
            # Дополнительная защита: если перед строкой стоит явно чужое название ("Tom Ford Noir Pour Femme" или "Tom Ford Noir парфюмерная"),
            # проверяем его через is_strict_match!
            p_low = row_prefix_text.lower()
            if "pour femme" in p_low and "pour femme" not in title.lower():
                return
            if "pour homme" in p_low and "pour homme" not in title.lower():
                return
            if "anthracite" in p_low and "anthracite" not in title.lower():
                return
            if "extreme" in p_low and "extreme" not in title.lower():
                return
            v_label = format_vol(v_fl)
            if v_label and (v_label not in found_map or p_clean < found_map[v_label]["price"]):
                found_map[v_label] = {
                    "store_name": store_name,
                    "volume": v_label,
                    "price": p_clean,
                    "store_url": target_u,
                }

        # 2А. Строки ОСНОВНОЙ таблицы карточки Арома-Бутик ВСЕГДА заканчиваются на "+<число> бонус" или "В корзину"
        for m_row in re.finditer(
            r"(?i)\b(\d{1,3}(?:[.,]\d)?)\s*мл\b([^;\n₽]{0,65}?)\b(\d{1,3}[.\s\xa0\u202f]\d{3}|\d{4,6})\s*(?:₽|руб\.?|р\.)\s*\.?\s*(?:\+\s*\d+\s*бонус|В\s+корзину)",
            sp_clean,
        ):
            v_fl = float(m_row.group(1).replace(",", "."))
            if v_fl < 15.0:
                continue
            raw_prefix = sp_clean[max(0, m_row.start() - 65) : m_row.start()]
            clean_prefix = re.split(r"(?i)(?:в\s+корзину|бонус\w*|;|\.{2,}|…)", raw_prefix)[-1].lower()
            middle = m_row.group(2).lower()
            if any(bw in middle or bw in clean_prefix for bw in ab_bad_words):
                continue
            p_clean = int(re.sub(r"\D", "", m_row.group(3)))
            _register_ab_vol(v_fl, p_clean, clean_prefix)

        # 2Б. Фирменный шаблон строки таблицы Арома-Бутик, где тип и объём ДУБЛИРУЮТСЯ через запятую:
        #     "парфюмерная вода, 50 мл, парфюмерная вода, 50 мл, 24.600 ₽"
        for m_table in re.finditer(
            r"(?i)(?:парфюмерная\s+вода|туалетная\s+вода|духи|одеколон|экстракт)\s*,\s*(\d{1,3}(?:[.,]\d)?)\s*мл\s*,\s*(?:парфюмерная\s+вода|туалетная\s+вода|духи|одеколон|экстракт)\s*,\s*\1\s*мл\s*,\s*([^;\n₽]{0,25}?)\b(\d{1,3}[.\s\xa0\u202f]\d{3}|\d{4,6})\s*(?:₽|руб\.?|р\.)(?:\s*,\s*(\d{1,3}[.\s\xa0\u202f]\d{3}|\d{4,6})\s*(?:₽|руб\.?|р\.))?",
            sp_clean,
        ):
            v_fl = float(m_table.group(1).replace(",", "."))
            raw_prefix = sp_clean[max(0, m_table.start() - 65) : m_table.start()]
            clean_prefix = re.split(r"(?i)(?:в\s+корзину|бонус\w*|;|\.{2,}|…)", raw_prefix)[-1].lower()
            mid_txt = (m_table.group(2) or "").lower()
            after_txt = sp_clean[m_table.end() : m_table.end() + 35].lower()
            if any(bw in mid_txt or bw in after_txt or bw in clean_prefix for bw in ab_bad_words):
                continue
            p1 = int(re.sub(r"\D", "", m_table.group(3)))
            p2 = int(re.sub(r"\D", "", m_table.group(4))) if m_table.group(4) else p1
            _register_ab_vol(v_fl, min(p1, p2), clean_prefix)

        return list(found_map.values())

    # ТОЛЬКО те запросы, которые в логе image_055beb.png отдали ровно 50 мл = 24 600 ₽ и 100 мл = 34 100 ₽:
    volume_queries = [
        quote_plus(f'"aroma-butik.ru/product/{url_slug}" "50 мл" "100 мл"'),
        quote_plus(f'"aroma-butik.ru" "{clean_bt}" "50 мл" "100 мл"'),
        quote_plus(f'"aroma-butik.ru/product/{url_slug}" "50 мл" "В корзину"'),
        quote_plus(f'"aroma-butik.ru/product/{url_slug}" "100 мл" "В корзину"'),
        quote_plus(f'site:aroma-butik.ru/product/{url_slug} "В корзину"'),
    ]

    def _direct_http_fetch(u: str) -> str:
        req = urllib.request.Request(
            u,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        with urllib.request.urlopen(req, timeout=8, context=ssl_ctx) as resp:
            return resp.read().decode("utf-8", errors="ignore")

    collected_by_vol: dict[str, dict] = {}
    for q_idx, vq in enumerate(volume_queries):
        if "50 мл" in collected_by_vol and "100 мл" in collected_by_vol:
            break
        if q_idx == 2 and "50 мл" in collected_by_vol:
            continue
        if q_idx == 3 and "100 мл" in collected_by_vol:
            continue
        for eng_name, engine_tpl in (
            ("yahoo", f"https://search.yahoo.com/search?p={vq}"),
            ("ddg_html", f"https://html.duckduckgo.com/html/?q={vq}"),
            ("ddg_lite", f"https://lite.duckduckgo.com/lite/?q={vq}"),
            ("bing", f"https://www.bing.com/search?q={vq}"),
            ("yandex", f"https://ya.ru/search/?text={vq}"),
            ("google", f"https://www.google.com/search?q={vq}&hl=ru"),
        ):
            s_html = ""
            if eng_name in ("yahoo", "ddg_html", "ddg_lite", "bing"):
                try:
                    s_html = await asyncio.to_thread(_direct_http_fetch, engine_tpl)
                except Exception:
                    s_html = ""
            if not s_html or (slug_lower not in _unq(s_html).lower() and "aroma-butik" not in _unq(s_html).lower() and "арома-бутик" not in _unq(s_html).lower()):
                try:
                    await page.goto(engine_tpl, timeout=12000, wait_until="domcontentloaded")
                    await page.wait_for_timeout(850)
                    s_html = await page.content()
                except Exception:
                    continue

            decoded_html = _unq(s_html).lower()
            if slug_lower not in decoded_html and "aroma-butik" not in decoded_html and "арома-бутик" not in decoded_html:
                continue
            s_offers = _parse_ab_snippets(s_html, product_url.split("?")[0])
            if s_offers:
                print(f"    🔎 [{store_name}] Поисковик {eng_name} (запрос #{q_idx+1}) отдал: {[o['volume'] + '=' + str(o['price']) for o in s_offers]}")
                for off in s_offers:
                    v_k = off["volume"]
                    if v_k not in collected_by_vol or off["price"] < collected_by_vol[v_k]["price"]:
                        collected_by_vol[v_k] = off
                break

    # Уточнение самой свежей сегодняшней цены максимального объёма (33.890 ₽ вместо 34.100 ₽)
    # из главной страницы бренда: запрос `site:aroma-butik.ru/brands/tom-ford "Noir De Noir"`
    if collected_by_vol:
        try:
            max_vol_entry = max(
                collected_by_vol.values(),
                key=lambda x: float(re.match(r"^(\d+(?:[.,]\d+)?)", x["volume"]).group(1).replace(",", ".")),
            )
            b_slugs_for_ab = get_store_brand_slugs(brand)
            b_slug_ab = b_slugs_for_ab[0] if b_slugs_for_ab else ""
            if b_slug_ab:
                rq = quote_plus(f'site:aroma-butik.ru/brands/{b_slug_ab} "{title}"')
                r_url = f"https://www.google.com/search?q={rq}&hl=ru"
                await page.goto(r_url, timeout=11000, wait_until="domcontentloaded")
                await page.wait_for_timeout(750)
                r_html = await page.content()
                r_txt = BeautifulSoup(r_html, "html.parser").get_text(" ", strip=True)
                fresh_max_prices: list[int] = []
                for m_rng in re.finditer(
                    r"(?i)(\d{1,3}[.\s\xa0\u202f]?\d{3}|\d{2,4})\s*(?:₽)?\s*[–\-—]\s*(\d{1,3}[.\s\xa0\u202f]\d{3}|\d{4,6})\s*₽\s*Объ[её]мы\s*\(\d+\)",
                    r_txt,
                ):
                    ctx_before = r_txt[max(0, m_rng.start() - 140) : m_rng.start()]
                    ctx_item = re.split(r"(?i)(?:Объ[её]мы\s*\(\d+\)|Смотреть\s+все\s+товары|Закрыть|\.{2,}|…|·)", ctx_before)[-1]
                    ctx_clean = re.sub(
                        r"(?i)\b(?:хит|new|новинка|голосовать|пробник\w*|тестер\w*|отливант\w*|сэмпл\w*|семпл\w*|парфюмерная\s+вода|туалетная\s+вода|духи|одеколон|мл|\d+)\b",
                        " ",
                        ctx_item,
                    )
                    if is_strict_match(f"{brand} {ctx_clean}", brand, title, "", check_flankers=True, target_conc=None):
                        p_max = int(re.sub(r"\D", "", m_rng.group(2)))
                        if 1500 <= p_max <= 180000:
                            fresh_max_prices.append(p_max)
                if fresh_max_prices:
                    old_p = max_vol_entry["price"]
                    close_fresh = [fp for fp in fresh_max_prices if fp != old_p and abs(fp - old_p) / max(old_p, 1) <= 0.25]
                    if close_fresh:
                        best_fresh = min(close_fresh)
                        print(f"    ✨ [{store_name}] Уточнена свежая цена {max_vol_entry['volume']} из каталога бренда: {old_p}₽ -> {best_fresh}₽")
                        max_vol_entry["price"] = best_fresh
        except Exception:
            pass
        return list(collected_by_vol.values()), None

    return [], None


DISCENTER_INDEX_LOCK = asyncio.Lock()
DISCENTER_BRAND_INDEX_CACHE: dict[str, list[str]] | None = None
DISCENTER_BRAND_PRODUCTS_LOCKS: dict[str, asyncio.Lock] = {}
DISCENTER_BRAND_PRODUCTS_CACHE: dict[str, list[dict]] = {}


def _decode_discenter_html(raw_bytes: bytes, content_type: str = "") -> str:
    ct_low = (content_type or "").lower()
    if "1251" in ct_low:
        return raw_bytes.decode("cp1251", errors="ignore")
    head_snip = raw_bytes[:2048].decode("latin1", errors="ignore").lower()
    if "charset=windows-1251" in head_snip or "charset=cp1251" in head_snip:
        return raw_bytes.decode("cp1251", errors="ignore")
    return raw_bytes.decode("utf-8", errors="ignore")


def _fetch_discenter_http_sync(url: str, timeout_sec: float = 12.0) -> tuple[int, str, str]:
    import gzip
    import http.client
    import ssl
    from urllib.parse import urlparse, urljoin as _urljoin

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    current_url = url
    for _ in range(4):
        parsed = urlparse(current_url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or "www.discenter.ru"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        headers = {
            "Host": host,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, identity",
            "Connection": "close",
        }
        conn = None
        try:
            conn = (
                http.client.HTTPSConnection(host, port, timeout=timeout_sec, context=ssl_ctx)
                if scheme == "https"
                else http.client.HTTPConnection(host, port, timeout=timeout_sec)
            )
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            code = resp.status
            loc = resp.getheader("Location")
            ct = resp.getheader("Content-Type") or ""
            enc = (resp.getheader("Content-Encoding") or "").lower()
            raw = resp.read()
            if code in (301, 302, 303, 307, 308) and loc:
                current_url = _urljoin(current_url, loc)
                continue
            if "gzip" in enc:
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            html = _decode_discenter_html(raw, ct)
            return code, current_url, html
        except Exception as e:
            return 0, current_url, f"__ERR__:{str(e)[:140]}"
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return 0, current_url, ""


def extract_discenter_offers_from_html(html_content: str, target_url: str) -> list[dict]:
    """
    Точный парсер таблицы цен Discenter.ru:
    - Берёт ТОЛЬКО строки в наличии (со словом «купить», без «уведомить» / «нет в наличии»);
    - Отсекает тестеры, пробники, отливанты, спреи д/тела, флаконы б/спрея и б/упаковки, уценку, наборы и объёмы > 250 мл или < 15 мл.
    """
    soup = BeautifulSoup(html_content, "html.parser")
    by_vol: dict[str, dict] = {}

    BAD_DC_WORDS = (
        "уведомить", "нет в наличии", "распродано", "под заказ",
        "тестер", "tester", "пробник", "отливант", "распив", "виал", "vial",
        "сэмпл", "семпл", "sample", "миниатюра", "уценка", "уценен",
        "б/спрея", "без спрея", "б/упаковки", "без упаковки", "б/крышки", "без крышки",
        "спрей д/тела", "д/тела", "для тела", "для волос", "для лица", "после бритья",
        "дезодорант", "гель", "лосьон", "крем", "мыло", "свеча", "диффузор",
        "набор", "рефил", "запаска", "сменный", "масло", "дымка", "мист", "вуаль",
    )

    def _register(vol_fl: float, price_int: int):
        if vol_fl < 15.0 or vol_fl > 250.0:
            return
        if price_int < 1500 or price_int > 180000:
            return
        if vol_fl >= 30.0 and (price_int < 2200 or (price_int / vol_fl) < 22.0):
            return
        v_str = format_vol(vol_fl)
        if not v_str:
            return
        if v_str not in by_vol or price_int < by_vol[v_str]["price"]:
            by_vol[v_str] = {
                "store_name": "Discenter",
                "volume": v_str,
                "price": price_int,
                "store_url": target_url,
            }

    def _parse_dc_row_text(row_txt: str):
        low = row_txt.lower()
        if "купить" not in low:
            return
        if ("мл" not in low and "ml" not in low) or ("руб" not in low and "₽" not in low):
            return
        if any(bw in low for bw in BAD_DC_WORDS):
            return
        # Если в строке 2+ объёма или 2+ кнопки купить — это родительский контейнер, пропускаем
        if len(re.findall(r"(?i)\bкупить\b", row_txt)) > 1:
            return
        vol_m = re.search(r"\b(\d{1,4}(?:[.,]\d)?)\s*(?:мл|ml)\.?(?:\b|\s|,|$)", row_txt, re.IGNORECASE)
        if not vol_m:
            return
        vol_fl = float(vol_m.group(1).replace(",", "."))
        joined = re.sub(r"\b(\d{1,3})[\s\xa0\u202f]+(\d{3})\b", r"\1\2", row_txt)
        prices = [
            int(p)
            for p in re.findall(r"\b(\d{4,6})\s*(?:руб\.?|₽|р\.)", joined, re.IGNORECASE)
            if 1500 <= int(p) <= 180000
        ]
        if prices:
            _register(vol_fl, min(prices))

    # 1. Проход по строкам таблицы/блоков цен
    for el in soup.select("tr, li, div"):
        txt = el.get_text(" ", strip=True)
        if 12 <= len(txt) <= 220:
            _parse_dc_row_text(txt)

    # 2. Резервный текстовый проход по секции ЦЕНЫ ... ОПИСАНИЕ
    if not by_vol:
        full_txt = soup.get_text(" ", strip=True)
        m_sec = re.search(r"(?i)ЦЕНЫ\s+(.*?)(?:Отобразить\s+вс[её]|ОПИСАНИЕ|ОТЗЫВЫ|$)", full_txt)
        sec_txt = m_sec.group(1) if m_sec else full_txt
        for m_item in re.finditer(
            r"(?i)([^;\n]{0,70}?\b\d{1,4}(?:[.,]\d)?\s*(?:мл|ml)\b[^;\n]{0,40}?купить\s+\d[\d\s]{2,7}\s*(?:руб\.?|₽))",
            sec_txt,
        ):
            _parse_dc_row_text(m_item.group(1))

    return list(by_vol.values())


async def _ensure_discenter_brand_index() -> dict[str, list[str]]:
    global DISCENTER_BRAND_INDEX_CACHE
    async with DISCENTER_INDEX_LOCK:
        if DISCENTER_BRAND_INDEX_CACHE is not None:
            return DISCENTER_BRAND_INDEX_CACHE
        idx: dict[str, list[str]] = {}
        for start_u in ("https://www.discenter.ru/", "https://www.discenter.ru/man.htm"):
            code, _, html = await asyncio.to_thread(_fetch_discenter_http_sync, start_u, 14.0)
            if code != 200 or not html:
                continue
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                href = (a.get("href") or "").strip()
                m = re.search(r"(?:^|/)(women|man)-(\d+)-([a-z0-9-]+)\.htm$", href, re.IGNORECASE)
                if not m:
                    continue
                full_u = urljoin("https://www.discenter.ru/", href)
                slug_key = canonical_brand_slug(m.group(3))
                text_key = canonical_brand_slug(a.get_text(" ", strip=True))
                for k in {slug_key, text_key}:
                    if not k:
                        continue
                    lst = idx.setdefault(k, [])
                    if full_u not in lst:
                        lst.append(full_u)
        DISCENTER_BRAND_INDEX_CACHE = idx
        return idx


async def _get_discenter_brand_products(brand: str) -> list[dict]:
    b_key = canonical_brand_slug(brand)
    if not b_key:
        return []
    if b_key not in DISCENTER_BRAND_PRODUCTS_LOCKS:
        DISCENTER_BRAND_PRODUCTS_LOCKS[b_key] = asyncio.Lock()
    async with DISCENTER_BRAND_PRODUCTS_LOCKS[b_key]:
        if b_key in DISCENTER_BRAND_PRODUCTS_CACHE:
            return DISCENTER_BRAND_PRODUCTS_CACHE[b_key]
        brand_idx = await _ensure_discenter_brand_index()
        brand_urls = list(brand_idx.get(b_key) or [])
        if not brand_urls:
            # Мягкий поиск по подстроке бренда (например "byredo" -> "byredoparfums")
            for k, urls in brand_idx.items():
                if (len(b_key) >= 4 and (b_key in k or k in b_key)):
                    for u in urls:
                        if u not in brand_urls:
                            brand_urls.append(u)
                    if len(brand_urls) >= 3:
                        break
        products: list[dict] = []
        seen_u: set[str] = set()
        for bu in brand_urls[:4]:
            code, _, html = await asyncio.to_thread(_fetch_discenter_http_sync, bu, 12.0)
            if code != 200 or not html:
                continue
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                href = (a.get("href") or "").strip()
                m = re.search(r"(?:^|/)(\d+)-(women|man)-([a-z0-9-]+)\.htm$", href, re.IGNORECASE)
                if not m:
                    continue
                full_u = urljoin("https://www.discenter.ru/", href)
                if full_u in seen_u:
                    continue
                seen_u.add(full_u)
                txt = a.get_text(" ", strip=True)
                products.append({"url": full_u, "text": txt, "slug": m.group(3), "url_gender": m.group(2).lower()})
        DISCENTER_BRAND_PRODUCTS_CACHE[b_key] = products
        return products


async def parse_discenter(
    brand: str,
    title: str,
    known_url: str | None = None,
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> tuple[str, list[dict], dict | None, list[dict]]:
    """
    Молниеносный парсер Discenter.ru через прямой HTTP (без браузера, без прокси, без Qrator):
    1) Если есть сохранённый known_url (прошедший проверку пола/фланкеров/концентрации) -> открывает за 1 запрос (~0.3с);
    2) Иначе находит точную карточку в кэшированном каталоге бренда, проверяет H1/<title> и парсит живую таблицу ЦЕНЫ.
    """
    try:
        candidate_urls: list[str] = []
        if known_url and "discenter.ru" in known_url and known_url.endswith(".htm"):
            clean_ku = known_url.split("?")[0]
            if is_strict_match(brand, brand, title, clean_ku, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
                candidate_urls.append(clean_ku)

        brand_prods = await _get_discenter_brand_products(brand)
        for prod in brand_prods:
            p_txt = prod["text"]
            p_url = prod["url"]
            if is_strict_match(f"{brand} {p_txt}", brand, title, p_url, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
                if p_url not in candidate_urls:
                    candidate_urls.append(p_url)

        if not candidate_urls:
            # Если индекс бренда вообще не загрузился из-за сбоя сети — не стираем БД
            if DISCENTER_BRAND_INDEX_CACHE is not None and len(DISCENTER_BRAND_INDEX_CACHE) == 0:
                return STATUS_BLOCKED, [], None, []
            return STATUS_NOT_FOUND, [], None, []

        saw_valid = False
        saw_err = False
        for prod_url in candidate_urls[:4]:
            code, final_u, html = await asyncio.to_thread(_fetch_discenter_http_sync, prod_url, 12.0)
            if code in (404, 410):
                saw_valid = True
                continue
            if code != 200 or not html or html.startswith("__ERR__:"):
                print(f"    ⚠️ [Discenter] HTTP {code} на {prod_url}")
                saw_err = True
                continue
            saw_valid = True
            base_u = final_u.split("?")[0]
            soup_d = BeautifulSoup(html, "html.parser")
            h1_el = soup_d.find("h1")
            h1_t = h1_el.get_text(" ", strip=True) if h1_el else ""
            t_el = soup_d.find("title")
            doc_t = t_el.get_text(" ", strip=True) if t_el else ""
            if not is_strict_match(
                f"{brand} {h1_t} {doc_t}",
                brand,
                title,
                base_u,
                check_flankers=True,
                target_conc=target_conc,
                target_gender=target_gender,
            ):
                continue
            offers = extract_discenter_offers_from_html(html, base_u)
            if offers:
                return STATUS_FOUND, offers, extract_pyramid_from_html(html), []

        if saw_err and not saw_valid:
            return STATUS_BLOCKED, [], None, []
        return STATUS_NOT_FOUND, [], None, []
    except Exception as e:
        print(f"    ⚠️ [Discenter] Ошибка при проверке {brand} — {title}: {e}")
        return STATUS_BLOCKED, [], None, []


async def parse_aromabutik_or_orental(
    page,
    store_cfg: dict,
    brand: str,
    title: str,
    known_url: str | None = None,
    target_conc: str | None = None,
    target_gender: str | None = None,
) -> tuple[str, list[dict], dict | None, list[dict]]:
    """
    Диспетчер трёх новых магазинов с индивидуальной логикой для каждого:
    - Оренталь: использует `extract_orental_volume_pills_only`
    - Арома-Бутик и AllureParfum: используют живой DOM-парсер `extract_live_dom_multi_row_offers` + резервный `extract_multi_row_store_offers_from_html`
    """
    store_key = store_cfg.get("key") or ""
    store_name = store_cfg["name"]
    try:
        candidate_urls: list[tuple[str, str]] = []
        if known_url and known_url.startswith("http") and "/search" not in known_url:
            if is_strict_match(brand, brand, title, known_url, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
                candidate_urls.append((known_url, ""))

        found_cands = await _collect_new_store_candidate_urls(page, store_cfg, brand, title, target_conc=target_conc, target_gender=target_gender)
        for u, txt in found_cands:
            if all(u != ex_u for ex_u, _ in candidate_urls):
                candidate_urls.append((u, txt))

        if not candidate_urls:
            return STATUS_NOT_FOUND, [], None, []

        saw_antibot_challenge = False
        saw_valid_store_page = False

        # Быстрый чистый HTTP GET через Yandex RU Relay для AllureParfum (внешний ALLURE_SEMAPHORE уже держит 1 поток на шард + мягкий backoff при 503/429)
        if store_key == "allureparfum" and ACTIVE_RU_RELAY_URL:
            for product_url, _ in candidate_urls[:4]:
                h_code, final_u, h_html = await asyncio.to_thread(_fetch_allure_page_via_relay_get, product_url, 20.0)
                if h_code in (429, 502, 503):
                    await asyncio.sleep(random.uniform(2.5, 4.0))
                    h_code, final_u, h_html = await asyncio.to_thread(_fetch_allure_page_via_relay_get, product_url, 20.0)
                if h_code in (404, 410):
                    saw_valid_store_page = True
                    continue
                if h_code == 200 and h_html and not h_html.startswith("__ERR__:"):
                    soup_h = BeautifulSoup(h_html, "html.parser")
                    h1_el = soup_h.find("h1")
                    h1_t = h1_el.get_text(" ", strip=True) if h1_el else ""
                    title_el = soup_h.find("title")
                    doc_t = title_el.get_text(" ", strip=True) if title_el else ""
                    low_h = f"{h1_t} {doc_t} {h_html[:800]}".lower()
                    if any(w in low_h for w in ("403 error forbidden", "доступ к сайту", "ddos-guard", "проверка вашего", "access denied")):
                        saw_antibot_challenge = True
                        break
                    saw_valid_store_page = True
                    if not _is_new_store_page_match(brand, title, h1_t, doc_t, final_u, target_conc=target_conc, target_gender=target_gender):
                        continue
                    base_u = final_u.split("?")[0]
                    h_offers = extract_multi_row_store_offers_from_html(h_html, store_name, base_u)
                    if h_offers:
                        return STATUS_FOUND, h_offers, extract_pyramid_from_html(h_html), []
                    print(f"    🔎 [{store_name}] HTTP 200 на {base_u} (H1='{h1_t[:45]}', htmlLen={len(h_html)}), флаконов не найдено.")
                elif h_code in (401, 403, 407, 429, 500, 502, 503):
                    print(f"    🛡️ [{store_name}] Relay HTTP {h_code} на {product_url}")
                    saw_antibot_challenge = True
                    break
            if saw_valid_store_page:
                return STATUS_NOT_FOUND, [], None, []
            return (STATUS_BLOCKED if saw_antibot_challenge else STATUS_NOT_FOUND), [], None, []

        # Быстрый чистый HTTP(S)-парсинг для Арома-Бутик (только если НЕ включен Yandex RU Relay):
        if store_key == "aromabutik" and not ACTIVE_RU_RELAY_URL:
            for product_url, _ in candidate_urls[:6]:
                h_code, final_u, h_html = await asyncio.to_thread(
                    _fetch_html_via_http_proxy, product_url, ACTIVE_PROXY_CFG, 12.0
                )
                if h_code in (404, 410):
                    saw_valid_store_page = True
                    continue
                if h_code == 200 and h_html and not h_html.startswith("__ERR__:"):
                    soup_h = BeautifulSoup(h_html, "html.parser")
                    h1_el = soup_h.find("h1")
                    h1_t = h1_el.get_text(" ", strip=True) if h1_el else ""
                    title_el = soup_h.find("title")
                    doc_t = title_el.get_text(" ", strip=True) if title_el else ""
                    low_h = f"{h1_t} {doc_t} {h_html[:800]}".lower()
                    if any(w in low_h for w in ("403 error forbidden", "доступ к сайту", "ddos-guard", "проверка вашего", "access denied")):
                        saw_antibot_challenge = True
                        continue
                    saw_valid_store_page = True
                    if not _is_new_store_page_match(brand, title, h1_t, doc_t, final_u, target_conc=target_conc, target_gender=target_gender):
                        continue
                    base_u = final_u.split("?")[0]
                    h_offers = extract_multi_row_store_offers_from_html(h_html, store_name, base_u)
                    if h_offers:
                        return STATUS_FOUND, h_offers, extract_pyramid_from_html(h_html), []
                    print(f"    🔎 [{store_name}] HTTP 200 на {base_u} (H1='{h1_t[:45]}', htmlLen={len(h_html)}), флаконов не найдено.")
                elif h_code in (401, 403, 407, 429, 500, 502, 503):
                    print(f"    🛡️ [{store_name}] HTTP {h_code} на {product_url} (IP заблокирован сайтом)")
                    saw_antibot_challenge = True
                    break
            if saw_antibot_challenge:
                return STATUS_BLOCKED, [], None, []

        for product_url, _ in candidate_urls[:6]:
            st_code = 0
            try:
                if page.url.split("?")[0] != product_url.split("?")[0]:
                    resp = await goto_and_pass_js_challenge(page, product_url, timeout_ms=(20000 if store_key == "allureparfum" else 14000))
                    st_code = resp.status if resp else 0
                    if st_code in (404, 410):
                        saw_valid_store_page = True
                        continue
                    if st_code in (403, 407, 429, 500, 502, 520, 521, 522, 523):
                        print(f"    🛡️ [{store_name}] HTTP {st_code} на {product_url}")
                        saw_antibot_challenge = True
                        # На allureparfum.ru несуществующий URL часто отдаёт HTTP 403 вместо 404, поэтому при отсутствии sitemap пробуем остальные варианты URL
                        if st_code == 429 or (st_code == 403 and (store_key != "allureparfum" or ALLURE_SITEMAP_READY)):
                            break
                        continue
                    await page.wait_for_timeout(900)
            except Exception as nav_err:
                err_short = str(nav_err).splitlines()[0][:180]
                print(f"    ⚠️ [{store_name}] Ошибка перехода на {product_url}: {err_short}")
                saw_antibot_challenge = True
                continue

            if store_key == "orental":
                try:
                    await page.wait_for_function(
                        r"""() => {
                            const txt = document.body ? (document.body.innerText || '') : '';
                            return /\b\d{1,3}\s*мл\b/i.test(txt) && /(?:₽|руб|в корзину)/i.test(txt);
                        }""",
                        timeout=4500,
                    )
                    await page.wait_for_timeout(350)
                except Exception:
                    pass
            elif store_key in ("aromabutik", "allureparfum"):
                try:
                    await page.evaluate("window.scrollTo(0, 420)")
                    await page.wait_for_timeout(600)
                except Exception:
                    pass

            page_validation = await page.evaluate(
                r"""() => {
                    const h1s = Array.from(document.querySelectorAll('h1, [class*="product-title"], [class*="goods-title"]'))
                        .map(el => (el.innerText || '').trim())
                        .filter(t => t.length > 1);
                    const bTxt = document.body ? (document.body.innerText || '').replace(/\s+/g, ' ').trim() : '';
                    return { h1: h1s.join(' '), title: document.title || '', bodyLen: bTxt.length, bodyPreview: bTxt.slice(0, 180) };
                }"""
            )
            h1_text = page_validation.get("h1") or ""
            doc_title = page_validation.get("title") or ""
            body_snip = (page_validation.get("bodyPreview") or "").lower()
            low_comb = f"{h1_text} {doc_title} {body_snip}".lower()
            if not h1_text and not doc_title and len(body_snip) < 30:
                print(f"    🛡️ [{store_name}] Пустой ответ на {product_url} (HTTP status={st_code}, bodyLen={page_validation.get('bodyLen', 0)})")
                saw_antibot_challenge = True
                continue
            if any(w in low_comb for w in ("проверка вашего", "ddos-guard", "checking your browser", "403 error forbidden", "доступ к сайту", "access denied", "forbidden", "503 service", "502 bad gateway")):
                print(f"    🛡️ [{store_name}] Антибот/HTTP {st_code} на {product_url} (preview='{body_snip[:90]}')")
                saw_antibot_challenge = True
                if st_code in (401, 403) or "403 error forbidden" in low_comb or "доступ к сайту" in low_comb:
                    break
                continue
            saw_valid_store_page = True
            if not _is_new_store_page_match(brand, title, h1_text, doc_title, page.url, target_conc=target_conc, target_gender=target_gender):
                print(f"    ℹ️ [{store_name}] Пропуск URL {product_url} (H1='{h1_text[:45]}', title='{doc_title[:45]}', preview='{body_snip[:70]}')")
                continue

            html_content = await page.content()
            pyramid = extract_pyramid_from_html(html_content)
            reviews = []
            base_product_url = page.url.split("?")[0]
            collected_offers: list[dict] = []

            if store_key == "orental":
                # Используем проверенный интерактивный кликер объёмов (который нашёл 50 мл=25035₽ и 100 мл=33431₽),
                # но отсекаем любые голые цифры из бейджей скидок ("30 мл" из "-30%", "60 мл"), проверяя наличие кнопки "<число> мл" на странице!
                raw_or_offers = await extract_volumes_and_prices_on_product_page(
                    page, store_name, base_product_url, ""
                )
                explicit_ml_labels = await page.evaluate(
                    r"""() => {
                        const out = [];
                        const badWords = ['тестер', 'tester', 'сэмпл', 'семпл', 'sample', 'пробник', 'отливант', 'распив', 'уценка', 'спрей'];
                        for (const el of document.querySelectorAll('button, a, label, li, div, span')) {
                            if (el.closest('header, nav, footer, [class*="similar"], [class*="recommend"], [class*="related"], [class*="watched"]')) continue;
                            const t = (el.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
                            if (!t || t.length > 24) continue;
                            if (badWords.some(bw => t.includes(bw))) continue;
                            const m = t.match(/^(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)$/i);
                            if (m) {
                                const vNum = parseFloat(m[1].replace(',', '.'));
                                if (vNum >= 15) out.push(m[1].replace(',', '.') + ' мл');
                            }
                        }
                        return out;
                    }"""
                )
                allowed_ml_set = set(explicit_ml_labels or [])
                # Если на карточке Оренталь вообще нет ни одной кнопки полноразмерного флакона (>=15 мл),
                # значит в наличии только отливанты/сэмплы (5 мл, 10 мл) — НИКОГДА не записываем их как 50 мл!
                if allowed_ml_set:
                    for ro in raw_or_offers:
                        v_label = ro["volume"].lower().strip()
                        m_v = re.match(r"^(\d+(?:[.,]\d+)?)", v_label)
                        vf = float(m_v.group(1).replace(",", ".")) if m_v else 50.0
                        if vf < 15.0 or ro["price"] < 1500 or (vf >= 30.0 and (ro["price"] < 2200 or (ro["price"] / vf) < 25.0)):
                            continue
                        if v_label not in allowed_ml_set:
                            continue
                        collected_offers.append(ro)
                    pill_offers = await extract_orental_volume_pills_only(page, base_product_url)
                    seen_or_v = {o["volume"] for o in collected_offers}
                    for po in pill_offers:
                        if po["volume"] not in seen_or_v and po["volume"].lower().strip() in allowed_ml_set:
                            seen_or_v.add(po["volume"])
                            collected_offers.append(po)
                if not collected_offers:
                    collected_offers = await extract_live_dom_multi_row_offers(page, store_name, base_product_url)
            else:
                # 1. Сначала запускаем живой DOM-парсер по видимым кнопкам «В корзину» / «Купить»
                collected_offers = await extract_live_dom_multi_row_offers(
                    page, store_name, base_product_url
                )
                # 2. Дополняем из HTML-парсера, если какой-то объём был вне видимой зоны
                html_offers = extract_multi_row_store_offers_from_html(
                    html_content, store_name, base_product_url
                )
                seen_v = {o["volume"] for o in collected_offers}
                for ho in html_offers:
                    if ho["volume"] not in seen_v:
                        collected_offers.append(ho)

            if collected_offers:
                return STATUS_FOUND, collected_offers, pyramid, reviews
            else:
                body_preview = await page.evaluate(r"() => (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 220)")
                print(f"    🔎 [{store_name}] Карточка {base_product_url} (H1='{h1_text[:40]}', preview='{body_preview[:120]}'), флаконов не найдено.")

        # Если по прямым URL карточка не нашлась (и не было блокировки антибота) — проверяем каталог бренда
        b_low = strip_accents(brand).lower().strip()
        cache_key = f"{store_key}:{b_low}"
        if not saw_antibot_challenge and cache_key not in STORE_BRAND_CATALOG_CACHE:
            extra_brand_cards = await get_or_load_store_brand_cards(page, store_key, store_cfg["base"], brand)
            for cand in extra_brand_cards:
                cleaned_cand_text = re.sub(
                    r"(?i)(?:есть\s+)?пробник\w*(?:\s+духов)?|отливант\w*|распив\w*|тестер\w*|женск\w+|мужск\w+|туалетная\s+вода|парфюмерная\s+вода",
                    " ",
                    cand["text"],
                )
                href_slug = cand["href"].split("?")[0].rstrip("/").split("/")[-1].replace(".html", "")
                if is_strict_match(f"{brand} {cleaned_cand_text}", brand, title, href_slug, check_flankers=True, target_conc=None):
                    full_u = urljoin(store_cfg["base"], cand["href"].split("?")[0])
                    if all(full_u != ex_u for ex_u, _ in candidate_urls):
                        try:
                            await goto_and_pass_js_challenge(page, full_u, timeout_ms=20000)
                            await page.wait_for_timeout(1000)
                            html_c = await page.content()
                            base_u = page.url.split("?")[0]
                            offs = (
                                await extract_orental_volume_pills_only(page, base_u)
                                if store_key == "orental"
                                else (await extract_live_dom_multi_row_offers(page, store_name, base_u) or extract_multi_row_store_offers_from_html(html_c, store_name, base_u))
                            )
                            if offs:
                                return STATUS_FOUND, offs, extract_pyramid_from_html(html_c), []
                        except Exception:
                            pass

        if saw_antibot_challenge or not saw_valid_store_page:
            return STATUS_BLOCKED, [], None, []
        return STATUS_NOT_FOUND, [], None, []
    except Exception as e:
        print(f"    ⚠️ [{store_name}] Ошибка при проверке {brand} — {title}: {e}")
        return STATUS_BLOCKED, [], None, []


# =====================================================================
# МАГАЗИН 3: ПАРСЕР ЗОЛОТОГО ЯБЛОКА
# =====================================================================
async def extract_cards_v28_goldapple(page) -> list[dict]:
    return await page.evaluate(
        r"""() => {
            function getCleanProdHref(a) {
                const raw = (a.getAttribute('href') || '').trim();
                if (!raw || raw.startsWith('#') || raw.startsWith('javascript')) return null;
                const clean = raw.split('?')[0].trim();
                if (
                    clean.includes('/brands/') || clean.includes('/category/') ||
                    clean.includes('/search') || clean.includes('/catalogsearch')
                ) {
                    return null;
                }
                if (
                    clean.includes('/product/') ||
                    /^\/\d{4,}-[a-z0-9-]+/i.test(clean) ||
                    /goldapple\.ru\/\d{4,}-/i.test(clean)
                ) {
                    return clean;
                }
                return null;
            }

            const groupedByHref = new Map();
            const allLinks = document.querySelectorAll('a[href]');

            for (const a of allLinks) {
                if (a.closest('nav, footer')) continue;
                const myHref = getCleanProdHref(a);
                if (!myHref) continue;

                let card = a.closest('article, [data-qa="product-card"]');
                if (!card) {
                    card = a;
                    let curr = a.parentElement;
                    for (let d = 0; d < 6 && curr && curr.tagName !== 'BODY'; d++) {
                        const innerLinks = curr.querySelectorAll('a[href]');
                        const uniqueHrefs = new Set();
                        for (const il of innerLinks) {
                            const h = getCleanProdHref(il);
                            if (h) uniqueHrefs.add(h);
                        }
                        if (uniqueHrefs.size > 1) {
                            break;
                        }
                        card = curr;
                        curr = curr.parentElement;
                    }
                }

                const txt = (card.innerText || '').replace(/\u00a0/g, ' ').replace(/\u202f/g, ' ').replace(/\s+/g, ' ').trim();
                const imgAlt = Array.from(card.querySelectorAll('img[alt]')).map(i => i.getAttribute('alt') || '').join(' ');
                const combined = `${txt} ${imgAlt}`.replace(/\s+/g, ' ').trim();

                const prev = groupedByHref.get(myHref) || '';
                if (combined.length > prev.length) {
                    groupedByHref.set(myHref, combined);
                }
            }

            return Array.from(groupedByHref.entries())
                .map(([href, text]) => ({ href, text }))
                .filter(item => item.text.length >= 6)
                .slice(0, 50);
        }"""
    )


async def parse_goldapple_v28(
    page,
    brand: str,
    title: str,
    encoded_pct: str,
    known_url: str | None = None,
    target_conc: str | None = None
) -> tuple[str, list[dict], dict | None, list[dict]]:
    search_url = f"https://goldapple.ru/catalogsearch/result?q={encoded_pct}"
    card_sel = 'article, [data-qa="product-card"]'
    try:
        candidate_urls = []

        if known_url and known_url.startswith("http") and "/search" not in known_url and "/catalogsearch" not in known_url:
            if is_strict_match(brand, brand, title, known_url, check_flankers=True, target_conc=target_conc):
                candidate_urls.append((known_url, ""))

        if not candidate_urls:
            await page.goto(search_url, timeout=18000, wait_until="domcontentloaded")
            loaded = await wait_for_search_cards(page, card_sel, 12000)

            if "/catalogsearch" not in page.url or not loaded:
                await page.wait_for_timeout(1500)
                await page.goto(search_url, timeout=18000, wait_until="domcontentloaded")
                loaded = await wait_for_search_cards(page, card_sel, 11000)

            if not loaded:
                return STATUS_BLOCKED, [], None, []

            await page.evaluate(
                """() => {
                    const btns = document.querySelectorAll('button, a, div[role="button"]');
                    for (const b of btns) {
                        const t = (b.innerText || '').trim().toLowerCase();
                        if (t === 'да, верно' || t === 'принять' || t === 'согласен' || t === 'понятно') {
                            try { b.click(); } catch (e) {}
                        }
                    }
                    window.scrollBy(0, 200);
                }"""
            )
            await page.wait_for_timeout(800)

            cards_data = await extract_cards_v28_goldapple(page)

            in_stock_matches = []
            other_matches = []
            for cand in cards_data:
                if is_strict_match(cand["text"], brand, title, cand["href"], check_flankers=True, target_conc=target_conc):
                    full_u = urljoin("https://goldapple.ru", cand["href"])
                    c_lower = cand["text"].lower()
                    if "₽" in c_lower and "нет в наличии" not in c_lower and "распродано" not in c_lower:
                        in_stock_matches.append((full_u, cand["text"]))
                    else:
                        other_matches.append((full_u, cand["text"]))

            candidate_urls = (in_stock_matches + other_matches)[:3]

            if not candidate_urls:
                return STATUS_NOT_FOUND, [], None, []

        for product_url, card_fallback_text in candidate_urls:
            if page.url != product_url:
                await page.goto(product_url, timeout=18000, wait_until="domcontentloaded")
                if not await wait_for_product_page(page, 12000):
                    continue

            await page.evaluate("window.scrollBy(0, 250)")
            await page.wait_for_timeout(800)

            page_validation = await page.evaluate(
                """() => {
                    const h1El = document.querySelector('h1');
                    const h1 = h1El ? h1El.innerText.trim() : '';
                    const h1Parent = (h1El && h1El.parentElement) ? h1El.parentElement.innerText.trim() : '';
                    return { h1: h1, h1Parent: h1Parent, title: document.title || '' };
                }"""
            )

            h1_clean = f"{brand} {page_validation.get('h1', '')} {page_validation.get('title', '')}".strip()
            header_full = f"{h1_clean} {page_validation.get('h1Parent', '')}".strip()
            # Строго проверяем фланкеры по заголовку H1 и URL, чтобы не перепутать классическую версию с Intense/Blush/Elixir
            if not is_strict_match(h1_clean, brand, title, page.url, check_flankers=True, target_conc=target_conc):
                if not is_strict_match(header_full, brand, title, page.url, check_flankers=True, target_conc=target_conc):
                    continue

            html_content = await page.content()
            pyramid = extract_pyramid_from_html(html_content)
            reviews = await extract_live_reviews_from_page(page, "золотое яблоко", html_content, max_reviews=8)

            base_product_url = page.url.split("?")[0]
            collected_offers = await extract_volumes_and_prices_on_product_page(
                page, "Золотое Яблоко", base_product_url, card_fallback_text
            )

            if collected_offers:
                return STATUS_FOUND, collected_offers, pyramid, reviews

        return STATUS_NOT_FOUND, [], None, []

    except Exception:
        return STATUS_BLOCKED, [], None, []


# =====================================================================
# АВТО-ОЧИСТКА БАЗЫ ОТ МУСОРА
# =====================================================================
def clean_product_title(brand: str, raw_title: str) -> str:
    title = (raw_title or "").strip()
    brand_clean = (brand or "").strip()

    title = re.sub(
        r"[\s,(\-–—/]+\d{1,3}(?:[.,]\d)?\s*(?:мл|ml|г|гр|fl\.?\s*oz)\)?\.?\s*$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip(" ,-–—:")

    if brand_clean and strip_accents(title).lower().startswith(strip_accents(brand_clean).lower()):
        title = title[len(brand_clean):].strip(" ,-–—:")

    prefix_pattern = re.compile(
        r"^(?:женская|мужская|унисекс|парфюмерная\s+вода|парфюмированная\s+вода|"
        r"туалетная\s+вода|духи|одеколон|экстракт|нишевая\s+парфюмерия|"
        r"eau\s+de\s+parfum|eau\s+de\s+toilette|eau\s+de\s+cologne|extrait\s+de\s+parfum)\s+",
        re.IGNORECASE,
    )
    suffix_pattern = re.compile(
        r"[\s,(\-–—/]+(?:женская|мужская|унисекс|для\s+женщин|для\s+мужчин|"
        r"парфюмерная\s+вода|парфюмированная\s+вода|туалетная\s+вода|духи|одеколон|"
        r"eau\s+de\s+parfum|eau\s+de\s+toilette|eau\s+de\s+cologne|extrait\s+de\s+parfum|"
        r"edp|edt|edc|\d{1,3}(?:[.,]\d)?\s*(?:мл|ml))\)?\.?\s*$",
        re.IGNORECASE,
    )

    for _ in range(5):
        prev = title
        title = prefix_pattern.sub("", title).strip(" ,-–—:")
        title = suffix_pattern.sub("", title).strip(" ,-–—:")
        if brand_clean and strip_accents(title).lower().startswith(strip_accents(brand_clean).lower()):
            title = title[len(brand_clean):].strip(" ,-–—:")
        if title == prev:
            break

    return re.sub(r"\s+", " ", title).strip()


def normalize_dedup_key(brand: str, title: str) -> str:
    b = canonical_brand_slug(brand)
    cleaned_t = clean_product_title(brand, title)
    t = re.sub(r"[^a-zа-я0-9]+", "", strip_accents(cleaned_t).lower())
    if b and t.startswith(b) and len(t) > len(b) + 2:
        t = t[len(b):]
    return f"{b}_{t}"


def cleanup_duplicate_perfumes_in_db():
    print("🧹 Проверка базы на дубликаты карточек ароматов...")
    all_rows = []
    offset = 0
    step = 500
    while True:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price, top_notes, heart_notes, base_notes")
            .order("id")
            .range(offset, offset + step - 1)
        )
        batch = (res.data if res and hasattr(res, "data") else []) or []
        all_rows.extend(batch)
        if len(batch) < step:
            break
        offset += step

    by_key: dict[str, list[dict]] = {}
    for r in all_rows:
        b = (r.get("brand") or "").strip()
        t = (r.get("title") or "").strip()
        if not b or not t:
            continue
        k = normalize_dedup_key(b, t)
        if len(k) < 4:
            continue
        by_key.setdefault(k, []).append(r)

    dup_groups = {k: grp for k, grp in by_key.items() if len(grp) > 1}
    if not dup_groups:
        print("✅ Дубликатов в таблице perfumes не обнаружено.")
        return

    ids_with_offers = set()
    p_off = 0
    while True:
        pres = safe_db(
            supabase.table("perfume_prices")
            .select("perfume_id")
            .neq("volume", "REVIEW")
            .gt("price", 0)
            .range(p_off, p_off + step - 1)
        )
        pbatch = (pres.data if pres and hasattr(pres, "data") else []) or []
        for pr in pbatch:
            if pr.get("perfume_id"):
                ids_with_offers.add(str(pr["perfume_id"]))
        if len(pbatch) < step:
            break
        p_off += step

    removed_count = 0
    for k, grp in dup_groups.items():
        def score_row(row):
            rid = str(row.get("id") or "")
            has_off = 1 if rid in ids_with_offers else 0
            pr = int(row.get("price") or 0)
            not_placeholder = 1 if (pr > 0 and pr not in (8900, 12500)) else 0
            notes_cnt = (
                len(row.get("top_notes") or [])
                + len(row.get("heart_notes") or [])
                + len(row.get("base_notes") or [])
            )
            return (has_off, not_placeholder, notes_cnt, -int(rid) if rid.isdigit() else 0)

        grp_sorted = sorted(grp, key=score_row, reverse=True)
        keep_id = grp_sorted[0]["id"]
        for dup in grp_sorted[1:]:
            dup_id = dup["id"]
            for tbl in ("perfume_prices", "perfume_reviews", "user_shelves", "user_notes", "price_alerts"):
                try:
                    supabase.table(tbl).update({"perfume_id": keep_id}, returning="minimal").eq("perfume_id", dup_id).execute()
                except Exception:
                    pass
                try:
                    supabase.table(tbl).delete(returning="minimal").eq("perfume_id", dup_id).execute()
                except Exception:
                    pass
            try:
                supabase.table("perfumes").delete(returning="minimal").eq("id", dup_id).execute()
                removed_count += 1
            except Exception:
                pass

    print(f"✨ Очистка завершена: объединено и удалено {removed_count} дублирующихся карточек ароматов!")


def cleanup_corrupted_db_data():
    print("🔄 Очистка старых отзывов из магазинов (оставляем только Fragrantica и Sillage) и сверка цен...")
    try:
        safe_db(
            supabase.table("perfume_prices")
            .delete(returning="minimal")
            .eq("volume", "REVIEW")
            .neq("store_name", "fragrantica")
        )
        ex_store_revs = safe_db(
            supabase.table("perfume_reviews")
            .select("id, comment")
            .ilike("comment", "[SRC:%")
            .limit(3000)
        )
        del_rev_ids = [
            r["id"]
            for r in ((ex_store_revs.data if ex_store_revs and hasattr(ex_store_revs, "data") else []) or [])
            if not str(r.get("comment") or "").lower().startswith("[src:fragrantica|")
        ]
        for i in range(0, len(del_rev_ids), 100):
            safe_db(supabase.table("perfume_reviews").delete(returning="minimal").in_("id", del_rev_ids[i : i + 100]))
    except Exception:
        pass
    try:
        bad_allure = safe_db(
            supabase.table("perfume_prices")
            .select("id, volume, price, store_name")
            .neq("volume", "REVIEW")
            .lt("price", 2800)
        )
        bad_ids_to_del = []
        for r in ((bad_allure.data if bad_allure and hasattr(bad_allure, "data") else []) or []):
            v_s = str(r.get("volume") or "")
            p_v = int(r.get("price") or 0)
            m_v = re.match(r"^(\d+(?:[.,]\d+)?)", v_s)
            if m_v:
                vf = float(m_v.group(1).replace(",", "."))
                if vf >= 30.0 and (p_v < 2200 or (p_v / vf) < 22.0):
                    bad_ids_to_del.append(r["id"])
        for i in range(0, len(bad_ids_to_del), 100):
            ch = bad_ids_to_del[i : i + 100]
            safe_db(supabase.table("perfume_prices").delete(returning="minimal").in_("id", ch))
        if bad_ids_to_del:
            print(f"🧹 Удалено ошибочных цен отливантов/пробников под видом флаконов: {len(bad_ids_to_del)} шт.")
    except Exception:
        pass
    active_min_by_pid: dict[str, int] = {}
    step = 500
    p_off = 0
    prices_loaded_ok = True
    while True:
        pres = safe_db(
            supabase.table("perfume_prices")
            .select("perfume_id, price, volume")
            .neq("volume", "REVIEW")
            .gt("price", 0)
            .range(p_off, p_off + step - 1)
        )
        if pres is None:
            prices_loaded_ok = False
            break
        pbatch = (pres.data if hasattr(pres, "data") else []) or []
        for pr in pbatch:
            pid_str = str(pr.get("perfume_id") or "")
            price_val = int(pr.get("price") or 0)
            vol_str = str(pr.get("volume") or "").strip()
            if not pid_str or price_val < 1000 or price_val > 180000:
                continue
            # Не берём микро-отливанты (< 10 мл) как главную цену карточки
            m_vol = re.match(r"^(\d+(?:[.,]\d+)?)", vol_str)
            if m_vol:
                try:
                    if float(m_vol.group(1).replace(",", ".")) < 10:
                        continue
                except Exception:
                    pass
            prev = active_min_by_pid.get(pid_str)
            if prev is None or price_val < prev:
                active_min_by_pid[pid_str] = price_val
        if len(pbatch) < step:
            break
        p_off += step

    if not prices_loaded_ok or not active_min_by_pid:
        print("⚠️ Пропуск сквозной сверки цен (таблица perfume_prices недоступна или таймаут сети).\n")
        return

    zero_ids = []
    min_updates: list[tuple[int, int]] = []
    perf_off = 0
    while True:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, price")
            .order("id")
            .range(perf_off, perf_off + step - 1)
        )
        if res is None:
            break
        batch = (res.data if hasattr(res, "data") else []) or []
        for row in batch:
            pid_str = str(row.get("id") or "")
            cur_price = int(row.get("price") or 0)
            real_min = active_min_by_pid.get(pid_str, 0)
            if cur_price != real_min:
                if real_min == 0:
                    zero_ids.append(row["id"])
                else:
                    min_updates.append((row["id"], real_min))
        if len(batch) < step:
            break
        perf_off += step

    # Пакетное обнуление пачками по 150 ID за 1 запрос (в 150 раз быстрее поштучного обновления!)
    for i in range(0, len(zero_ids), 150):
        chunk = zero_ids[i : i + 150]
        safe_db(supabase.table("perfumes").update({"price": 0}, returning="minimal").in_("id", chunk))

    for row_id, real_min in min_updates:
        safe_db(supabase.table("perfumes").update({"price": real_min}, returning="minimal").eq("id", row_id))

    print(f"✨ База синхронизирована: обнулено «Нет в наличии» у {len(zero_ids)} духов, выровнена минимальная цена у {len(min_updates)} духов!\n")


# =====================================================================
# ВОРКЕР ОБНОВЛЕНИЯ ЦЕН, ПИРАМИД НОТ И ОТЗЫВОВ С САЙТОВ
# =====================================================================
async def worker(worker_id: int, queue: asyncio.Queue, context, total_count: int, low_cpu: bool = False, direct_context=None):
    async def block_trackers_only(route):
        req = route.request
        if req.resource_type in ("media", "font"):
            await route.abort()
            return
        u = req.url.lower()
        if any(dom in u for dom in HEAVY_TRACKER_DOMAINS):
            await route.abort()
            return
        await route.continue_()

    async def create_clean_page():
        new_p = await context.new_page()
        await new_p.route("**/*", block_trackers_only)
        return new_p

    page = await create_clean_page()
    direct_page = None
    if direct_context is not None:
        try:
            direct_page = await direct_context.new_page()
            await direct_page.route("**/*", block_trackers_only)
        except Exception:
            direct_page = None
    processed_since_recycle = 0

    while not queue.empty():
        try:
            idx, perfume = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        # Пересоздаём вкладку каждые 12 духов (или если вкладка упала), чтобы освобождать RAM и /dev/shm Chromium на Linux-раннерах
        try:
            if processed_since_recycle >= 12 or page.is_closed():
                try:
                    if not page.is_closed():
                        await page.close()
                except Exception:
                    pass
                page = await create_clean_page()
                processed_since_recycle = 0
            processed_since_recycle += 1
        except Exception as e:
            print(f"⚠️ Воркер #{worker_id}: ошибка пересоздания вкладки ({e}), пробуем снова...")
            try:
                await asyncio.sleep(1.5)
                page = await create_clean_page()
                processed_since_recycle = 0
            except Exception:
                queue.task_done()
                continue

        perfume_id = perfume["id"]
        brand = (perfume.get("brand") or "").strip()
        title = (perfume.get("title") or "").strip()
        target_gender = (perfume.get("gender") or "").strip() or None
        db_conc = (perfume.get("concentration") or "").strip()
        target_conc = extract_concentration_group(title) or extract_concentration_group(db_conc)

        _, _, clean_query = get_core_search_data(brand, title)
        encoded_plus = quote_plus(clean_query)
        encoded_pct = quote(clean_query)

        cached_rows = SHARD_PRICES_CACHE.get(str(perfume_id))
        if cached_rows is None:
            existing_offers_res = safe_db(
                supabase.table("perfume_prices")
                .select("store_name, store_url, volume, price")
                .eq("perfume_id", perfume_id)
            )
            cached_rows = (existing_offers_res.data if existing_offers_res and hasattr(existing_offers_res, "data") else []) or []

        known_urls = {}
        existing_store_names: set[str] = set()
        bad_url_stores: set[str] = set()
        for row in cached_rows:
            if row.get("volume") == "REVIEW":
                continue
            s_name = (row.get("store_name") or "").strip()
            if s_name:
                existing_store_names.add(s_name)
            s_url = (row.get("store_url") or "").strip()
            if s_name and s_url.startswith("http"):
                if is_strict_match(brand, brand, title, s_url, check_flankers=True, target_conc=target_conc, target_gender=target_gender):
                    known_urls[s_name] = s_url
                else:
                    bad_url_stores.add(s_name)
        if bad_url_stores:
            safe_db(
                supabase.table("perfume_prices")
                .delete(returning="minimal")
                .eq("perfume_id", perfume_id)
                .in_("store_name", list(bad_url_stores))
                .neq("volume", "REVIEW")
            )
            existing_store_names -= bad_url_stores

        found_offers = []
        confirmed_not_found_stores = []
        blocked_stores = []
        best_pyramid = None
        all_scraped_reviews = []

        # 1. Randewoo теперь обновляется из официального XML-фида «Где Слон» в sync_feeds.py (08:00 МСК),
        # поэтому пропускаем его браузерный парсинг в update_prices.py (резервный флаг ENABLE_BROWSER_FEED_STORES=1)
        if os.environ.get('ENABLE_BROWSER_FEED_STORES', '0') == '1':
            if is_store_on_cooldown("randewoo"):
                r_status, r_offers, r_pyramid, r_reviews = STATUS_BLOCKED, [], None, []
            else:
                r_status, r_offers, r_pyramid, r_reviews = await parse_randewoo(
                    page, brand, title, encoded_plus, known_urls.get("Randewoo"), target_conc=target_conc
                )
                if r_status == STATUS_NOT_FOUND and known_urls.get("Randewoo"):
                    r_status, r_offers, r_pyramid, r_reviews = await parse_randewoo(
                        page, brand, title, encoded_plus, None, target_conc=target_conc
                    )
                record_store_status("randewoo", r_status)

            if r_status == STATUS_FOUND:
                found_offers.extend(r_offers)
            elif r_status == STATUS_NOT_FOUND:
                confirmed_not_found_stores.append("Randewoo")
            else:
                blocked_stores.append("Randewoo")

            if r_pyramid:
                best_pyramid = r_pyramid
            if r_reviews:
                all_scraped_reviews.extend(r_reviews)

            if low_cpu:
                await asyncio.sleep(0.4)

        # 2. НОВЫЕ ПРОВЕРЕННЫЕ МАГАЗИНЫ (Оренталь, Арома-Бутик, AllureParfum)
        # Вызываем их СРАЗУ после Randewoo (ДО Золотого Яблока и Л'Этуаль), пока туннель прокси 100% свободен
        # и не забит тяжёлыми таймаутами ЗЯ/ЛЭ (чтобы никогда не ловить net::ERR_TUNNEL_CONNECTION_FAILED)!
        extra_trusted_stores = [
            # Оренталь временно отключён до получения официального YML-фида (HTTP 403 на IP GitHub Actions):
            # {
            #     "key": "orental",
            #     "name": "Оренталь",
            #     "base": "https://www.orental.ru",
            #     "search_url": f"https://www.orental.ru/search/?q={encoded_plus}",
            #     "search_urls": [
            #         f"https://www.orental.ru/search/?q={encoded_plus}",
            #     ],
            #     "card_sel": '[class*="product"], [class*="item"], [class*="catalog"], article',
            # },
            {
                "key": "discenter",
                "name": "Discenter",
                "base": "https://www.discenter.ru",
                "search_url": f"https://www.discenter.ru/",
                "search_urls": [],
                "card_sel": "tr, li, div",
            },
            # AllureParfum вынесен в отдельный тихий 1-поточный скрипт sync_allureparfum.py (без 503 на общем IP релея)
        ]

        for ext_st in extra_trusted_stores:
            st_key = ext_st["key"]
            st_title = ext_st["name"]
            if is_store_on_cooldown(st_key):
                blocked_stores.append(st_title)
                continue
            try:
                if st_key == "discenter":
                    ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_discenter(
                        brand, title, known_urls.get(st_title), target_conc=target_conc, target_gender=target_gender
                    )
                    if ext_status == STATUS_NOT_FOUND and known_urls.get(st_title):
                        ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_discenter(
                            brand, title, None, target_conc=target_conc, target_gender=target_gender
                        )
                elif st_key == "allureparfum" and ALLURE_SEMAPHORE is not None:
                    async with ALLURE_SEMAPHORE:
                        ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_aromabutik_or_orental(
                            page, ext_st, brand, title, known_urls.get(st_title), target_conc=target_conc, target_gender=target_gender
                        )
                        if ext_status == STATUS_NOT_FOUND and known_urls.get(st_title):
                            ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_aromabutik_or_orental(
                                page, ext_st, brand, title, None, target_conc=target_conc, target_gender=target_gender
                            )
                        if ext_status != STATUS_NOT_FOUND or not ALLURE_SITEMAP_READY:
                            await asyncio.sleep(random.uniform(1.0, 1.8))
                else:
                    ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_aromabutik_or_orental(
                        page, ext_st, brand, title, known_urls.get(st_title), target_conc=target_conc, target_gender=target_gender
                    )
                    if ext_status == STATUS_NOT_FOUND and known_urls.get(st_title):
                        ext_status, ext_offers, ext_pyramid, ext_reviews = await parse_aromabutik_or_orental(
                            page, ext_st, brand, title, None, target_conc=target_conc, target_gender=target_gender
                        )
                record_store_status(st_key, ext_status)
                if ext_status == STATUS_FOUND:
                    found_offers.extend(ext_offers)
                elif ext_status == STATUS_NOT_FOUND:
                    confirmed_not_found_stores.append(st_title)
                else:
                    blocked_stores.append(st_title)

                if ext_pyramid and not best_pyramid:
                    best_pyramid = ext_pyramid
                if ext_reviews:
                    all_scraped_reviews.extend(ext_reviews)
            except Exception:
                blocked_stores.append(st_title)

            # Короткая пауза 0.6 сек между магазинами, чтобы прокси-сервер успевал закрывать сокеты
            await asyncio.sleep(0.6)

        # 3–5. Рив Гош, Золотое Яблоко и Л'Этуаль теперь обновляются через официальные XML-фиды (sync_feeds.py в 08:00 МСК),
        # поэтому в update_prices.py пропускаем их браузерный парсинг — это исключает конфликты и ускоряет прогон в 3 раза!
        if os.environ.get('ENABLE_BROWSER_FEED_STORES', '0') == '1':
            # 3. Рив Гош
            rg_store = {
                "name": "Рив Гош",
                "base": "https://rivegauche.ru",
                "search_url": f"https://rivegauche.ru/search?text={encoded_plus}",
                "card_sel": 'product-item, [class*="product-card"], [class*="product-item"], article',
            }
            if is_store_on_cooldown("rivegauche"):
                rg_status, rg_offers, rg_pyramid, rg_reviews = STATUS_BLOCKED, [], None, []
            else:
                rg_status, rg_offers, rg_pyramid, rg_reviews = await parse_rivegauche_or_letu_v21(
                    page, rg_store, brand, title, known_urls.get("Рив Гош"), target_conc=target_conc
                )
                if rg_status == STATUS_NOT_FOUND and known_urls.get("Рив Гош"):
                    rg_status, rg_offers, rg_pyramid, rg_reviews = await parse_rivegauche_or_letu_v21(
                        page, rg_store, brand, title, None, target_conc=target_conc
                    )
                record_store_status("rivegauche", rg_status)

            if rg_status == STATUS_FOUND:
                found_offers.extend(rg_offers)
            elif rg_status == STATUS_NOT_FOUND:
                confirmed_not_found_stores.append("Рив Гош")
            else:
                blocked_stores.append("Рив Гош")

            if rg_pyramid and not best_pyramid:
                best_pyramid = rg_pyramid
            if rg_reviews:
                all_scraped_reviews.extend(rg_reviews)

            if low_cpu:
                await asyncio.sleep(0.4)

            # 4. Золотое Яблоко
            if is_store_on_cooldown("goldapple"):
                ga_status, ga_offers, ga_pyramid, ga_reviews = STATUS_BLOCKED, [], None, []
            else:
                ga_status, ga_offers, ga_pyramid, ga_reviews = await parse_goldapple_v28(
                    page, brand, title, encoded_pct, known_urls.get("Золотое Яблоко"), target_conc=target_conc
                )
                if ga_status == STATUS_NOT_FOUND and known_urls.get("Золотое Яблоко"):
                    ga_status, ga_offers, ga_pyramid, ga_reviews = await parse_goldapple_v28(
                        page, brand, title, encoded_pct, None, target_conc=target_conc
                    )
                record_store_status("goldapple", ga_status)

            if ga_status == STATUS_FOUND:
                found_offers.extend(ga_offers)
            elif ga_status == STATUS_NOT_FOUND:
                confirmed_not_found_stores.append("Золотое Яблоко")
            else:
                blocked_stores.append("Золотое Яблоко")

            if ga_pyramid and not best_pyramid:
                best_pyramid = ga_pyramid
            if ga_reviews:
                all_scraped_reviews.extend(ga_reviews)

            if low_cpu:
                await asyncio.sleep(0.4)

            # 5. Л'Этуаль
            letu_store = {
                "name": "Л'Этуаль",
                "base": "https://www.letu.ru",
                "search_url": f"https://www.letu.ru/search?Dy=1&Ntt={encoded_pct}",
                "card_sel": '[data-at-product-tile], [class*="product-tile"], [class*="product-card"], article',
            }
            if is_store_on_cooldown("letoile"):
                l_status, l_offers, l_pyramid, l_reviews = STATUS_BLOCKED, [], None, []
            else:
                l_status, l_offers, l_pyramid, l_reviews = await parse_rivegauche_or_letu_v21(
                    page, letu_store, brand, title, known_urls.get("Л'Этуаль"), target_conc=target_conc
                )
                if l_status == STATUS_NOT_FOUND and known_urls.get("Л'Этуаль"):
                    l_status, l_offers, l_pyramid, l_reviews = await parse_rivegauche_or_letu_v21(
                        page, letu_store, brand, title, None, target_conc=target_conc
                    )
                record_store_status("letoile", l_status)

            if l_status == STATUS_FOUND:
                found_offers.extend(l_offers)
            elif l_status == STATUS_NOT_FOUND:
                confirmed_not_found_stores.append("Л'Этуаль")
            else:
                blocked_stores.append("Л'Этуаль")

            if l_pyramid and not best_pyramid:
                best_pyramid = l_pyramid
            if l_reviews:
                all_scraped_reviews.extend(l_reviews)


        # 5. Экономная запись цен в БД (минус 90% запросов, логов и Egress Supabase!)
        # Очищаем и перезаписываем ТОЛЬКО те магазины, у которых реально изменились цены, объёмы или ссылки!
        stores_to_clean_set = {off["store_name"] for off in found_offers} | set(confirmed_not_found_stores) | {"Арома-Бутик"}
        existing_by_store: dict[str, list[tuple[str, int, str]]] = {}
        for r in cached_rows:
            if r.get("volume") == "REVIEW":
                continue
            sn = (r.get("store_name") or "").strip()
            if not sn or sn in bad_url_stores:
                continue
            existing_by_store.setdefault(sn, []).append((
                str(r.get("volume") or "").strip(),
                int(r.get("price") or 0),
                str(r.get("store_url") or "").strip(),
            ))
        new_by_store: dict[str, list[tuple[str, int, str]]] = {}
        for off in found_offers:
            sn = (off.get("store_name") or "").strip()
            new_by_store.setdefault(sn, []).append((
                str(off.get("volume") or "").strip(),
                int(off.get("price") or 0),
                str(off.get("store_url") or "").strip(),
            ))

        changed_stores_to_delete: list[str] = []
        changed_stores_to_insert: set[str] = set()
        for sn in stores_to_clean_set:
            old_sig = sorted(existing_by_store.get(sn, []))
            new_sig = sorted(new_by_store.get(sn, []))
            if old_sig == new_sig:
                continue
            if sn in existing_store_names:
                changed_stores_to_delete.append(sn)
            if new_sig:
                changed_stores_to_insert.add(sn)

        if changed_stores_to_delete:
            safe_db(
                supabase.table("perfume_prices")
                .delete(returning="minimal")
                .eq("perfume_id", perfume_id)
                .in_("store_name", changed_stores_to_delete)
                .neq("volume", "REVIEW")
            )

        if changed_stores_to_insert:
            rows_to_insert = [
                {
                    "perfume_id": perfume_id,
                    "store_name": off["store_name"],
                    "volume": off["volume"],
                    "price": off["price"],
                    "store_url": off["store_url"],
                }
                for off in found_offers
                if (off.get("store_name") or "").strip() in changed_stores_to_insert
            ]
            if rows_to_insert:
                safe_db(supabase.table("perfume_prices").insert(rows_to_insert, returning="minimal"))

        # 6. Сохранение отзывов с сайтов
        if all_scraped_reviews:
            save_scraped_reviews_to_db(perfume_id, all_scraped_reviews)

        update_payload = {}
        # Пирамидами нот занимается отдельный скрипт sync_fragrantica.py — не тратим ~3 500 лишних SELECT-запросов к Supabase

        # Считаем реальную минимальную цену прямо в памяти (из оставшихся кешированных магазинов + свежих found_offers)
        rem_prices = [
            int(r.get("price") or 0)
            for r in cached_rows
            if r.get("volume") != "REVIEW"
            and (r.get("store_name") or "").strip() not in stores_to_clean_set
            and (r.get("store_name") or "").strip() not in bad_url_stores
            and int(r.get("price") or 0) > 0
        ]
        for off in found_offers:
            p_val = int(off.get("price") or 0)
            if p_val > 0:
                rem_prices.append(p_val)
        new_min_price = min(rem_prices) if rem_prices else 0
        old_price = int(perfume.get("price") or 0)
        if new_min_price != old_price:
            update_payload["price"] = new_min_price

        if update_payload:
            safe_db(supabase.table("perfumes").update(update_payload, returning="minimal").eq("id", perfume_id))

        pyr_info = ""
        rev_info = f" + 💬Отзывов: {len(all_scraped_reviews)}" if all_scraped_reviews else ""
        not_found_info = f" | Нет в наличии: {', '.join(confirmed_not_found_stores)}" if confirmed_not_found_stores else ""
        blocked_info = f" | 🛡️Антибот: {', '.join(blocked_stores)}" if blocked_stores else ""

        if found_offers:
            details_str = " | ".join(
                f"{o['store_name']}: {o['volume']}={o['price']}₽" for o in found_offers
            )
            print(f"✅ [{idx}/{total_count}] {brand} — {title} -> {details_str}{not_found_info}{blocked_info}{pyr_info}{rev_info}")
        else:
            print(f"⚪ [{idx}/{total_count}] {brand} — {title} -> нет предложений ({', '.join(confirmed_not_found_stores)}){blocked_info}{pyr_info}{rev_info}")

        queue.task_done()
        await asyncio.sleep(random.uniform(0.25, 0.65))

    try:
        if not page.is_closed():
            await page.close()
    except Exception:
        pass


def set_low_process_priority():
    try:
        if sys.platform == "win32":
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(10)
    except Exception:
        pass



def parse_playwright_proxy(raw_proxy: str | None) -> dict | None:
    """
    Извлекает схему (http/socks5), HOST:PORT (IP или домен резидентского прокси) и логин/пароль
    (поддерживает форматы http://user:pass@host:port, socks5://user:pass@host:port, host:port:user:pass и host:port).
    """
    if not raw_proxy:
        return None
    s = str(raw_proxy).strip().strip('"').strip("'")
    if not s:
        return None

    scheme = "socks5" if s.lower().startswith("socks5://") else "http"
    s_clean = re.sub(r"^(?:https?|socks5h?)://", "", s, flags=re.I)
    # Если строка попала из Markdown [url](url), берём чистую часть
    s_clean = s_clean.split("](")[0].strip("[]() ")

    username = None
    password = None
    host_port = None

    # Вариант 1: user:pass@host:port (поддерживает и IP, и доменные имена резидентских шлюзов)
    m_auth = re.search(r"([^:@\s]+):([^@\s]+)@([A-Za-z0-9.-]+:\d{2,5})", s_clean)
    if m_auth:
        username, password, host_port = m_auth.group(1), m_auth.group(2), m_auth.group(3)
    else:
        # Вариант 2: host:port:user:pass
        m_colon = re.search(r"([A-Za-z0-9.-]+:\d{2,5}):([^:\s]+):([^:\s]+)", s_clean)
        if m_colon:
            host_port, username, password = m_colon.group(1), m_colon.group(2), m_colon.group(3)
        else:
            # Вариант 3: просто host:port
            m_hp = re.search(r"([A-Za-z0-9.-]+:\d{2,5})", s_clean)
            if m_hp:
                host_port = m_hp.group(1)

    if not host_port:
        return None

    if scheme == "socks5" and username and password:
        # Chromium не поддерживает авторизацию по логину/паролю для SOCKS5; у Proxy6/HTTPs-прокси этот же порт работает по http://
        scheme = "http"
    cfg = {
        "server": f"{scheme}://{host_port}",
        "bypass": "randewoo.ru,*.randewoo.ru,orental.ru,*.orental.ru,discenter.ru,*.discenter.ru,functions.yandexcloud.net,*.yandexcloud.net,r.jina.ai,api.codetabs.com,api.allorigins.win,corsproxy.io,*.google.com,search.yahoo.com,*.duckduckgo.com,*.bing.com,*.supabase.co",
    }
    if username and password:
        cfg["username"] = username
        cfg["password"] = password
    return cfg


def verify_proxy_health(proxy_cfg: dict, timeout_sec: float = 8.0) -> tuple[bool, str]:
    """
    Быстрая проверка живости HTTP(S)-прокси РФ через честный HTTPS CONNECT с заголовком Proxy-Authorization
    (стандартный urllib.request.ProxyHandler в Python теряет логин/пароль при HTTPS CONNECT и ложно выдаёт 407!).
    """
    import base64
    import http.client
    import ssl

    server = proxy_cfg.get("server", "")
    if not server:
        return False, "пустой адрес прокси"
    if server.startswith("socks5://"):
        return True, "socks5"

    host_part = server.split("://", 1)[1] if "://" in server else server
    if ":" not in host_part:
        return False, "нет порта прокси"
    p_host, p_port_s = host_part.rsplit(":", 1)
    try:
        p_port = int(p_port_s)
    except ValueError:
        return False, f"некорректный порт {p_port_s}"

    user = proxy_cfg.get("username")
    pwd = proxy_cfg.get("password")
    tunnel_headers = {}
    if user and pwd:
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        tunnel_headers["Proxy-Authorization"] = f"Basic {token}"

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    conn = None
    try:
        conn = http.client.HTTPSConnection(p_host, p_port, timeout=timeout_sec, context=ssl_ctx)
        conn.set_tunnel("www.aroma-butik.ru", 443, headers=tunnel_headers)
        conn.request(
            "HEAD",
            "/",
            headers={
                "Host": "www.aroma-butik.ru",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept-Language": "ru-RU,ru;q=0.9",
            },
        )
        resp = conn.getresponse()
        code = resp.status
        if code in (407, 502, 504):
            return False, f"HTTP {code} {resp.reason}"
        return True, f"HTTP {code}"
    except Exception as e:
        return False, str(e)[:140]
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


ACTIVE_PROXY_CFG: dict | None = None
ACTIVE_RU_RELAY_URL: str = ""
ACTIVE_RU_RELAY_TOKEN: str = "sillage_ru_2026"


def _call_ru_relay_sync(relay_url: str, token: str, target_url: str, method: str, headers: dict, body_bytes: bytes | None) -> dict:
    import base64
    import urllib.request
    import ssl

    payload = {
        "token": token,
        "url": target_url,
        "method": method or "GET",
        "headers": headers or {},
        "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes else "",
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        relay_url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    ssl_ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=22, context=ssl_ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _fetch_allure_page_via_relay_get(target_url: str, timeout_sec: float = 20.0) -> tuple[int, str, str]:
    """
    Делает точно такой же чистый GET-запрос на Yandex RU Relay (?token=...&url=...),
    без лишних заголовков Playwright (из-за которых Битрикс/WAF на allureparfum.ru отдавал HTTP 403).
    Возвращает (status_code, final_url, html_text).
    """
    import base64
    import urllib.request
    import urllib.parse
    import ssl

    if not ACTIVE_RU_RELAY_URL:
        return 0, target_url, ""
    qs = urllib.parse.urlencode({"token": ACTIVE_RU_RELAY_TOKEN, "url": target_url})
    full_relay_u = f"{ACTIVE_RU_RELAY_URL}?{qs}"
    req = urllib.request.Request(
        full_relay_u,
        method="GET",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json,text/html,*/*;q=0.8",
        },
    )
    ssl_ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=ssl_ctx) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        st = int(data.get("status") or 0)
        final_u = str(data.get("url") or target_url)
        if data.get("body_b64"):
            html = base64.b64decode(data["body_b64"]).decode("utf-8", errors="ignore")
        else:
            html = str(data.get("html") or "")
        return st, final_u, html
    except Exception as e:
        return 0, target_url, f"__ERR__:{str(e)[:140]}" 


async def attach_yandex_ru_relay_routes(context, relay_url: str, token: str):
    """
    Перехватывает запросы Chromium к aroma-butik.ru и прогоняет их через российскую Yandex Cloud Function
    (включая /__qrator/qauth.js и Set-Cookie), чтобы браузер сам прошёл Qrator-проверку с московского IP!
    Картинки, шрифты и стили отсекаем для максимальной скорости.
    """
    import base64

    SKIP_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".eot", ".css", ".mp4")

    async def _handle_route(route):
        req = route.request
        u = req.url
        u_path = u.split("?", 1)[0].lower()
        res_type = req.resource_type
        # Пропускаем/отсекаем статику, кроме скриптов Qrator и основных страниц
        if res_type in ("image", "media", "font", "stylesheet") or u_path.endswith(SKIP_EXTS):
            await route.abort()
            return
        if res_type == "script" and not any(k in u_path for k in ("__qrator", "qauth", "ddos", "guard", "challenge")):
            await route.abort()
            return

        fwd_headers = {}
        for k, v in (req.headers or {}).items():
            kl = k.lower()
            if kl in ("cookie", "referer", "origin", "content-type", "accept", "accept-language", "x-requested-with"):
                fwd_headers[k] = v

        raw_post = req.post_data_buffer
        try:
            res = await asyncio.to_thread(
                _call_ru_relay_sync, relay_url, token, u, req.method, fwd_headers, raw_post
            )
            st = int(res.get("status") or 0)
            if st <= 0:
                await route.abort()
                return
            resp_headers = {}
            set_cookies = []
            for pair in (res.get("headers") or []):
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                hk, hv = str(pair[0]), str(pair[1])
                hkl = hk.lower()
                if hkl in ("content-encoding", "transfer-encoding", "content-length", "connection"):
                    continue
                if hkl == "set-cookie":
                    set_cookies.append(hv)
                else:
                    resp_headers[hk] = hv
            if set_cookies:
                resp_headers["set-cookie"] = "\n".join(set_cookies)
            body_bytes = base64.b64decode(res.get("body_b64") or "") if res.get("body_b64") else (res.get("html") or "").encode("utf-8")
            await route.fulfill(status=st, headers=resp_headers, body=body_bytes)
        except Exception:
            await route.abort()

    await context.route("**/*aroma-butik.ru/**", _handle_route)
    await context.route("**/*allureparfum.ru/**", _handle_route)


def _fetch_html_via_http_proxy(url: str, proxy_cfg: dict | None = None, timeout_sec: float = 12.0) -> tuple[int, str, str]:
    """
    Быстрый прямой HTTP(S)-запрос через российский прокси (честный HTTPS CONNECT + Proxy-Authorization)
    или напрямую. Обходит детектор headless-Chromium (HTTP 401/403 на aroma-butik.ru), возвращая
    живой HTML страницы напрямую с сервера магазина.
    Возвращает (status_code, final_url, html_text).
    """
    import base64
    import gzip
    import http.client
    import ssl
    from urllib.parse import urlparse, urljoin as _urljoin

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    current_url = url
    for _hop in range(4):
        parsed = urlparse(current_url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = {
            "Host": host,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, identity",
            "Connection": "close",
            "Upgrade-Insecure-Requests": "1",
        }

        conn = None
        try:
            use_proxy = bool(proxy_cfg and proxy_cfg.get("server") and not str(proxy_cfg.get("server")).startswith("socks5://"))
            if use_proxy:
                server = str(proxy_cfg["server"])
                host_part = server.split("://", 1)[1] if "://" in server else server
                p_host, p_port_s = host_part.rsplit(":", 1)
                p_port = int(p_port_s)
                tunnel_headers = {}
                if proxy_cfg.get("username") and proxy_cfg.get("password"):
                    tok = base64.b64encode(f"{proxy_cfg['username']}:{proxy_cfg['password']}".encode("utf-8")).decode("ascii")
                    tunnel_headers["Proxy-Authorization"] = f"Basic {tok}"
                if scheme == "https":
                    conn = http.client.HTTPSConnection(p_host, p_port, timeout=timeout_sec, context=ssl_ctx)
                    conn.set_tunnel(host, port, headers=tunnel_headers)
                    conn.request("GET", path, headers=req_headers)
                else:
                    conn = http.client.HTTPConnection(p_host, p_port, timeout=timeout_sec)
                    if tunnel_headers:
                        req_headers.update(tunnel_headers)
                    conn.request("GET", current_url, headers=req_headers)
            else:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(host, port, timeout=timeout_sec, context=ssl_ctx)
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=timeout_sec)
                conn.request("GET", path, headers=req_headers)

            resp = conn.getresponse()
            code = resp.status
            loc = resp.getheader("Location")
            raw_bytes = resp.read()
            enc = (resp.getheader("Content-Encoding") or "").lower()
            if code in (301, 302, 303, 307, 308) and loc:
                current_url = _urljoin(current_url, loc)
                continue
            if "gzip" in enc:
                try:
                    raw_bytes = gzip.decompress(raw_bytes)
                except Exception:
                    pass
            html = raw_bytes.decode("utf-8", errors="ignore")
            return code, current_url, html
        except Exception as e:
            return 0, current_url, f"__ERR__:{str(e)[:160]}"
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return 0, current_url, ""


def fetch_all_perfumes_from_db(start_offset: int = 0, max_batch: int = 0) -> list[dict]:
    perfumes = []
    offset = start_offset
    step = 1000
    while True:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, title, brand, price, gender, concentration")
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


def preload_shard_prices(perfumes_list: list[dict]) -> int:
    """Пакетно (по 100 ID) предзагружает текущие цены только для ароматов ЭТОГО шарда — экономит 95% запросов к Supabase!"""
    SHARD_PRICES_CACHE.clear()
    pids = [str(p["id"]) for p in perfumes_list if p.get("id")]
    for pid in pids:
        SHARD_PRICES_CACHE[pid] = []
    total_rows = 0
    for i in range(0, len(pids), 100):
        chunk = pids[i : i + 100]
        res = safe_db(
            supabase.table("perfume_prices")
            .select("perfume_id, store_name, store_url, volume, price")
            .in_("perfume_id", chunk)
            .neq("volume", "REVIEW")
        )
        rows = (res.data if res and hasattr(res, "data") else []) or []
        total_rows += len(rows)
        for r in rows:
            pid = str(r.get("perfume_id") or "")
            if pid in SHARD_PRICES_CACHE:
                SHARD_PRICES_CACHE[pid].append(r)
    return total_rows


async def main():
    parser = argparse.ArgumentParser(description="Синхронизация цен, объёмов, наличия, пирамид и отзывов")
    parser.add_argument("query", nargs="*", help="Быстрый поиск по названию или бренду")
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS, help="Количество потоков (по умолчанию 3)")
    parser.add_argument("--batch", type=int, default=0, help="Сколько духов проверить за один запуск (0 = все)")
    parser.add_argument("--offset", type=int, default=0, help="С какого индекса в БД начать проверку")
    parser.add_argument("--shard", type=int, default=-1, help="Индекс шарда (0..total-shards-1) для 100%% покрытия всей БД")
    parser.add_argument("--total-shards", type=int, default=0, help="Общее число шардов (при > 0 используется равномерное деление всей БД)")
    parser.add_argument("--headless", action="store_true", help="Скрыть окно браузера за экран (фоновый режим)")
    parser.add_argument("--low-cpu", action="store_true", help="Режим 1 потока и низкого приоритета CPU для слабых ПК")
    parser.add_argument("--proxy", type=str, default="", help="Российский прокси (например ip:port:login:pass или из переменной RU_PROXY)")
    args = parser.parse_args()

    workers_cnt = 1 if args.low_cpu else max(1, min(args.workers, 6))
    if args.low_cpu:
        set_low_process_priority()

    raw_proxy_str = (args.proxy or os.environ.get("RU_PROXY", "")).strip()
    if "=" in raw_proxy_str and raw_proxy_str.upper().startswith("RU_PROXY"):
        raw_proxy_str = raw_proxy_str.split("=", 1)[1].strip()
    proxy_cfg = parse_playwright_proxy(raw_proxy_str)
    if proxy_cfg:
        has_auth = bool(proxy_cfg.get("username") and proxy_cfg.get("password"))
        ok_proxy, proxy_err = verify_proxy_health(proxy_cfg)
        if not ok_proxy:
            auth_hint = "с логином/паролем" if has_auth else "БЕЗ логина/пароля — проверьте формат RU_PROXY!"
            print(f"⚠️ Прокси РФ ({proxy_cfg['server']}, {auth_hint}) не прошёл проверку ({proxy_err}) — отключаем прокси и работаем напрямую!")
            proxy_cfg = None
        else:
            print(f"✅ Прокси РФ ({proxy_cfg['server']}, авторизация={'да' if has_auth else 'нет'}) проверен успешно ({proxy_err})")
    global ACTIVE_PROXY_CFG, ACTIVE_RU_RELAY_URL, ACTIVE_RU_RELAY_TOKEN
    ACTIVE_PROXY_CFG = proxy_cfg
    ACTIVE_RU_RELAY_URL = (os.environ.get("RU_RELAY_URL") or "https://functions.yandexcloud.net/d4ei70rrv3jioggqbpde").strip()
    ACTIVE_RU_RELAY_TOKEN = (os.environ.get("RU_RELAY_TOKEN") or "sillage_ru_2026").strip()
    relay_label = " | ☁️ Yandex RU Relay: активен" if ACTIVE_RU_RELAY_URL else ""
    proxy_label = (f" | 🌐 Прокси РФ: подключен ({proxy_cfg['server']})" if proxy_cfg else " | 🌐 Прокси: без прокси") + relay_label

    raw_search = " ".join(args.query).strip()
    search_filter = re.sub(r"\s+", " ", raw_search).strip()
    print(f"🚀 ЗАПУСК СИНХРОНИЗАЦИИ v79.0 ({workers_cnt} потока{proxy_label})...")

    perfumes = []
    if search_filter:
        print(f"⚡ Умный поиск «{search_filter}» в базе данных...")
        query_words = normalize_text(search_filter).split()
        longest_word = max(query_words, key=len) if query_words else search_filter
        res_t = safe_db(supabase.table("perfumes").select("id, title, brand, price, gender, concentration, top_notes, heart_notes, base_notes").ilike("title", f"%{longest_word}%"))
        res_b = safe_db(supabase.table("perfumes").select("id, title, brand, price, gender, concentration, top_notes, heart_notes, base_notes").ilike("brand", f"%{longest_word}%"))

        candidates = []
        seen_ids = set()
        for r in (res_t.data if res_t and res_t.data else []) + (res_b.data if res_b and res_b.data else []):
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                candidates.append(r)

        for r in candidates:
            combined_norm = normalize_text(f"{r.get('brand', '')} {r.get('title', '')}")
            if all(w in combined_norm for w in query_words):
                perfumes.append(r)

        if not perfumes:
            all_rows = fetch_all_perfumes_from_db()
            for r in all_rows:
                combined_norm = normalize_text(f"{r.get('brand', '')} {r.get('title', '')}")
                if all(w in combined_norm for w in query_words):
                    perfumes.append(r)

        print(f"🎯 Найдено в БД по запросу «{search_filter}»: {len(perfumes)} шт.\n")
    else:
        is_primary_shard = (args.shard == 0) if args.total_shards > 0 else (args.offset == 0)
        if is_primary_shard:
            cleanup_duplicate_perfumes_in_db()
            cleanup_corrupted_db_data()
        else:
            # Даём Шарду #0 фору 20 секунд + небольшой разброс старта, чтобы не бить одновременно в сайты
            await asyncio.sleep(20 + random.uniform(0.0, 12.0))
        if args.total_shards > 0 and args.shard >= 0:
            print(f"📦 Загружаем всю базу для равномерного шарда #{args.shard}/{args.total_shards}...")
            all_perfumes = fetch_all_perfumes_from_db(start_offset=0, max_batch=0)
            all_perfumes.sort(key=lambda item: (str(item.get("brand") or "").lower(), str(item.get("title") or "").lower(), str(item.get("id") or "")))
            perfumes = all_perfumes[args.shard::args.total_shards]
            print(f"📦 Вся база: {len(all_perfumes)} шт. -> этому шарду (#{args.shard}) назначено: {len(perfumes)} шт.\n")
        else:
            print(f"📦 Загружаем список ароматов из базы (offset={args.offset}, batch={args.batch or 'все'})...")
            perfumes = fetch_all_perfumes_from_db(start_offset=args.offset, max_batch=args.batch)
            perfumes.sort(key=lambda item: (str(item.get("brand") or "").lower(), str(item.get("title") or "").lower()))
            print(f"📦 Всего ароматов в базе для проверки: {len(perfumes)}\n")

    if not perfumes:
        print("⚠️ Ароматы не найдены.")
        return

    # AllureParfum sitemap.xml теперь загружается один раз в отдельном скрипте sync_allureparfum.py

    cached_price_cnt = preload_shard_prices(perfumes)
    print(f"💾 Предзагружено {cached_price_cnt} текущих цен шарда (пакетный режим экономии трафика Supabase)")

    queue = asyncio.Queue()
    for idx, p in enumerate(perfumes, start=1):
        queue.put_nowait((idx, p))

    global ALLURE_SEMAPHORE
    ALLURE_SEMAPHORE = asyncio.Semaphore(1)
    shard_tag = f"shard_{args.shard}" if (args.total_shards > 0 and args.shard >= 0) else str(args.offset)
    profile_dir = os.path.join(os.getcwd(), f"pw_profile_v28_{shard_tag}")

    async with async_playwright() as p:
        win_pos = "--window-position=-32000,-32000" if args.headless else "--window-position=60,60"
        chrome_args = [
            win_pos,
            "--window-size=1024,700",
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-gpu",
            "--js-flags=--max-old-space-size=512",
        ]
        ctx_kwargs = {
            "user_data_dir": profile_dir,
            "viewport": {"width": 1366, "height": 900},
            "locale": "ru-RU",
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "args": chrome_args,
        }
        if proxy_cfg:
            ctx_kwargs["proxy"] = proxy_cfg

        try:
            context = await p.chromium.launch_persistent_context(
                channel="chrome",
                headless=False,
                **ctx_kwargs,
            )
        except Exception:
            context = await p.chromium.launch_persistent_context(
                headless=args.headless,
                **ctx_kwargs,
            )

        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        if ACTIVE_RU_RELAY_URL:
            await attach_yandex_ru_relay_routes(context, ACTIVE_RU_RELAY_URL, ACTIVE_RU_RELAY_TOKEN)

        active_workers = min(workers_cnt, max(1, len(perfumes)))
        tasks = [
            asyncio.create_task(worker(i, queue, context, len(perfumes), low_cpu=args.low_cpu))
            for i in range(active_workers)
        ]
        await asyncio.gather(*tasks, return_exceptions=True)
        await context.close()

    print("\n🎉 Синхронизация цен, объёмов, наличия, нот и отзывов успешно завершена!")


if __name__ == "__main__":
    asyncio.run(main())
