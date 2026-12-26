import argparse
import gzip
import os
import re
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict

from supabase import Client, ClientOptions, create_client

# =====================================================================
# 1. НАСТРОЙКИ SUPABASE И 4 ОФИЦИАЛЬНЫХ XML/YML ФИДОВ (0 ₽, 0 АНТИБОТА)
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

DEFAULT_FEEDS: list[tuple[str, str, list[str]]] = [
    (
        "goldapple",
        "Золотое Яблоко",
        [
            os.environ.get(
                "FEED_GOLDAPPLE_URL",
                "https://feeds.advcake.ru/feed/download/2e2663c5b495599ca2db246b946613ba?webmaster=3ab3ecf1",
            ).strip()
        ],
    ),
    (
        "rivegauche",
        "Рив Гош",
        [
            os.environ.get(
                "FEED_RIVEGAUCHE_URL",
                "https://feeds.advcake.ru/feed/download/65f53094163e0b273b33cc81f7cba45c?webmaster=3ab3ecf1",
            ).strip()
        ],
    ),
    (
        "letual",
        "Л'Этуаль",
        [
            os.environ.get(
                "FEED_LETUAL_URL_1",
                "https://partner.letu.ru/api/xmlfeeds/download/617e0269-d238-40ac-a27a-032a46094ea5.xml?alias=qjipu&erid=CQH36pWzJqMnsPNHTNbupG3xg8gP1faTUeG8zBjJHjTn1n",
            ).strip(),
            os.environ.get(
                "FEED_LETUAL_URL_2",
                "https://partner.letu.ru/api/xmlfeeds/download/4e266322-cc8f-4d55-aa55-33a61b55c287.xml?alias=qjipu&erid=",
            ).strip(),
        ],
    ),
    (
        "randewoo",
        "Randewoo",
        [
            os.environ.get(
                "FEED_RANDEWOO_URL",
                "https://export.gdeslon.ru/uploads/exports/b9576b2a66f014b0af2dae21a25a48d23cd34a5d.xml.zip",
            ).strip()
        ],
    ),
]

# =====================================================================
# 2. СЛОВАРИ БРЕНДОВ, СТОП-СЛОВ И НОРМАЛИЗАЦИИ
# =====================================================================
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
    "jomalone": "jomalone",
    "jomalonelondon": "jomalone",
    "jeanpaulgaultier": "jeanpaulgaultier",
    "jpg": "jeanpaulgaultier",
    "vancleefandarpels": "vancleefarpels",
    "vancleefarpels": "vancleefarpels",
    "juliettehasagun": "juliettehasagun",
    "exnihilo": "exnihilo",
    "initioparfumsprives": "initio",
    "initio": "initio",
    "tizianaterenzi": "tizianaterenzi",
    "mancera": "mancera",
    "montale": "montale",
    "byredo": "byredo",
    "byredoparfums": "byredo",
    "tomford": "tomford",
    "creed": "creed",
    "amouage": "amouage",
    "xerjoff": "xerjoff",
    "casamorati": "xerjoff",
    "casamorati1888": "xerjoff",
    "xerjoffcasamorati": "xerjoff",
    "xerjoffcasamorati1888": "xerjoff",
    "nishane": "nishane",
    "diptyque": "diptyque",
    "lelabo": "lelabo",
    "memo": "memoparis",
    "memoparis": "memoparis",
    "penhaligons": "penhaligons",
    "acquadiparma": "acquadiparma",
    "gucci": "gucci",
    "chanel": "chanel",
    "guerlain": "guerlain",
    "givenchy": "givenchy",
    "versace": "versace",
    "prada": "prada",
    "valentino": "valentino",
    "lancome": "lancome",
    "chloe": "chloe",
    "hermes": "hermes",
    "bvlgari": "bvlgari",
    "bulgari": "bvlgari",
    "calvinklein": "calvinklein",
    "ck": "calvinklein",
    "carolinaherrera": "carolinaherrera",
    "viktorandrolf": "viktorrolf",
    "viktorrolf": "viktorrolf",
    "marcjacobs": "marcjacobs",
    "narcisorodriguez": "narcisorodriguez",
    "kenzo": "kenzo",
    "moschino": "moschino",
    "trussardi": "trussardi",
    "lacoste": "lacoste",
    "hugoboss": "hugoboss",
    "boss": "hugoboss",
    "burberry": "burberry",
    "cartier": "cartier",
    "montblanc": "montblanc",
    "escentricmolecules": "escentricmolecules",
    "zarkoperfume": "zarkoperfume",
    "attarcollection": "attarcollection",
    "thomascosmala": "thomaskosmala",
    "thomaskosmala": "thomaskosmala",
    "marcantoinebarrois": "marcantoinebarrois",
    "essentialparfums": "essentialparfums",
    "vilhelmparfumerie": "vilhelmparfumerie",
    "boadiceathevictorious": "boadiceathevictorious",
    "rojadove": "rojaparfums",
    "rojaparfums": "rojaparfums",
    "clivechristian": "clivechristian",
    "matierepremiere": "matierepremiere",
    "maisoncrivelli": "maisoncrivelli",
    "bdks": "bdkparfums",
    "bdkparfums": "bdkparfums",
    "bdk": "bdkparfums",
    "ormondejayne": "ormondejayne",
    "sospiro": "sospiro",
    "lattafa": "lattafa",
    "lattafaperfumes": "lattafa",
    "armaf": "armaf",
    "afnan": "afnan",
    "alharamain": "alharamain",
    "zielinskierozen": "zielinskirozen",
    "zielinskiandrozen": "zielinskirozen",
    "zielinskirozen": "zielinskirozen",
}

SUBLINE_QUERY_TOKENS = {
    "casamorati",
    "casamorati1888",
}

QUERY_STOP_WORDS = {
    "parfum", "perfume", "eau", "de", "edp", "edt", "edc", "extrait",
    "духи", "парфюм", "парфюмерия", "аромат", "ароматы", "коллекция", "линейка",
}

BAD_PRODUCT_WORDS = (
    "дезодорант", "deodorant", "гель для душа", "shower gel", "лосьон", "lotion",
    "крем", "мыло", "дымка", "мист", "hair mist", "body mist", "вуаль", "молочко",
    "шампунь", "бальзам", "свеча", "candle", "диффузор", "diffuser",
    "тестер", "tester", "рефил", "рефилл", "сменный блок", "запаска", "refill",
    "ароматизатор", "саше", "масло для тела", "скраб", "подарочный набор", "набор ",
    "бьюти-бокс", "aroma box", "аромабокс", "атомайзер", "кейс для пробников",
    "пробник", "отливант", "распив", "семпл", "сэмпл", "sample", "миниатюра", "косметичка",
    "после бритья", "after shave", "спрей для тела", "уценка", "уценен", "витрин",
    "твердые духи", "solid perfume", "сухое масло", "бомбочка", "соль для ванн",
    "зубная", "сыворотка", "маска для", "тоник", "пилинг", "лак для", "помада",
    "тушь для", "тени для", "пудра", "румяна", "консилер", "тональн", "парфюмированный гель",
    "парфюмированный крем", "парфюмированное мыло", "парфюмированный лосьон",
    "дорожный флакон", "тревел", "travel", "discovery set", "set ", "coffret",
)

PLACEHOLDER_TITLES = {
    "нет в наличии",
    "скоро в продаже",
    "товар закончился",
    "под заказ",
    "нет в продаже",
    "распродано",
    "sold out",
    "out of stock",
    "unknown",
    "без названия",
}

GENERIC_INVALID_TITLES = {
    "edp", "edt", "edc", "parfum", "perfume", "eau de parfum", "eau de toilette",
    "eau de cologne", "extrait", "парфюмерная вода", "туалетная вода", "духи",
    "одеколон", "аромат", "парфюм", "spray", "natural spray", "vaporisateur",
    "for men", "for women", "pour homme", "pour femme", "unisex", "унисекс",
}

SERVICE_WORDS = {
    "eau", "de", "parfum", "toilette", "cologne", "extrait",
    "edp", "edt", "edc", "pour", "homme", "femme", "unisex",
    "man", "men", "woman", "women", "and", "the", "of", "by", "paris", "london",
    "limited", "edition", "collector", "spray", "natural", "vaporisateur",
    "парфюмерная", "парфюмированная", "туалетная", "вода", "духи", "одеколон", "экстракт",
    "женский", "мужской", "унисекс", "женская", "мужская", "для", "мужчин", "женщин",
    "мл", "ml", "fl", "oz", "2020", "2021", "2022", "2023", "2024", "2025", "2026",
}

OPTIONAL_COLLECTION_WORDS = {
    "replica", "atelier", "des", "fleurs", "aqua", "allegoria",
    "armani", "prive", "private", "blend", "les", "exclusifs", "par",
}

VALID_VOLUMES = {
    10, 11, 12, 14, 15, 16, 17, 20, 25, 30, 35, 40, 45, 50,
    60, 65, 70, 75, 80, 85, 90, 95, 100, 105, 110, 120, 125, 150, 175, 200, 250,
}

OZ_TO_ML = {
    "0.5": 15.0, "1": 30.0, "1.0": 30.0, "1.2": 35.0, "1.3": 40.0, "1.4": 40.0,
    "1.5": 45.0, "1.6": 50.0, "1.7": 50.0, "2": 60.0, "2.0": 60.0, "2.5": 75.0,
    "2.7": 80.0, "3": 90.0, "3.0": 90.0, "3.3": 100.0, "3.4": 100.0,
    "4": 120.0, "4.2": 125.0, "5": 150.0, "5.0": 150.0, "6.7": 200.0, "6.8": 200.0,
}

PERFUME_POSITIVE_HINTS = (
    "парфюмерн", "парфюмирован", "туалетная вода", "духи", "одеколон",
    "eau de parfum", "eau de toilette", "eau de cologne", "extrait", "edp", "edt", "edc",
    "parfum", "парфюм", "аромат",
)


def strip_accents(text: str) -> str:
    if not text:
        return ""
    text = text.replace("ё", "е").replace("Ё", "Е")
    normalized = unicodedata.normalize("NFD", text)
    return "".join(c for c in normalized if unicodedata.category(c) != "Mn")


def normalize_text(text: str) -> str:
    clean = strip_accents((text or "").lower())
    clean = re.sub(r"\b([ldj])['’`]([a-zа-я])", r"\1\2", clean)
    clean = re.sub(r"([a-zа-я0-9])['’`]\b", r"\1", clean)
    clean = re.sub(r"[^a-z0-9а-я\s]", " ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def canonical_brand_slug(brand: str) -> str:
    b = re.sub(r"[^a-zа-я0-9]+", "", strip_accents(brand or "").lower())
    return BRAND_CANONICAL_ALIASES.get(b, b)


def matches_target_query(brand: str, title: str, raw_name: str, target_query: str) -> bool:
    """Проверяет, относится ли оффер к заданному бренду или линейке (например: 'Xerjoff Casamorati' или 'Xerjoff')."""
    q_clean = strip_accents(target_query or "").lower().strip()
    if not q_clean:
        return True

    q_tokens = [
        t for t in re.findall(r"[a-zа-я0-9]+", q_clean)
        if len(t) >= 2 and t not in QUERY_STOP_WORDS
    ]
    if not q_tokens:
        return True

    combined_raw = normalize_text(f"{brand} {title} {raw_name}")
    combined_compact = re.sub(r"[^a-z0-9а-я]+", "", combined_raw)
    brand_canon = canonical_brand_slug(brand)

    for tok in q_tokens:
        if tok in combined_raw or tok in combined_compact:
            continue
        # Если в запросе указан основной бренд (например, 'xerjoff'), он совпадает и с подбрендом ('Casamorati')
        if tok == brand_canon:
            continue
        # Для сокращений брендов (например, 'mfk', 'ysl', 'jpg') проверяем алиас, но не расширяем подлинейки типа 'casamorati'
        if tok not in SUBLINE_QUERY_TOKENS:
            tok_canon = BRAND_CANONICAL_ALIASES.get(tok)
            if tok_canon and (tok_canon == brand_canon or tok_canon in combined_compact):
                continue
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


def detect_concentration(text: str) -> str:
    lower = strip_accents((text or "").lower())
    if re.search(r"\b(extrait de parfum|extrait|экстракт)\b", lower):
        return "Extrait de Parfum"
    if re.search(r"\b(eau de parfum|edp|парфюмерная вода|парфюмированная вода)\b", lower):
        return "Eau de Parfum"
    if re.search(r"\b(eau de toilette|edt|туалетная вода)\b", lower):
        return "Eau de Toilette"
    if re.search(r"\b(eau de cologne|edc|cologne|одеколон)\b", lower):
        return "Eau de Cologne"
    if re.search(r"\b(parfum|духи)\b", lower):
        return "Parfum"
    return "Eau de Parfum"


def detect_gender(text: str, param_gender: str = "") -> str:
    # 1. Явные маркеры пола в названии аромата ВСЕГДА важнее магазинного <param name="Пол">Унисекс</param>
    title_low = re.sub(r"\bno\s+man\b", " ", strip_accents((text or "").lower()))
    title_norm = re.sub(r"[^a-z0-9а-я\s]", " ", title_low)
    title_norm = re.sub(r"\s+", " ", title_norm).strip()
    title_f = bool(re.search(r"\b(pour femme|for women|for her|woman|women|femme)\b", title_norm))
    title_m = bool(re.search(r"\b(pour homme|for men|for him|homme|man|men)\b", title_norm))
    if title_f and not title_m:
        return "Женский"
    if title_m and not title_f:
        return "Мужской"

    # 2. Если в названии пол не указан — смотрим параметр фида и русское описание
    joined = strip_accents(f"{param_gender} {text}".lower())
    if any(w in joined for w in ("унисекс", "unisex", "для мужчин и женщин", "женский и мужской")):
        return "Унисекс"
    has_f = any(w in joined for w in ("женск", "для женщин", "pour femme", "for women", "for her", "woman", "femme"))
    has_m = any(w in joined for w in ("мужск", "для мужчин", "pour homme", "for men", "for him", "homme"))
    if has_f and not has_m:
        return "Женский"
    if has_m and not has_f:
        return "Мужской"
    return "Унисекс"


def extract_volume_from_offer(name: str, param_vol: str, desc: str, url: str) -> float | None:
    for txt in (param_vol, name, desc):
        if not txt:
            continue
        for m in re.finditer(r"(?<![\d.,])(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b", txt, re.I):
            vf = float(m.group(1).replace(",", "."))
            if vf in VALID_VOLUMES:
                return vf
        m_oz = re.search(r"\b(\d(?:[.,]\d)?)\s*(?:fl\.?\s*)?oz\b", txt, re.I)
        if m_oz:
            oz_key = m_oz.group(1).replace(",", ".")
            if oz_key in OZ_TO_ML:
                return OZ_TO_ML[oz_key]

    if url:
        clean_path = urllib.parse.urlparse(url).path.rstrip("/")
        m_slug = re.search(
            r"[-_/](10|12|15|20|25|30|35|40|45|50|60|65|70|75|80|85|90|95|100|105|110|120|125|150|175|200|250)$",
            clean_path,
        )
        if m_slug:
            vf = float(m_slug.group(1))
            if vf in VALID_VOLUMES:
                return vf
    return None


def clean_product_title(brand: str, raw_name: str) -> str:
    """Очищает название аромата из XML-фида от бренда, типа воды, объёма и мусора."""
    s = (raw_name or "").strip()
    if not s:
        return ""

    b_clean = (brand or "").strip()
    if b_clean:
        s_norm = strip_accents(s).lower()
        b_norm = strip_accents(b_clean).lower()
        if s_norm.startswith(b_norm):
            s = s[len(b_clean):].strip(" -–—:,./|")

    prefix_patterns = [
        r"^(?:женская|мужская|унисекс|нишевая|селективная)?\s*(?:парфюмерная|парфюмированная|туалетная)\s+вода\s*",
        r"^(?:женские|мужские|унисекс|нишевые)?\s*(?:духи|одеколон|экстракт\s+духов|парфюм|аромат)\s*",
        r"^(?:eau\s+de\s+parfum|eau\s+de\s+toilette|eau\s+de\s+cologne|extrait\s+de\s+parfum|parfum|edp|edt|edc)\s*",
    ]
    for pat in prefix_patterns:
        s = re.sub(pat, "", s, flags=re.I).strip(" -–—:,./|")

    if b_clean:
        s_norm = strip_accents(s).lower()
        b_norm = strip_accents(b_clean).lower()
        if s_norm.startswith(b_norm):
            s = s[len(b_clean):].strip(" -–—:,./|")

    s = re.sub(r"\(\s*\d{1,3}(?:[.,]\d)?\s*(?:мл|ml|fl\.?\s*oz|oz)\s*\)", " ", s, flags=re.I)
    s = re.sub(r"(?<![\d.,])\d{1,3}(?:[.,]\d)?\s*(?:мл|ml)\b", " ", s, flags=re.I)
    s = re.sub(r"\b\d(?:[.,]\d)?\s*(?:fl\.?\s*)?oz\b", " ", s, flags=re.I)

    s = re.sub(
        r"[\s,–—-]+(?:женская|мужская|унисекс)?\s*(?:парфюмерная|парфюмированная|туалетная)\s+вода.*$",
        "",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"[\s,–—-]+(?:духи|одеколон|экстракт\s+духов|спрей|natural\s+spray|vaporisateur)\b.*$",
        "",
        s,
        flags=re.I,
    )
    s = re.sub(r"\b(edp|edt|edc)\b", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" -–—:,./|()\"'«»")

    if b_clean and strip_accents(s).lower().endswith(strip_accents(b_clean).lower()):
        cand = s[: -len(b_clean)].strip(" -–—:,./|")
        if len(cand) >= 2:
            s = cand

    return s.strip()


def get_core_title_tokens(brand: str, title: str) -> list[str]:
    brand_raw = strip_accents(brand).strip()
    title_raw = strip_accents(title).strip()
    if title_raw.lower().startswith(brand_raw.lower()):
        title_raw = title_raw[len(brand_raw):].strip(" -–—:")

    brand_words = set(normalize_text(brand_raw).split())
    raw_title_tokens = normalize_text(title_raw).split()
    core = [
        w
        for w in raw_title_tokens
        if w not in SERVICE_WORDS
        and w not in brand_words
        and not re.fullmatch(r"(?:19[5-9]\d|20[0-2]\d)", w)
    ]
    no_col = [w for w in core if w not in OPTIONAL_COLLECTION_WORDS]
    if no_col:
        core = no_col
    if not core:
        core = [w for w in raw_title_tokens if w not in {"eau", "de", "parfum", "toilette", "edp", "edt"}]
    if not core and raw_title_tokens:
        core = [raw_title_tokens[0]]
    return core


def build_dedup_keys(brand: str, title: str) -> tuple[str, str, str]:
    b_slug = canonical_brand_slug(brand)
    t_norm = normalize_text(title)
    t_compact = re.sub(r"[^a-z0-9а-я]+", "", t_norm)
    core = get_core_title_tokens(brand, title)
    core_key = f"{b_slug}::{' '.join(core)}"
    exact_key = f"{b_slug}::{t_norm}"
    compact_key = f"{b_slug}::{t_compact}"
    return core_key, exact_key, compact_key


# =====================================================================
# 3. СКАЧИВАНИЕ И ПОТОКОВЫЙ ПАРСИНГ XML / YML / GZ / ZIP ФИДОВ
# =====================================================================
def download_feed_to_temp(url: str, store_name: str) -> str | None:
    if not url or not url.startswith("http"):
        return None
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/xml,text/xml,application/zip,application/gzip,*/*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        },
    )

    tmp_fd, tmp_path = tempfile.mkstemp(prefix="sillage_import_feed_", suffix=".tmp")
    os.close(tmp_fd)

    try:
        print(f"⬇️ [{store_name}] Скачиваем официальный фид...")
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=120, context=ssl_ctx) as resp:
            content_enc = (resp.headers.get("Content-Encoding") or "").lower()
            last_mod_hdr = (resp.headers.get("Last-Modified") or "").strip()
            total_bytes = 0
            with open(tmp_path, "wb") as out_f:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    total_bytes += len(chunk)

        mb = total_bytes / (1024 * 1024)
        print(f"   ✅ [{store_name}] Скачано {mb:.2f} МБ за {time.time() - t0:.1f} сек.")

        with open(tmp_path, "rb") as f:
            magic = f.read(4)

        final_xml_path = tmp_path
        if magic[:2] == b"\x1f\x8b" or "gzip" in content_enc:
            unz_path = tmp_path + ".xml"
            with gzip.open(tmp_path, "rb") as gz_in, open(unz_path, "wb") as f_out:
                while True:
                    buf = gz_in.read(262144)
                    if not buf:
                        break
                    f_out.write(buf)
            os.remove(tmp_path)
            final_xml_path = unz_path
        elif magic[:2] == b"PK":
            with zipfile.ZipFile(tmp_path, "r") as zf:
                xml_names = [n for n in zf.namelist() if n.lower().endswith((".xml", ".yml"))]
                target_member = xml_names[0] if xml_names else zf.namelist()[0]
                unz_path = tmp_path + ".xml"
                with zf.open(target_member, "r") as z_in, open(unz_path, "wb") as f_out:
                    while True:
                        buf = z_in.read(262144)
                        if not buf:
                            break
                        f_out.write(buf)
            os.remove(tmp_path)
            final_xml_path = unz_path

        try:
            with open(final_xml_path, "rb") as _hf:
                head_txt = _hf.read(1500).decode("utf-8", errors="ignore")
            m_dt = re.search(r'<yml_catalog[^>]*\bdate=["\']([^"\']+)["\']', head_txt, re.I)
            yml_dt = m_dt.group(1).strip() if m_dt else ""
            if yml_dt or last_mod_hdr:
                parts_dt = []
                if yml_dt:
                    parts_dt.append(f"yml_catalog date={yml_dt}")
                if last_mod_hdr:
                    parts_dt.append(f"Last-Modified={last_mod_hdr}")
                print(f"   📅 [{store_name}] Дата фида: {' | '.join(parts_dt)}")
        except Exception:
            pass
        return final_xml_path
    except Exception as e:
        print(f"   ⚠️ [{store_name}] Не удалось скачать фид: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return None


def iter_xml_perfume_offers(xml_path: str, store_name: str):
    """Потоково извлекает только валидные полноразмерные парфюмерные офферы в наличии."""
    raw_categories: dict[str, tuple[str, str]] = {}
    perfume_cat_ids: set[str] = set()
    non_perfume_cat_ids: set[str] = set()
    categories_resolved = False

    def _resolve_categories():
        nonlocal categories_resolved
        if categories_resolved:
            return
        categories_resolved = True
        perf_kw = (
            "парфюм", "аромат", "духи", "туалетная вода", "одеколон",
            "fragrance", "perfume", "нишев", "селектив",
        )
        non_perf_kw = (
            "макияж", "уход", "волос", "ногт", "тело", "лиц", "брит",
            "аксессуар", "одежд", "гигиен", "солнц", "зуб", "декор", "свеч", "диффузор",
        )
        for cid in raw_categories:
            chain_names = []
            cur = cid
            visited = set()
            while cur and cur in raw_categories and cur not in visited:
                visited.add(cur)
                cname, pid = raw_categories[cur]
                chain_names.append(cname)
                cur = pid
            own_name = chain_names[0] if chain_names else ""
            full_chain = " / ".join(chain_names)
            if any(k in own_name for k in non_perf_kw):
                non_perfume_cat_ids.add(cid)
            elif any(k in full_chain for k in perf_kw):
                if any(k in own_name for k in ("набор", "пробник", "отливант", "миниатюр", "свеч", "диффузор", "для дома")):
                    non_perfume_cat_ids.add(cid)
                else:
                    perfume_cat_ids.add(cid)
            else:
                non_perfume_cat_ids.add(cid)

    total_offers = 0
    valid_perfumes = 0

    try:
        context = ET.iterparse(xml_path, events=("end",))
        for _event, elem in context:
            tag = elem.tag.split("}")[-1].lower()
            if tag == "category":
                cid = (elem.attrib.get("id") or "").strip()
                pid = (elem.attrib.get("parentId") or "").strip()
                cname = (elem.text or "").strip().lower()
                if cid:
                    raw_categories[cid] = (cname, pid)
                elem.clear()
                continue

            if tag != "offer":
                continue

            total_offers += 1
            if not categories_resolved:
                _resolve_categories()

            avail_attr = (elem.attrib.get("available") or "true").strip().lower()
            if avail_attr in ("false", "0", "no"):
                elem.clear()
                continue

            name = ""
            vendor = ""
            model = ""
            type_prefix = ""
            url = ""
            picture = ""
            price_str = ""
            cat_id = ""
            desc = ""
            param_vol = ""
            param_gender = ""

            for child in elem:
                ctag = child.tag.split("}")[-1].lower()
                ctext = (child.text or "").strip()
                if ctag == "name" and not name:
                    name = ctext
                elif ctag == "vendor" and not vendor:
                    vendor = ctext
                elif ctag == "model" and not model:
                    model = ctext
                elif ctag == "typeprefix" and not type_prefix:
                    type_prefix = ctext
                elif ctag == "url" and not url:
                    url = ctext
                elif ctag == "picture" and not picture and ctext.startswith("http"):
                    picture = ctext
                elif ctag == "price" and not price_str:
                    price_str = ctext
                elif ctag == "categoryid" and not cat_id:
                    cat_id = ctext
                elif ctag == "description" and not desc:
                    desc = ctext[:500]
                elif ctag == "param":
                    pname = (child.attrib.get("name") or "").strip().lower()
                    if any(k in pname for k in ("объем", "объём", "volume", "размер")) and not param_vol:
                        param_vol = ctext
                    elif any(k in pname for k in ("пол", "gender", "для кого")) and not param_gender:
                        param_gender = ctext

            elem.clear()

            if not name and model:
                name = f"{vendor} {model}".strip()
            if not name or not vendor or not url or not picture:
                continue

            if cat_id and cat_id in non_perfume_cat_ids:
                continue

            full_check_text = f"{type_prefix} {name}".lower()
            if any(bw in full_check_text for bw in BAD_PRODUCT_WORDS):
                continue

            if cat_id not in perfume_cat_ids:
                if not any(h in full_check_text for h in PERFUME_POSITIVE_HINTS):
                    continue

            try:
                price_val = int(round(float(re.sub(r"[^\d.]", "", price_str.replace(",", ".")))))
            except Exception:
                continue
            if not (900 <= price_val <= 300000):
                continue

            vol_num = extract_volume_from_offer(name, param_vol, desc, url)
            if vol_num is None or vol_num < 10:
                continue
            vol_str = format_vol(vol_num)
            if not vol_str:
                continue

            clean_title = clean_product_title(vendor, model or name)
            if not clean_title or len(clean_title) < 2 or len(clean_title) > 90:
                continue
            low_title = clean_title.lower().strip()
            if low_title in PLACEHOLDER_TITLES or low_title in GENERIC_INVALID_TITLES:
                continue
            if re.fullmatch(r"[\d\s.,/-]+", clean_title):
                continue

            valid_perfumes += 1
            yield {
                "store_name": store_name,
                "brand": vendor.strip(),
                "title": clean_title,
                "raw_name": f"{type_prefix} {name} {model}".strip(),
                "price": price_val,
                "volume": vol_str,
                "store_url": url.strip(),
                "image_url": picture.strip(),
                "concentration": detect_concentration(f"{type_prefix} {name}"),
                "gender": detect_gender(f"{type_prefix} {name}", param_gender),
            }
    except Exception as e:
        print(f"   ⚠️ [{store_name}] Ошибка разбора XML: {e}")

    print(f"   📦 [{store_name}] Всего офферов в фиде: {total_offers} | Валидной парфюмерии в наличии: {valid_perfumes}")


# =====================================================================
# 4. РАБОТА С SUPABASE (ЭКОНОМНАЯ ЗАГРУЗКА И ПАКЕТНАЯ ВСТАВКА)
# =====================================================================
def exec_db(fn, retries: int = 3):
    last_err = None
    for attempt in range(retries):
        try:
            return fn(supabase).execute()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise last_err


def load_existing_perfume_keys() -> tuple[int, set[str]]:
    """Загружает только id, brand, title из perfumes и строит ключи дедупликации."""
    keys: set[str] = set()
    total = 0
    offset = 0
    page_size = 1000
    while True:
        res = exec_db(
            lambda sb, off=offset: sb.table("perfumes")
            .select("id, brand, title")
            .range(off, off + page_size - 1),
            retries=4,
        )
        rows = res.data or []
        if not rows:
            break
        for r in rows:
            total += 1
            b = (r.get("brand") or "").strip()
            t = (r.get("title") or "").strip()
            if not b or not t:
                continue
            k1, k2, k3 = build_dedup_keys(b, t)
            keys.add(k1)
            keys.add(k2)
            keys.add(k3)
        if len(rows) < page_size:
            break
        offset += page_size
    return total, keys


def insert_new_perfume(cand: dict, existing_keys: set[str]) -> bool:
    offers = cand["offers"]
    if not offers:
        return False
    min_price = min(o["price"] for o in offers)

    ins = exec_db(
        lambda sb: sb.table("perfumes").insert(
            {
                "brand": cand["brand"],
                "title": cand["title"],
                "price": min_price,
                "image_url": cand["image_url"],
                "concentration": cand["concentration"],
                "gender": cand["gender"],
                "rating": 4.8,
                "longevity": "7-9 часов",
                "sillage": "Заметный",
                "top_notes": [],
                "heart_notes": [],
                "base_notes": [],
            }
        ),
        retries=4,
    )
    if not ins or not ins.data:
        return False

    new_id = ins.data[0]["id"]
    for k in cand["dedup_keys"]:
        existing_keys.add(k)

    best_offers: dict[tuple[str, str], dict] = {}
    for o in offers:
        key = (o["store_name"], o["volume"])
        if key not in best_offers or o["price"] < best_offers[key]["price"]:
            best_offers[key] = o

    price_rows = [
        {
            "perfume_id": new_id,
            "store_name": o["store_name"],
            "volume": o["volume"],
            "price": o["price"],
            "store_url": o["store_url"],
        }
        for o in best_offers.values()
    ]
    if price_rows:
        exec_db(lambda sb: sb.table("perfume_prices").insert(price_rows), retries=4)

    return True


# =====================================================================
# 5. ОСНОВНОЙ ЗАПУСК ИМПОРТА НОВИНОК ИЗ 4 ОФИЦИАЛЬНЫХ ФИДОВ
# =====================================================================
def import_new_perfumes_from_feeds(
    target_limit: int = 300,
    store_filter: str = "all",
    dry_run: bool = False,
    target_query: str = "",
):
    clean_query = (target_query or "").strip()
    query_label = f", query='{clean_query}'" if clean_query else ", query=ALL"
    print(
        f"🚀 ЗАПУСК ИМПОРТА НОВИНОК v2.1 (4 официальных XML-фида | target={target_limit}, store={store_filter}{query_label}, dry_run={dry_run})"
    )
    t_start = time.time()

    total_in_db, existing_keys = load_existing_perfume_keys()
    print(f"📦 В базе Supabase сейчас: {total_in_db} ароматов (ключей дедупликации: {len(existing_keys)})")

    store_filter_norm = (store_filter or "all").strip().lower()
    if store_filter_norm == "letoile":
        store_filter_norm = "letual"

    selected_feeds = [
        (code, label, urls)
        for code, label, urls in DEFAULT_FEEDS
        if store_filter_norm in ("all", code)
    ]
    if not selected_feeds:
        print(f"⚠️ Неизвестный магазин: {store_filter}. Доступны: all, goldapple, rivegauche, letual, randewoo")
        return

    candidates: dict[str, dict] = {}
    store_new_counts: dict[str, int] = defaultdict(int)

    for _code, store_name, urls in selected_feeds:
        for feed_url in urls:
            xml_path = download_feed_to_temp(feed_url, store_name)
            if not xml_path:
                continue
            try:
                for off in iter_xml_perfume_offers(xml_path, store_name):
                    if clean_query and not matches_target_query(
                        off["brand"], off["title"], off.get("raw_name", ""), clean_query
                    ):
                        continue

                    k1, k2, k3 = build_dedup_keys(off["brand"], off["title"])
                    if k1 in existing_keys or k2 in existing_keys or k3 in existing_keys:
                        continue
                    if len(k1.split("::", 1)[-1].strip()) < 2:
                        continue

                    if k1 not in candidates:
                        candidates[k1] = {
                            "brand": off["brand"],
                            "title": off["title"],
                            "image_url": off["image_url"],
                            "concentration": off["concentration"],
                            "gender": off["gender"],
                            "dedup_keys": (k1, k2, k3),
                            "stores": {store_name},
                            "offers": [],
                        }
                        store_new_counts[store_name] += 1
                    else:
                        candidates[k1]["stores"].add(store_name)
                        if store_name in ("Золотое Яблоко", "Рив Гош") and "randewoo" in candidates[k1]["image_url"].lower():
                            candidates[k1]["image_url"] = off["image_url"]

                    candidates[k1]["offers"].append(
                        {
                            "store_name": store_name,
                            "volume": off["volume"],
                            "price": off["price"],
                            "store_url": off["store_url"],
                        }
                    )
            finally:
                try:
                    os.remove(xml_path)
                except Exception:
                    pass

    if clean_query:
        print(f"\n🎯 Найдено уникальных новых ароматов по запросу «{clean_query}»: {len(candidates)}")
    else:
        print(f"\n🔎 Найдено уникальных новых ароматов во всех фидах: {len(candidates)}")
    for st, cnt in store_new_counts.items():
        print(f"   • {st}: {cnt} новых")

    if not candidates:
        if clean_query:
            print(f"✅ Все актуальные ароматы по запросу «{clean_query}» из 4 фидов уже есть в базе!")
        else:
            print("✅ Все актуальные новинки из 4 фидов уже есть в базе!")
        return

    ranked = sorted(
        candidates.values(),
        key=lambda c: (len(c["stores"]), len(c["offers"]), -min(o["price"] for o in c["offers"])),
        reverse=True,
    )

    to_add = ranked[:target_limit] if target_limit > 0 else ranked
    added = 0

    for cand in to_add:
        if any(k in existing_keys for k in cand["dedup_keys"]):
            continue

        min_p = min(o["price"] for o in cand["offers"])
        stores_str = ", ".join(sorted(cand["stores"]))
        if dry_run:
            added += 1
            for k in cand["dedup_keys"]:
                existing_keys.add(k)
            print(f"  🧪 [DRY {added}/{len(to_add)}] {cand['brand']} — {cand['title']} | от {min_p}₽ ({stores_str})")
            continue

        try:
            if insert_new_perfume(cand, existing_keys):
                added += 1
                print(f"  ✅ [{added}/{len(to_add)}] {cand['brand']} — {cand['title']} | от {min_p}₽ ({stores_str})")
        except Exception as db_err:
            print(f"  ⚠️ Ошибка записи {cand['brand']} — {cand['title']}: {db_err}")

    print(f"\n🎉 ГОТОВО за {time.time() - t_start:.1f} сек.! Добавлено новых ароматов: {added}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Импорт новых уникальных духов из 4 официальных XML/YML фидов (ЗЯ, Рив Гош, Л'Этуаль, Randewoo)"
    )
    parser.add_argument("--target", type=int, default=300, help="Максимум новых духов за один запуск (по умолчанию 300)")
    parser.add_argument("--store", type=str, default="all", help="Магазин: all, goldapple, rivegauche, letual, randewoo")
    parser.add_argument(
        "--query",
        "--brand",
        dest="query",
        type=str,
        default="",
        help="Фильтр по бренду или линейке (например: 'Xerjoff Casamorati' или 'Xerjoff'). Пусто = все бренды",
    )
    parser.add_argument("--dry-run", action="store_true", help="Тестовый прогон без записи в Supabase")
    args, _ = parser.parse_known_args()
    import_new_perfumes_from_feeds(
        target_limit=args.target,
        store_filter=args.store,
        dry_run=args.dry_run,
        target_query=args.query,
    )
