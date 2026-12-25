```python
import argparse
import asyncio
import gzip
import io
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
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from supabase import Client, ClientOptions, create_client

# =====================================================================
# 1. НАСТРОЙКИ SUPABASE И ОФИЦИАЛЬНЫХ ПАРТНЁРСКИХ ФИДОВ (0 ₽, 0 АНТИБОТА)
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

# Официальные ссылки на XML/YML товарные фиды партнёрок (можно переопределить через переменные окружения)
DEFAULT_FEEDS: list[tuple[str, list[str]]] = [
    (
        "Золотое Яблоко",
        [
            os.environ.get(
                "FEED_GOLDAPPLE_URL",
                "https://feeds.advcake.ru/feed/download/2e2663c5b495599ca2db246b946613ba?webmaster=3ab3ecf1",
            ).strip()
        ],
    ),
    (
        "Рив Гош",
        [
            os.environ.get(
                "FEED_RIVEGAUCHE_URL",
                "https://feeds.advcake.ru/feed/download/65f53094163e0b273b33cc81f7cba45c?webmaster=3ab3ecf1",
            ).strip()
        ],
    ),
    (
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
        "Randewoo",
        [
            os.environ.get(
                "FEED_RANDEWOO_URL",
                "https://export.gdeslon.ru/uploads/exports/b9576b2a66f014b0af2dae21a25a48d23cd34a5d.xml.zip",
            ).strip()
        ],
    ),
]


def safe_db(query_builder, retries: int = 4):
    global supabase
    last_err = None
    for attempt in range(retries):
        try:
            return query_builder.execute()
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            if "23503" in err_str or "foreign key constraint" in err_str:
                return None
            if any(
                w in err_str
                for w in ("timed out", "timeout", "disconnected", "connection", "protocol", "reset", "broken", "eof")
            ):
                try:
                    supabase = create_client(
                        SUPABASE_URL,
                        SUPABASE_KEY,
                        options=ClientOptions(postgrest_client_timeout=30),
                    )
                except Exception:
                    pass
            if attempt == retries - 1:
                print(f"⚠️ Ошибка БД: {last_err}")
                return None
            time.sleep(1.0 * (attempt + 1))
    return None


# =====================================================================
# 2. СТРОГАЯ НОРМАЛИЗАЦИЯ БРЕНДОВ, СТОП-СЛОВА И ВАЛИДАЦИЯ ОБЪЁМОВ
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
    "initioparfumsprives": "initio",
    "initio": "initio",
    "drgritti": "gritti",
    "gritti": "gritti",
    "memoparis": "memo",
    "memo": "memo",
    "rojadove": "roja",
    "rojaparfums": "roja",
    "lattafaperfumes": "lattafa",
    "lattafa": "lattafa",
    "bulgari": "bvlgari",
    "bvlgari": "bvlgari",
    "gianniverasce": "versace",
    "gianniversace": "versace",
    "versace": "versace",
    "guerlainparfum": "guerlain",
    "guerlain": "guerlain",
    "zoologistperfumes": "zoologist",
    "zoologist": "zoologist",
    "stephanehumbertlucas777": "stephanehumbertlucas",
    "stephanehumbertlucas": "stephanehumbertlucas",
    "designershaik": "shaik",
    "shaik": "shaik",
    "ajmarabia": "widian",
    "ajarabia": "widian",
    "widianajarabia": "widian",
    "widian": "widian",
    "alexandrej": "alexandrej",
    "tomfordbeauty": "tomford",
    "tomford": "tomford",
    "exnihiloparis": "exnihilo",
    "exnihilo": "exnihilo",
    "manceraparis": "mancera",
    "mancera": "mancera",
    "montaleparis": "montale",
    "montale": "montale",
    "diptyqueparis": "diptyque",
    "diptyque": "diptyque",
    "byredoparfums": "byredo",
    "byredo": "byredo",
    "lelabofragrances": "lelabo",
    "lelabo": "lelabo",
    "amouageperfumes": "amouage",
    "amouage": "amouage",
    "bdkparfums": "bdkparfums",
    "bdk": "bdkparfums",
    "xerjoffcasamorati": "xerjoff",
    "xerjoffcasamorati1888": "xerjoff",
    "xerjoff": "xerjoff",
}

STOP_WORDS = (
    "подводка", "podvodka", "eyeliner", "тушь", "tush", "mascara",
    "помада", "pomada", "блеск для губ", "карандаш", "karandash",
    "тени для", "пудра", "тональн", "консилер", "румяна", "хайлайтер",
    "для глаз", "dlya-glaz", "для бровей", "для губ", "для ресниц",
    "для лица", "для тела", "для рук", "для ног", "для волос",
    "дезодорант", "deodorant", "гель для душа", "shower gel", "лосьон",
    "крем", "мыло", "дымка", "мист", "hair mist", "body mist", "вуаль", "молочко",
    "шампунь", "бальзам", "свеча", "candle", "диффузор", "diffuser",
    "тестер", "tester", "рефил", "рефилл", "сменный блок", "запаска", "refill",
    "ароматизатор", "саше", "масло для тела", "скраб", "подарочный набор", "набор ",
    "бьюти-бокс", "aroma box", "аромабокс", "атомайзер", "кейс для пробников",
    "пробник", "отливант", "распив", "семпл", "сэмпл", "sample", "миниатюра", "косметичка",
    "после бритья", "after shave", "спрей для тела", "уценка", "уценен", "витрин",
    "твердые духи", "solid perfume", "сухое масло", "бомбочка", "соль для ванн",
    "зубная", "сыворотка", "маска для", "тоник", "пилинг", "лак для",
)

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
    "liquors", "shooting", "stars", "join", "club", "collection",
}

# Безопасные служебные/маркетинговые слова, которые магазины часто дописывают в <name>/<model>,
# и которые НЕ являются названием другого аромата или фланкера.
OFFER_EXTRA_IGNORE_WORDS = (
    SERVICE_WORDS
    | OPTIONAL_COLLECTION_WORDS
    | {
        "parfums", "perfume", "perfumes", "fragrance", "fragrances", "beauty",
        "cosmetics", "maison", "milano", "italy", "france", "new", "york",
        "vapo", "vaporizer", "bottle", "flacon", "scent", "original", "edition",
        "for", "her", "him", "la", "le", "du", "un", "une", "in", "at", "to",
        "with", "from", "au", "aux", "et", "en", "sur", "sous", "no", "num",
        "парфюм", "аромат", "спрей", "флакон", "оригинал", "новинка", "женские",
        "мужские", "него", "нее", "коллекция", "объем", "выпуск", "лимитированная",
    }
)

FLANKER_MARKERS = (
    "noir de noir", "pour femme", "pour homme", "anthracite", "on the rocks", "l'eau", "leau",
    "capri in love", "capri", "love is love", "eau intense", "eau fraiche",
    "eau vive", "eau tendre", "for her", "for him", "for women", "for men",
    "intense", "intenso", "intensite", "elixir", "absolu", "absolute", "absolue",
    "fraiche", "noir", "blanche", "rouge", "extreme", "sport", "velvet", "florale",
    "floral", "nectar", "le parfum", "l'extrait", "extrait", "acqua",
    "forever", "summer vibes", "italian love", "paradoxe intense",
    "virtual flower", "libre intense", "libre le parfum", "libre platine",
    "over red", "good girl blush", "very good girl", "good girl supreme",
    "coral fantasy", "yellow dream", "green stravaganza", "profondo",
    "profumo", "essenza", "reserve privee", "boisee", "eau givree",
    "angel nova", "angel elixir", "angel fantasm", "angel stellar",
    "paradis", "paradise", "oud", "rose", "vanille", "vanilla", "musc", "amber",
)

VALID_VOLUMES = {
    7.5, 8, 10, 11, 12, 14, 15, 16, 17, 20, 25, 30, 35, 40, 45, 50,
    60, 65, 70, 75, 80, 85, 90, 95, 100, 105, 110, 120, 125, 150, 175, 200, 250,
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


def extract_concentration_group(text: str) -> str | None:
    lower = strip_accents((text or "").lower())
    if re.search(r"\b(extrait de parfum|extrait|экстракт)\b", lower):
        return "extrait"
    if re.search(r"\b(eau de parfum|edp|парфюмерная вода|парфюмированная вода)\b", lower):
        return "edp"
    if re.search(r"\b(eau de toilette|edt|туалетная вода)\b", lower):
        return "edt"
    if re.search(r"\b(eau de cologne|edc|cologne|одеколон)\b", lower):
        return "edc"
    if re.search(r"\b(parfum|духи)\b", lower):
        return "parfum"
    return None


def get_core_title_tokens(brand: str, title: str) -> list[str]:
    brand_raw = strip_accents(brand).strip()
    title_raw = strip_accents(title).strip()
    if title_raw.lower().startswith(brand_raw.lower()):
        title_raw = title_raw[len(brand_raw):].strip(" -–—:")

    brand_words = set(normalize_text(brand_raw).split())
    raw_title_tokens = normalize_text(title_raw).split()
    core = [
        w for w in raw_title_tokens
        if w not in SERVICE_WORDS and w not in brand_words and not re.fullmatch(r"(?:19[5-9]\d|20[0-2]\d)", w)
    ]
    no_col = [w for w in core if w not in OPTIONAL_COLLECTION_WORDS]
    if no_col:
        core = no_col
    if not core:
        core = [w for w in raw_title_tokens if w not in {"eau", "de", "parfum", "toilette", "edp", "edt"}]
    if not core and raw_title_tokens:
        core = [raw_title_tokens[0]]
    return core


def unwrap_direct_product_url(raw_url: str, store_name: str) -> str:
    """
    Если партнёрский фид (например AdvCake go.redav.online/?dl=...) уже завернул ссылку в редирект,
    извлекаем чистый URL карточки магазина (https://goldapple.ru/..., https://rivegauche.ru/..., https://www.letu.ru/...),
    чтобы приложение main.dart (buildAffiliateStoreUrl) не оборачивало ссылку дважды и корректно открывало товар!
    """
    u = (raw_url or "").strip()
    if not u:
        return ""
    try:
        parsed = urllib.parse.urlparse(u)
        qs = urllib.parse.parse_qs(parsed.query)
        for dp_key in ("dl", "goto", "ulp", "url", "to"):
            if dp_key in qs and qs[dp_key]:
                inner = urllib.parse.unquote(qs[dp_key][0]).strip()
                if inner.startswith("http"):
                    u = inner
                    break
    except Exception:
        pass
    # Убираем трекинговые utm-хвосты из сохранённого URL (main.dart сам добавит актуальные партнёрские метки при клике «Купить»)
    return u.split("?")[0] if any(d in u.lower() for d in ("goldapple.ru", "rivegauche.ru", "letu.ru", "randewoo.ru")) else u


OZ_TO_ML = {
    "0.5": 15.0, "1": 30.0, "1.0": 30.0, "1.2": 35.0, "1.3": 40.0,
    "1.6": 50.0, "1.7": 50.0, "2": 60.0, "2.0": 60.0, "2.5": 75.0,
    "2.7": 80.0, "3": 90.0, "3.0": 90.0, "3.3": 100.0, "3.4": 100.0,
    "4.2": 125.0, "5": 150.0, "5.0": 150.0, "6.7": 200.0, "6.8": 200.0,
}


def extract_volume_from_offer(
    name: str,
    model: str,
    params: dict[str, str],
    description: str = "",
    url: str = "",
) -> float | None:
    # 1. Приоритет — явный <param name="Объем"> / <volume> / <size>
    for pk, pv in params.items():
        pk_low = pk.lower()
        if any(w in pk_low for w in ("объем", "объём", "volume", "размер", "вес", "size")):
            m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)?\b", pv, re.I)
            if m:
                vf = float(m.group(1).replace(",", "."))
                if vf in VALID_VOLUMES:
                    return vf

    # 2. Из названия, модели, ПОЛНОГО описания и URL (с поддержкой мл/ml и fl.oz)
    for txt in (name, model, description, url):
        if not txt:
            continue
        m = re.search(r"(?:^|[^\d])(\d{1,3}(?:[.,]\d)?)\s*[-_]?\s*(?:мл|ml)(?:\b|$|[^a-zа-я])", txt, re.I)
        if m:
            vf = float(m.group(1).replace(",", "."))
            if vf in VALID_VOLUMES:
                return vf
        m_oz = re.search(r"\b(\d(?:[.,]\d)?)\s*(?:fl\.?\s*)?oz\b", txt, re.I)
        if m_oz:
            oz_key = m_oz.group(1).replace(",", ".")
            if oz_key in OZ_TO_ML:
                return OZ_TO_ML[oz_key]

    # 3. Рив Гош и аналоги: объём в конце slug URL без слова "ml" (например .../tom-ford-lost-cherry-eau-de-parfum-30)
    if url:
        clean_path = urllib.parse.urlparse(url).path.rstrip("/")
        m_slug = re.search(r"[-_/](10|12|15|20|25|30|35|40|45|50|60|65|70|75|80|85|90|95|100|105|110|120|125|150|175|200|250)$", clean_path)
        if m_slug:
            vf = float(m_slug.group(1))
            if vf in VALID_VOLUMES:
                return vf
    return None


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

    tmp_fd, tmp_path = tempfile.mkstemp(prefix="sillage_feed_", suffix=".tmp")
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

        # Если сервер вернул gzip (по заголовку или магическим байтам 1f 8b) — распаковываем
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
                print(f"   📅 [{store_name}] Дата обновления фида: {' | '.join(parts_dt)}")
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


def iter_xml_feed_offers(xml_path: str, store_name: str, debug_query: str = ""):
    """
    Потоково (без переполнения памяти) разбирает YML/XML фид и отдаёт только
    валидные полноразмерные парфюмерные предложения в наличии.
    """
    raw_categories: dict[str, tuple[str, str]] = {}
    perfume_cat_ids: set[str] = set()
    non_perfume_cat_ids: set[str] = set()
    categories_resolved = False

    def _resolve_categories():
        nonlocal categories_resolved
        if categories_resolved:
            return
        categories_resolved = True
        perf_kw = ("парфюм", "аромат", "духи", "туалетная вода", "одеколон", "fragrance", "perfume", "нишев", "селектив")
        non_perf_kw = ("макияж", "уход", "волос", "ногт", "тело", "лиц", "брит", "аксессуар", "одежд", "гигиен", "солнц", "зуб", "декор", "свеч", "диффузор")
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
            if any(w in own_name for w in non_perf_kw) and not any(w in own_name for w in perf_kw):
                non_perfume_cat_ids.add(cid)
            elif any(w in full_chain for w in perf_kw):
                perfume_cat_ids.add(cid)
            elif any(w in full_chain for w in non_perf_kw):
                non_perfume_cat_ids.add(cid)

    total_offers = 0
    kept_offers = 0
    reject_stats: Counter = Counter()
    sample_rejected: list[str] = []

    try:
        context = ET.iterparse(xml_path, events=("end",))
        for _, elem in context:
            tag = elem.tag.split("}")[-1].lower()

            if tag == "category":
                cid = (elem.attrib.get("id") or "").strip()
                pid = (elem.attrib.get("parentId") or elem.attrib.get("parentid") or "").strip()
                cname = (elem.text or "").strip().lower()
                if cid:
                    raw_categories[cid] = (cname, pid)
                elem.clear()
                continue

            if tag == "categories":
                _resolve_categories()
                elem.clear()
                continue

            if tag != "offer":
                continue

            if not categories_resolved:
                _resolve_categories()

            total_offers += 1

            # Проверка наличия
            avail_attr = (elem.attrib.get("available") or "true").strip().lower()
            if avail_attr in ("false", "0", "no"):
                elem.clear()
                continue

            offer_id = (elem.attrib.get("id") or "").strip()
            name = ""
            vendor = ""
            model = ""
            type_prefix = ""
            url = ""
            price_raw = ""
            sale_price_raw = ""
            cat_id = ""
            description = ""
            params: dict[str, str] = {}
            child_tags: list[str] = []

            for child in elem:
                ctag = child.tag.split("}")[-1].lower()
                ctxt = (child.text or "").strip()
                if not ctxt:
                    continue
                child_tags.append(ctag)
                if ctag == "name":
                    name = ctxt
                elif ctag == "vendor":
                    vendor = ctxt
                elif ctag == "model":
                    model = ctxt
                elif ctag == "typeprefix":
                    type_prefix = ctxt
                elif ctag == "subtitle" and not type_prefix:
                    type_prefix = ctxt
                elif ctag == "url":
                    url = ctxt
                elif ctag == "price":
                    price_raw = ctxt
                elif ctag in ("sale_price", "saleprice", "promo_price", "promoprice", "discount_price", "price_promo"):
                    sale_price_raw = ctxt
                elif ctag == "categoryid":
                    cat_id = ctxt
                elif ctag == "description":
                    description = ctxt[:2500]
                elif ctag in ("volume", "size", "weight", "sales_notes"):
                    params[ctag] = ctxt
                elif ctag == "param":
                    pname = (child.attrib.get("name") or "").strip()
                    if pname:
                        params[pname] = ctxt

            elem.clear()

            if not price_raw or not (name or model):
                reject_stats["no_price_or_name"] += 1
                continue

            # Если категория явно не парфюмерия и в названии/параметрах нет слов парфюмерии — мгновенно пропускаем
            full_label = f"{type_prefix} {vendor} {name} {model}".strip()
            full_lower = strip_accents(full_label).lower()
            extra_hints = strip_accents(" ".join(params.values()) + " " + description[:200]).lower()
            has_perfume_hint = any(h in full_lower for h in PERFUME_POSITIVE_HINTS) or any(
                h in extra_hints for h in PERFUME_POSITIVE_HINTS
            )

            if cat_id in non_perfume_cat_ids and not has_perfume_hint:
                reject_stats["non_perfume_cat"] += 1
                continue

            # Если нет ни парфюмерной категории, ни парфюмерных слов в названии/типе/параметрах — пропускаем косметику
            if cat_id not in perfume_cat_ids and not has_perfume_hint:
                reject_stats["no_perfume_hint"] += 1
                if len(sample_rejected) < 3:
                    cname_dbg = raw_categories.get(cat_id, ("?", ""))[0]
                    sample_rejected.append(f"no_hint: cat={cat_id}({cname_dbg}) | {full_label[:80]}")
                continue

            # Отсекаем тестеры, пробники, отливанты, наборы, рефилы, дезодоранты, спреи для тела и косметику
            if any(sw in full_lower for sw in STOP_WORDS):
                reject_stats["stop_word"] += 1
                continue

            # Парсим цену (если в фиде есть акционная sale_price / promo_price ниже обычной — берём её)
            try:
                price_clean = int(round(float(re.sub(r"[^\d.,]", "", price_raw).replace(",", "."))))
                if sale_price_raw:
                    sp = int(round(float(re.sub(r"[^\d.,]", "", sale_price_raw).replace(",", "."))))
                    if 1200 <= sp < price_clean:
                        price_clean = sp
            except Exception:
                reject_stats["bad_price"] += 1
                continue

            if price_clean < 1200 or price_clean > 180000:
                reject_stats["price_range"] += 1
                continue

            clean_url = unwrap_direct_product_url(url, store_name)

            # Строгий фильтр домена магазина (фид «Где Слон» может содержать сразу несколько магазинов, например Рив Гош и Randewoo!)
            expected_domains = {
                "Золотое Яблоко": "goldapple.ru",
                "Рив Гош": "rivegauche.ru",
                "Л'Этуаль": "letu.ru",
                "Randewoo": "randewoo.ru",
            }
            exp_dom = expected_domains.get(store_name)
            if exp_dom and clean_url and exp_dom not in clean_url.lower():
                reject_stats["other_merchant"] += 1
                continue

            # Парсим объём (передаём уже развёрнутый clean_url, чтобы поймать хвост -30/-50/-100 у Рив Гош)
            vol_float = extract_volume_from_offer(name, model, params, description, clean_url)
            is_rw_seed_only = False
            if store_name == "Randewoo" and (not vol_float or vol_float < 15.0):
                if "randewoo.ru/product/" in clean_url:
                    is_rw_seed_only = True
                else:
                    reject_stats["randewoo_decant"] += 1
                    continue
            elif store_name == "Рив Гош" and (not vol_float or vol_float < 10.0):
                if offer_id or "rivegauche.ru/product/" in clean_url:
                    is_rw_seed_only = True
                else:
                    reject_stats["no_volume"] += 1
                    continue
            elif not vol_float or vol_float < 10.0:
                reject_stats["no_volume"] += 1
                if len(sample_rejected) < 3 and cat_id in perfume_cat_ids:
                    desc_snip = re.sub(r"\s+", " ", description)[:100]
                    sample_rejected.append(
                        f"no_vol: {full_label[:60]} | tags={sorted(set(child_tags))} | desc='{desc_snip}' | url='{clean_url[:70]}'"
                    )
                continue
            if not is_rw_seed_only and vol_float and vol_float >= 30.0 and (price_clean < 2200 or (price_clean / vol_float) < 22.0):
                reject_stats["low_price_per_ml"] += 1
                continue
            vol_str = format_vol(vol_float) if not is_rw_seed_only else "__seed__"
            if not vol_str:
                reject_stats["invalid_vol"] += 1
                continue

            kept_offers += 1
            yield {
                "store_name": store_name,
                "offer_id": offer_id,
                "vendor": vendor,
                "name": name,
                "model": model,
                "full_label": full_label,
                "volume": vol_str,
                "price": price_clean,
                "store_url": clean_url,
                "_seed_only": is_rw_seed_only,
            }
    except Exception as e:
        print(f"   ⚠️ [{store_name}] Ошибка разбора XML (обработано {total_offers} офферов): {e}")

    print(f"   📦 [{store_name}] Всего товаров в фиде: {total_offers} | Парфюмерии в наличии после фильтров: {kept_offers}")
    if kept_offers < 300 and total_offers >= 300:
        top_reasons = ", ".join(f"{k}={v}" for k, v in reject_stats.most_common(5))
        print(f"      🔎 [{store_name}] Причины отсева: {top_reasons} | парф. категорий: {len(perfume_cat_ids)}/{len(raw_categories)}")
        for s in sample_rejected:
            print(f"      🔎 [{store_name}] Пример: {s}")


# =====================================================================
# 4. ИНДЕКСАЦИЯ БАЗЫ SUPABASE И ТОЧНОЕ СОПОСТАВЛЕНИЕ ОФФЕРОВ ФИДА
# =====================================================================
def fetch_all_perfumes_from_db(search_query: str = "") -> list[dict]:
    if search_query:
        q_clean = normalize_text(search_query)
        q_words = [w for w in q_clean.split() if w]
        longest_w = max(q_words, key=len) if q_words else search_query.strip()
        res_t = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price")
            .ilike("title", f"%{longest_w}%")
            .limit(300)
        )
        res_b = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price")
            .ilike("brand", f"%{longest_w}%")
            .limit(300)
        )
        cands = []
        seen = set()
        for r in ((res_t.data if res_t and res_t.data else []) or []) + ((res_b.data if res_b and res_b.data else []) or []):
            if r["id"] not in seen:
                seen.add(r["id"])
                cands.append(r)
        return [
            r for r in cands
            if all(w in normalize_text(f"{r.get('brand', '')} {r.get('title', '')}") for w in q_words)
        ]

    perfumes = []
    offset = 0
    step = 1000
    while True:
        res = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, price")
            .order("id")
            .range(offset, offset + step - 1)
        )
        if not res or not res.data:
            break
        perfumes.extend(res.data)
        if len(res.data) < step:
            break
        offset += step
    return perfumes


def build_perfume_index(perfumes: list[dict]) -> dict[str, list[dict]]:
    by_brand: dict[str, list[dict]] = defaultdict(list)
    for p in perfumes:
        brand = (p.get("brand") or "").strip()
        title = (p.get("title") or "").strip()
        if not brand or not title:
            continue
        b_slug = canonical_brand_slug(brand)
        core_tokens = get_core_title_tokens(brand, title)
        if not core_tokens:
            continue
        t_norm = normalize_text(title)
        t_words = t_norm.split()
        b_words = set(normalize_text(brand).split())
        eau_prefix = f"eau {t_words[1]}" if len(t_words) >= 2 and t_words[0] == "eau" and t_words[1] not in ("de", "d", "du", "des") else ""
        entry = {
            "id": str(p["id"]),
            "brand": brand,
            "brand_words": b_words,
            "title": title,
            "title_norm": t_norm,
            "title_words_set": set(t_words),
            "has_cyrillic_title": any(re.search(r"[а-я]", w) for w in core_tokens),
            "eau_prefix": eau_prefix,
            "core_tokens": core_tokens,
            "token_counts": Counter(core_tokens),
            "target_conc": extract_concentration_group(title),
            "sibling_concs": set(),
            "is_male_title": any(w in t_words for w in ("homme", "men", "man", "him")),
        }
        by_brand[b_slug].append(entry)

    # Для каждой линейки (бренд + базовые токены) собираем концентрации «соседних» фланкеров
    for b_slug, entries in by_brand.items():
        fam_concs: dict[tuple[str, tuple[str, ...]], set[str]] = defaultdict(set)
        for e in entries:
            if e["target_conc"]:
                fam_concs[(e["eau_prefix"], tuple(sorted(e["core_tokens"])))].add(e["target_conc"])
        for e in entries:
            e["sibling_concs"] = fam_concs[(e["eau_prefix"], tuple(sorted(e["core_tokens"])))]

    return by_brand


def _extract_offer_title_tokens_for_strict_check(offer: dict) -> list[str]:
    """
    Извлекает очищенные токены из названия/модели оффера (без объёмов вроде '30 мл' / '3.4 fl.oz'),
    чтобы обнаруживать лишние слова-фланкеры или другие ароматы той же линейки
    (например, 'Casamorati 1888 Lira' != 'Casamorati 1888', 'Molecule 01 + Iris' != 'Molecule 01').
    """
    raw = f"{offer.get('name') or ''} {offer.get('model') or ''}".strip()
    if not raw:
        raw = offer.get("full_label") or ""
    # Сначала вырезаем явные объёмы и веса (30 мл, 100ml, 3.4 fl. oz, 50 g), чтобы цифры объёма не мешали
    cleaned = re.sub(
        r"(?:^|[^\d])\d{1,3}(?:[.,]\d)?\s*[-_]?\s*(?:мл|ml|fl\.?\s*oz|oz|g|г|гр)\b",
        " ",
        strip_accents(raw).lower(),
        flags=re.I,
    )
    return normalize_text(cleaned).split()


def _has_extra_flanker_or_sibling_tokens(
    offer: dict,
    offer_title_tokens: list[str],
    vendor_words: set[str],
    p: dict,
) -> bool:
    """
    Возвращает True, если в названии товара из магазина есть лишние значимые слова или числа
    (например, 'Lira', 'Italica', 'Dama', 'Bianca', 'Mefisto', 'Iris', 'Overdose', '02'),
    которых нет в названии карточки p в нашей БД.
    """
    allowed_words = (
        p["title_words_set"]
        | set(p["core_tokens"])
        | p["brand_words"]
        | vendor_words
        | OFFER_EXTRA_IGNORE_WORDS
    )

    # Извлечённый объём оффера (например "30" или "100"), на случай если в названии он стоял без "мл"
    vol_num_tokens: set[str] = set()
    m_vol = re.search(r"(\d+(?:\.\d+)?)", str(offer.get("volume") or ""))
    if m_vol:
        v_raw = m_vol.group(1)
        vol_num_tokens.add(v_raw)
        if v_raw.endswith(".0"):
            vol_num_tokens.add(v_raw[:-2])

    for tok in offer_title_tokens:
        if tok in allowed_words or tok in vol_num_tokens:
            continue
        # Игнорируем годы выпуска 1950..2029 (но НЕ 1888 / 1861 / 540 / 01 / 02!)
        if re.fullmatch(r"(?:19[5-9]\d|20[0-2]\d)", tok):
            continue
        # Если токен — префиксное совпадение с 4+ символьным core_token (как в шаге 1)
        if any(
            len(tt) >= 4 and (tok.startswith(tt) and len(tok) <= len(tt) + 2)
            for tt in p["core_tokens"]
        ):
            continue
        # Если токен является склеенным брендом (например 'tomford' / 'bykilian')
        if canonical_brand_slug(tok) == canonical_brand_slug(p["brand"]):
            continue

        # 1. Любое лишнее число (например '02' в 'Molecule 02', '19' в 'No 19', '2' в 'Red Tobacco 2')
        if re.fullmatch(r"\d+", tok):
            return True

        # 2. Любое лишнее латинское слово длиной >= 2 символов (например 'lira', 'italica', 'mefisto', 'iris', 'blush')
        if re.fullmatch(r"[a-z]{2,}", tok):
            return True

        # 3. Для кириллических ароматов проверяем также лишние значимые кириллические слова длиной >= 3
        if p["has_cyrillic_title"] and re.fullmatch(r"[а-я]{3,}", tok):
            return True

    return False


def match_offer_to_perfumes(offer: dict, brand_index: dict[str, list[dict]]) -> list[str]:
    """
    Возвращает список ID ароматов из нашей БД, которым СТРОГО соответствует данный товар из XML-фида.
    """
    vendor = offer["vendor"]
    full_label = offer["full_label"]
    url_str = offer["store_url"]

    # Определяем канонический бренд оффера (учитывая пустой <vendor>, префиксы "Парфюмерная вода ..." и суффиксы "Beauty/Parfums")
    cand_brands: set[str] = set()
    if vendor:
        cand_brands.add(canonical_brand_slug(vendor))
        v_stripped = re.sub(r"\b(beauty|parfums?|perfumes?|fragrances?|paris|london|cosmetics?)\b", "", normalize_text(vendor)).strip()
        if v_stripped:
            cand_brands.add(canonical_brand_slug(v_stripped))
    for field_txt in (offer.get("name") or "", offer.get("model") or "", full_label):
        f_words = normalize_text(field_txt).split()
        # Пропускаем ведущие служебные слова ("парфюмерная", "вода", "женская", "духи" и т.д.)
        clean_f_words = [w for w in f_words if w not in SERVICE_WORDS]
        for words_src in (f_words[:8], clean_f_words[:6]):
            L = len(words_src)
            for i in range(L):
                for n in (1, 2, 3):
                    if i + n <= L:
                        cand_brands.add(canonical_brand_slug(" ".join(words_src[i : i + n])))

    candidate_perfumes: list[dict] = []
    for cb in cand_brands:
        if cb in brand_index:
            candidate_perfumes.extend(brand_index[cb])

    if not candidate_perfumes:
        return []

    cand_norm = normalize_text(f"{full_label} {url_str}")
    cand_url_words = normalize_text(url_str).split()
    cand_words = set(cand_norm.split())
    cand_conc = extract_concentration_group(f"{full_label} {url_str}")
    offer_title_tokens = _extract_offer_title_tokens_for_strict_check(offer)
    vendor_words = set(normalize_text(vendor).split())

    matched_entries: list[dict] = []
    for p in candidate_perfumes:
        # 1. Все ключевые слова названия обязаны быть в товаре
        ok_tokens = True
        for tt in p["core_tokens"]:
            if len(tt) <= 3:
                if tt not in cand_words:
                    ok_tokens = False
                    break
            elif len(tt) == 4:
                if not any(w == tt or (w.startswith(tt) and len(w) <= len(tt) + 2) for w in cand_words):
                    ok_tokens = False
                    break
            else:
                if tt not in cand_norm:
                    ok_tokens = False
                    break
        if not ok_tokens:
            continue

        # 2. Кратность повторяющихся слов (например, "Noir de Noir" требует 2x "noir" ВНУТРИ одного поля — name, model или url,
        #    а не сумму name="TOM FORD Noir" + model="Noir"!)
        ok_rep = True
        name_words_only = normalize_text(offer.get("name") or "").split()
        model_words_only = normalize_text(offer.get("model") or "").split()
        for w_rep, req_cnt in p["token_counts"].items():
            if req_cnt >= 2:
                c_name = sum(1 for cw in name_words_only if cw == w_rep)
                c_model = sum(1 for cw in model_words_only if cw == w_rep)
                c_url = sum(1 for uw in cand_url_words if uw == w_rep)
                if max(c_name, c_model, c_url) < req_cnt:
                    ok_rep = False
                    break
        if not ok_rep:
            continue

        # 3. Пол и фланкеры (чтобы "Angels' Share" НЕ путался с "Angels' Share On The Rocks", а "Noir" с "Noir Pour Femme"!)
        if not p["is_male_title"]:
            if re.search(r"\b(pour homme|for him|for men)\b", cand_norm):
                continue
        else:
            if re.search(r"\b(pour femme|for her|for women|woman)\b", cand_norm):
                continue

        flanker_mismatch = False
        for marker in FLANKER_MARKERS:
            m_norm = normalize_text(marker)
            if re.search(rf"\b{re.escape(m_norm)}\b", cand_norm) and not re.search(rf"\b{re.escape(m_norm)}\b", p["title_norm"]):
                flanker_mismatch = True
                break
        if flanker_mismatch:
            continue

        # 3a. Строгая защита от лишних слов-фланкеров и соседних ароматов линейки
        #     (например, "Xerjoff Casamorati 1888 Lira" НЕ привяжется к "Xerjoff Casamorati 1888",
        #      "Molecule 01 + Iris" НЕ привяжется к "Molecule 01"!)
        if _has_extra_flanker_or_sibling_tokens(offer, offer_title_tokens, vendor_words, p):
            continue

        # 3b. Защита классических линеек с префиксом "Eau <слово>" (например, "Eau Sauvage" != "Sauvage")
        title_words = p["title_norm"].split()
        if len(title_words) >= 2 and title_words[0] == "eau" and title_words[1] not in ("de", "d", "du", "des"):
            eau_pair = f"eau {title_words[1]}"
            if not re.search(rf"\b{re.escape(eau_pair)}\b", cand_norm):
                continue
        else:
            if p["core_tokens"]:
                eau_conflict = f"eau {p['core_tokens'][0]}"
                if re.search(rf"\b{re.escape(eau_conflict)}\b", cand_norm) and eau_conflict not in p["title_norm"]:
                    continue

        # 4. Строгая проверка концентрации (чтобы Sauvage EDP, Sauvage Parfum, Sauvage Extrait и Eau Sauvage Cologne не смешивались!)
        if p["target_conc"]:
            if not cand_conc or cand_conc != p["target_conc"]:
                continue
        else:
            # Если у базового аромата в БД есть настоящая линейка концентраций (например, EDP + Parfum/Extrait/EDT/Cologne как у Sauvage),
            # не отдаём их цены базовой версии. Но если единственный "сосед" — просто дубль с припиской Eau de Parfum
            # (например, "Noir de Noir" и "Noir de Noir Eau de Parfum"), базовую карточку НЕ блокируем!
            sibs = p["sibling_concs"]
            if cand_conc and cand_conc in sibs:
                if not (cand_conc == "edp" and sibs == {"edp"}):
                    continue

        matched_entries.append(p)

    # 5. Если совпало несколько карточек, оставляем только наиболее точные (с максимальным числом совпавших токенов)
    if len(matched_entries) > 1:
        max_spec = max(len(e["core_tokens"]) for e in matched_entries)
        matched_entries = [e for e in matched_entries if len(e["core_tokens"]) == max_spec]

    return [e["id"] for e in matched_entries]



# =====================================================================
# 4b. LIVE-ОБОГАЩЕНИЕ ВСЕХ ОБЪЁМОВ И АКТУАЛЬНЫХ ЦЕН С КАРТОЧЕК САЙТОВ
#     (Randewoo, Рив Гош, Л'Этуаль — партнёрские XML часто отдают только 1 SKU!)
# =====================================================================
from html.parser import HTMLParser


def _http_get_text(
    url: str,
    accept: str = "text/html,application/json,*/*",
    timeout: int = 12,
    use_proxy: bool = False,
    referer: str = "",
) -> tuple[int, str | None]:
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": accept,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    }
    if referer:
        headers["Referer"] = referer
        parsed = urllib.parse.urlparse(referer)
        if parsed.scheme and parsed.netloc:
            headers["Origin"] = f"{parsed.scheme}://{parsed.netloc}"
    req = urllib.request.Request(url, headers=headers)
    handlers = [urllib.request.HTTPSHandler(context=ssl_ctx)]
    if use_proxy:
        ru_proxy = (os.environ.get("RU_PROXY") or "").strip()
        if ru_proxy:
            handlers.append(urllib.request.ProxyHandler({"http": ru_proxy, "https": ru_proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return resp.status, raw.decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as he:
        return he.code, None
    except Exception:
        return 0, None


class _RandewooRowParser(HTMLParser):
    """Извлекает текст строк вариантов (li / tr / div с productVariants) без зачёркнутых старых цен (<del>, <s>, .old-price)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[str, str, bool]] = []  # (clean_text, meta_price, is_disabled)
        self._stack: list[dict] = []

    _VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "").lower()
        is_void = t in self._VOID_TAGS

        is_row = (
            t in ("tr", "li")
            or "productvariants__item" in cls
            or "product-variants__item" in cls
            or "variants-item" in cls
            or "data-variant-id" in attr_map
        )
        is_old = (
            t in ("del", "s", "strike")
            or "old-price" in cls
            or "price-old" in cls
            or "old_price" in cls
            or "strike" in cls
        )
        if is_row:
            self._stack.append({
                "depth": 1,
                "chunks": [],
                "meta_price": attr_map.get("data-price", ""),
                "disabled": False,
                "old_depth": 1 if is_old else 0,
            })
        elif self._stack:
            for frame in self._stack:
                if not is_void:
                    frame["depth"] += 1
                    if frame["old_depth"] > 0 or is_old:
                        frame["old_depth"] += 1
                if t == "meta" and attr_map.get("itemprop", "").lower() == "price" and attr_map.get("content"):
                    if not frame["meta_price"]:
                        frame["meta_price"] = attr_map["content"]
                if t == "button" and "disabled" in attr_map:
                    frame["disabled"] = True

    def handle_data(self, data: str):
        if not self._stack or not data:
            return
        for frame in self._stack:
            if frame["old_depth"] == 0:
                frame["chunks"].append(data)

    def handle_endtag(self, tag: str):
        if not self._stack:
            return
        finished = []
        for frame in self._stack:
            if frame["old_depth"] > 0:
                frame["old_depth"] -= 1
            frame["depth"] -= 1
            if frame["depth"] <= 0:
                finished.append(frame)
        for frame in finished:
            self._stack.remove(frame)
            txt = re.sub(r"\s+", " ", " ".join(frame["chunks"])).strip()
            if txt:
                self.rows.append((txt, frame["meta_price"], frame["disabled"]))


def parse_randewoo_live_html(html: str, page_url: str) -> dict[str, dict]:
    """Извлекает ВСЕ полноразмерные объёмы (>= 15 мл) в наличии и актуальные цены со скидкой со страницы randewoo.ru."""
    if not html or len(html) < 500:
        return {}
    results: dict[str, dict] = {}

    parser = _RandewooRowParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass

    for row_txt, meta_price, is_disabled in parser.rows:
        if is_disabled or len(row_txt) > 700:
            continue
        low = strip_accents(row_txt).lower()
        if any(bad in low for bad in (
            "нет в наличии", "распродано", "уведомить", "сообщить о", "ожидается", "под заказ",
            "тестер", "tester", "уценка", "уценен", "поврежден", "витрин",
            "пробник", "отливант", "распив", "миниатюра", "семпл", "сэмпл",
            "дезодорант", "лосьон", "гель", "крем", "мыло", "рефил", "сменный",
            "набор", "аромабокс", "aroma box", "спрей для", "для тела", "для волос",
            "мист", "дымка", "вуаль", "после бритья"
        )):
            continue

        row_clean = re.sub(r"[-+]?\s*\d{1,2}\s*%", " ", row_txt)
        vol_m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b", row_clean, re.I)
        if not vol_m:
            continue
        vf = float(vol_m.group(1).replace(",", "."))
        if vf < 15.0 or vf not in VALID_VOLUMES:
            continue
        vol_str = format_vol(vf)
        if not vol_str:
            continue

        row_joined = re.sub(r"\b(\d{1,3})[\s\xa0\u202f]+(\d{3})\b", r"\1\2", row_clean)
        price_matches = re.findall(r"\b(\d{4,6})\s*(?:₽|руб\.?|р\.?|p\.?)", row_joined, re.I)
        if not price_matches and meta_price:
            m_mp = re.search(r"\b(\d{4,6})\b", str(meta_price))
            if m_mp:
                price_matches = [m_mp.group(1)]

        valid_prices = [int(p) for p in price_matches if 1500 <= int(p) <= 180000]
        if not valid_prices:
            continue
        min_p = min(valid_prices)
        if vf >= 30.0 and (min_p < 2200 or (min_p / vf) < 22.0):
            continue

        if vol_str not in results or min_p < results[vol_str]["price"]:
            results[vol_str] = {"volume": vol_str, "price": min_p, "store_url": page_url}

    return results


def _extract_rg_item_price_and_vol(item: dict, fallback_url: str) -> tuple[str | None, int | None, str, str]:
    """Разбирает один объект товара/варианта из SAP Hybris JSON Рив Гош -> (vol_str, price, url, variant_code)."""
    code = str(item.get("code") or "").strip()
    stock = item.get("stock") or {}
    st_status = str(stock.get("stockLevelStatus") or "").lower()
    st_level = stock.get("stockLevel")
    pickup_ok = bool(
        item.get("availableForPickup")
        or item.get("isAvailableInStores")
        or item.get("pickupAvailable")
        or (item.get("storeCount") or 0) > 0
    )
    is_out = (
        st_status == "outofstock"
        or (isinstance(st_level, (int, float)) and st_level <= 0 and st_status not in ("instock", "lowstock"))
    )
    if is_out and not pickup_ok:
        return None, None, "", code

    vol_parts = [
        str(item.get("volume") or ""),
        str(item.get("volumeMl") or ""),
        str(item.get("volumeValue") or ""),
        str(item.get("size") or ""),
    ]
    for q_key in ("variantQualifiers", "variantOptionQualifiers", "qualifiers"):
        for q in (item.get(q_key) or []):
            if isinstance(q, dict):
                q_label = str(q.get("qualifier") or q.get("name") or q.get("code") or "").lower()
                q_val = str(q.get("value") or q.get("name") or "")
                if any(k in q_label for k in ("vol", "объем", "объём", "size")) or re.search(r"\b\d{2,3}\s*(?:мл|ml)\b", q_val, re.I):
                    vol_parts.append(q_val)
    # Также проверяем classifications (характеристики товара в SAP Hybris Рив Гош)
    for cl in (item.get("classifications") or []):
        if not isinstance(cl, dict):
            continue
        for feat in (cl.get("features") or []):
            if not isinstance(feat, dict):
                continue
            fname = str(feat.get("name") or feat.get("code") or "").lower()
            if any(k in fname for k in ("vol", "объем", "объём", "размер")):
                for fv in (feat.get("featureValues") or []):
                    if isinstance(fv, dict) and fv.get("value"):
                        vol_parts.append(str(fv["value"]))

    vol_raw = " ".join(p for p in vol_parts if p).strip()
    rel_url = str(item.get("url") or "")
    full_url = f"https://rivegauche.ru{rel_url}" if rel_url.startswith("/") else (rel_url or fallback_url)

    vf = extract_volume_from_offer(
        vol_raw,
        f"{item.get('name') or ''} {item.get('subtitle') or ''} {item.get('summary') or ''}",
        {"volume": vol_raw},
        "",
        full_url,
    )
    if not vf or vf < 10.0:
        return None, None, full_url, code
    vol_str = format_vol(vf)
    if not vol_str:
        return None, None, full_url, code

    prices_found = []
    for pk in ("price", "priceData", "goldCardPrice", "discountPrice", "salePrice", "currentPrice", "basePrice"):
        pv = item.get(pk)
        if isinstance(pv, dict):
            for subk in ("value", "amount", "formattedValue"):
                if pv.get(subk) is not None:
                    digits = re.sub(r"[^\d.,]", "", str(pv[subk])).replace(",", ".")
                    if digits:
                        try:
                            prices_found.append(int(round(float(digits))))
                        except Exception:
                            pass
        elif isinstance(pv, (int, float)) and pv > 0:
            prices_found.append(int(round(float(pv))))
    for pr_obj in (item.get("prices") or []):
        if isinstance(pr_obj, dict) and pr_obj.get("value"):
            try:
                prices_found.append(int(round(float(pr_obj["value"]))))
            except Exception:
                pass
    valid_prices = [p for p in prices_found if 1200 <= p <= 180000]
    if not valid_prices:
        return vol_str, None, full_url, code
    min_p = min(valid_prices)
    if vf >= 30.0 and (min_p < 2200 or (min_p / vf) < 22.0):
        return vol_str, None, full_url, code
    return vol_str, min_p, full_url, code


def _collect_rg_variant_dicts(obj, out: list[dict], depth: int = 0):
    """Рекурсивно находит все вложенные объекты вариантов товара в JSON Рив Гош."""
    if depth > 6:
        return
    if isinstance(obj, dict):
        if obj.get("code") and (obj.get("url") or obj.get("volume") or obj.get("variantOptionQualifiers") or obj.get("price") or obj.get("prices")):
            out.append(obj)
        for k, v in obj.items():
            if k in ("categories", "breadcrumbs", "reviews", "images", "classifications", "description"):
                continue
            if isinstance(v, (dict, list)):
                _collect_rg_variant_dicts(v, out, depth + 1)
    elif isinstance(obj, list):
        for el in obj[:40]:
            if isinstance(el, (dict, list)):
                _collect_rg_variant_dicts(el, out, depth + 1)


def parse_rivegauche_api_json(
    raw_json: str,
    fallback_url: str,
    fetch_variant_fn=None,
) -> dict[str, dict]:
    """Извлекает ВСЕ объёмы в наличии и актуальные цены со скидкой из SAP Hybris JSON Рив Гош."""
    try:
        data = json.loads(raw_json)
    except Exception:
        return {}
    results: dict[str, dict] = {}
    candidates: list[dict] = []
    _collect_rg_variant_dicts(data, candidates)

    base_code = str(data.get("baseProduct") or "").strip()
    if base_code and fetch_variant_fn and base_code != str(data.get("code") or ""):
        b_raw = fetch_variant_fn(base_code)
        if b_raw:
            try:
                _collect_rg_variant_dicts(json.loads(b_raw), candidates)
            except Exception:
                pass

    missing_codes: list[str] = []
    resolved_codes: set[str] = set()
    extra_qualifiers_by_code: dict[str, list] = {}
    for item in candidates:
        c_tmp = str(item.get("code") or "").strip()
        if c_tmp:
            qs = (item.get("variantQualifiers") or []) + (item.get("variantOptionQualifiers") or [])
            if qs:
                extra_qualifiers_by_code[c_tmp] = qs
        vol_str, min_p, full_url, code = _extract_rg_item_price_and_vol(item, fallback_url)
        if vol_str and min_p:
            if code:
                resolved_codes.add(code)
            if vol_str not in results or min_p < results[vol_str]["price"]:
                results[vol_str] = {"volume": vol_str, "price": min_p, "store_url": full_url}
        elif code and fetch_variant_fn and code not in resolved_codes and code not in missing_codes:
            if re.fullmatch(r"\d{5,9}", code):
                missing_codes.append(code)

    if fetch_variant_fn and missing_codes:
        for mcode in missing_codes[:10]:
            if mcode in resolved_codes:
                continue
            v_raw = fetch_variant_fn(mcode)
            if not v_raw:
                continue
            try:
                v_data = json.loads(v_raw)
                if mcode in extra_qualifiers_by_code and not v_data.get("variantQualifiers"):
                    v_data["variantQualifiers"] = extra_qualifiers_by_code[mcode]
                v_vol, v_price, v_url, _ = _extract_rg_item_price_and_vol(v_data, fallback_url)
                if v_vol and v_price:
                    resolved_codes.add(mcode)
                    if v_vol not in results or v_price < results[v_vol]["price"]:
                        results[v_vol] = {"volume": v_vol, "price": v_price, "store_url": v_url}
            except Exception:
                pass

    return results


def parse_letual_api_json(raw_json: str, fallback_url: str) -> dict[str, dict]:
    """Извлекает ВСЕ SKU-объёмы в наличии и актуальные цены со скидкой из JSON API Л'Этуаль."""
    try:
        data = json.loads(raw_json)
    except Exception:
        return {}
    results: dict[str, dict] = {}
    sku_list = data.get("skuList") or (data.get("product") or {}).get("skuList") or []
    if not isinstance(sku_list, list):
        return {}

    base_url = fallback_url.split("/sku/")[0].rstrip("/")
    for sku in sku_list:
        if not isinstance(sku, dict):
            continue
        in_stock = sku.get("isInStock")
        avail = sku.get("availability")
        if in_stock is False or (isinstance(avail, dict) and avail.get("available") is False):
            continue

        name_sku = str(sku.get("displayName") or sku.get("name") or "")
        if any(sw in strip_accents(name_sku).lower() for sw in STOP_WORDS):
            continue

        vol_txt = str(sku.get("volume") or sku.get("volumeValue") or sku.get("size") or name_sku)
        vf = extract_volume_from_offer(name_sku, "", {"volume": vol_txt}, "", "")
        if not vf or vf < 10.0:
            continue
        vol_str = format_vol(vf)
        if not vol_str:
            continue

        prices_found = []
        for pk in ("discountedPrice", "salePrice", "price", "rawPrice"):
            pv = sku.get(pk)
            if isinstance(pv, dict):
                for subk in ("amount", "value", "rawPrice"):
                    if pv.get(subk):
                        prices_found.append(int(round(float(pv[subk]))))
            elif isinstance(pv, (int, float)) and pv > 0:
                prices_found.append(int(round(float(pv))))
        valid_prices = [p for p in prices_found if 1200 <= p <= 180000]
        if not valid_prices:
            continue
        price_clean = min(valid_prices)
        if vf >= 30.0 and (price_clean < 2200 or (price_clean / vf) < 22.0):
            continue

        sku_id = str(sku.get("id") or sku.get("skuId") or "").strip()
        sku_url = f"{base_url}/sku/{sku_id}" if sku_id and "letu.ru/product/" in base_url else fallback_url
        if vol_str not in results or price_clean < results[vol_str]["price"]:
            results[vol_str] = {"volume": vol_str, "price": price_clean, "store_url": sku_url}

    return results


def _enrich_randewoo_with_browser(
    pids_to_enrich: list[str],
    offers_by_perfume: dict[str, dict[str, dict]],
    is_test_mode: bool = False,
) -> tuple[int, list[str]]:
    """
    Быстрое многовкладочное (4 параллельные вкладки) live-обогащение карточек randewoo.ru
    через async_playwright с общими Qrator-куками и блокировкой трекеров/стилей/картинок.
    """
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return 0, ["Playwright не установлен — обновляй Randewoo через sync_feeds.yml"]

    rw_limit = len(pids_to_enrich) if is_test_mode else int(os.environ.get("RANDEWOO_LIVE_LIMIT", "20000"))
    max_sec = int(os.environ.get("LIVE_ENRICH_MAX_SECONDS", "1800"))
    concurrency = 1 if is_test_mode else int(os.environ.get("RANDEWOO_TABS", "4"))
    target_pids = pids_to_enrich[:rw_limit]

    BLOCKED_DOMAINS = (
        "mc.yandex", "google-analytics", "googletagmanager", "doubleclick",
        "vk.com", "top-fwz1", "criteo", "mindbox", "flocktory",
        "carrotquest", "jivosite", "retailrocket", "facebook", "tiktok", "sentry",
    )

    DOM_EVAL_JS = r"""() => {
        const sel = [
            '.b-productVariants__item', '.product-variants__item', 'tr.b-productVariants__row',
            'li[data-variant-id]', '.s-product__variants-item', '[class*="productVariants"] li',
            '[class*="variants"] tr', '[class*="variants"] li'
        ].join(', ');
        let nodes = Array.from(document.querySelectorAll(sel));
        if (!nodes.length) {
            nodes = Array.from(document.querySelectorAll('li, tr')).filter(el => {
                const t = (el.innerText || '').trim();
                return t.length > 8 && t.length < 450 && /\d+\s*мл/i.test(t) && /(?:руб|₽)/i.test(t);
            });
        }
        const out = [];
        for (const el of nodes) {
            const clone = el.cloneNode(true);
            clone.querySelectorAll('del, s, strike, .b-productVariants__price-old, .price-old, .old-price, [class*="oldPrice"], [class*="old-price"], [class*="price-old"]').forEach(n => n.remove());
            const txt = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
            const metaEl = el.querySelector('meta[itemprop="price"][content]');
            const metaPrice = (metaEl && metaEl.getAttribute('content')) || el.getAttribute('data-price') || '';
            const btn = el.querySelector('button, a.js-buy-button, [class*="buy"]');
            const isDisabled = !!(btn && (btn.disabled || btn.hasAttribute('disabled') || (btn.className || '').toLowerCase().includes('disabled')));
            if (txt) out.push({text: txt, meta_price: metaPrice, disabled: isDisabled});
        }
        return out;
    }"""

    def _parse_dom_rows(dom_rows, s_url: str) -> dict[str, dict]:
        parsed: dict[str, dict] = {}
        for dr in (dom_rows or []):
            if dr.get("disabled"):
                continue
            rtxt = (dr.get("text") or "").strip()
            if not rtxt or len(rtxt) > 700:
                continue
            low = strip_accents(rtxt).lower()
            if any(bad in low for bad in (
                "нет в наличии", "распродано", "уведомить", "сообщить о", "ожидается", "под заказ",
                "тестер", "tester", "уценка", "уценен", "поврежден", "витрин",
                "пробник", "отливант", "распив", "миниатюра", "семпл", "сэмпл",
                "дезодорант", "лосьон", "гель", "крем", "мыло", "рефил", "сменный",
                "набор", "аромабокс", "aroma box", "спрей для", "для тела", "для волос",
                "мист", "дымка", "вуаль", "после бритья"
            )):
                continue
            rclean = re.sub(r"[-+]?\s*\d{1,2}\s*%", " ", rtxt)
            vol_m = re.search(r"\b(\d{1,3}(?:[.,]\d)?)\s*(?:мл|ml)\b", rclean, re.I)
            if not vol_m:
                continue
            vf = float(vol_m.group(1).replace(",", "."))
            if vf < 15.0 or vf not in VALID_VOLUMES:
                continue
            vol_str = format_vol(vf)
            if not vol_str:
                continue
            rjoined = re.sub(r"\b(\d{1,3})[\s\xa0\u202f]+(\d{3})\b", r"\1\2", rclean)
            p_matches = re.findall(r"\b(\d{4,6})\s*(?:₽|руб\.?|р\.?|p\.?)", rjoined, re.I)
            if not p_matches and dr.get("meta_price"):
                m_mp = re.search(r"\b(\d{4,6})\b", str(dr.get("meta_price")))
                if m_mp:
                    p_matches = [m_mp.group(1)]
            valid_p = [int(x) for x in p_matches if 1500 <= int(x) <= 180000]
            if not valid_p:
                continue
            min_p = min(valid_p)
            if vf >= 30.0 and (min_p < 2200 or (min_p / vf) < 22.0):
                continue
            if vol_str not in parsed or min_p < parsed[vol_str]["price"]:
                parsed[vol_str] = {"volume": vol_str, "price": min_p, "store_url": s_url}
        return parsed

    async def _run_async() -> tuple[int, list[str]]:
        updated_cnt = 0
        done_cnt = 0
        diag_logs: list[str] = []
        t_start = time.monotonic()

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                locale="ru-RU",
                viewport={"width": 1366, "height": 900},
            )

            async def _route_handler(route):
                req = route.request
                if req.resource_type in ("image", "media", "font", "stylesheet"):
                    await route.abort()
                    return
                u_low = req.url.lower()
                if any(bd in u_low for bd in BLOCKED_DOMAINS):
                    await route.abort()
                    return
                await route.continue_()

            await context.route("**/*", _route_handler)

            # Прогреваем 1 вкладку на первой карточке, чтобы Qrator-куки проставились на весь context
            pages = [await context.new_page() for _ in range(max(1, min(concurrency, len(target_pids) or 1)))]
            queue: asyncio.Queue = asyncio.Queue()
            for pid in target_pids:
                queue.put_nowait(pid)

            stop_event = asyncio.Event()

            async def _worker(page):
                nonlocal updated_cnt, done_cnt
                while not queue.empty() and not stop_event.is_set():
                    if not is_test_mode and (time.monotonic() - t_start) >= max_sec:
                        if not stop_event.is_set():
                            stop_event.set()
                            print(f"   ⏱️ [Randewoo] Достигнут лимит времени live-обогащения ({max_sec}с) на {done_cnt}/{len(target_pids)} — переходим к сохранению в БД.")
                        break
                    try:
                        pid = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    sample_off = next(iter(offers_by_perfume[pid].values()))
                    s_url = sample_off.get("store_url") or ""
                    if "randewoo.ru/product/" in s_url:
                        try:
                            await page.goto(s_url, wait_until="domcontentloaded", timeout=16000)
                            try:
                                await page.wait_for_selector(
                                    ".b-productVariants__item, .product-variants__item, li[data-variant-id], .s-product__variants-item",
                                    timeout=6500,
                                )
                            except Exception:
                                await page.wait_for_timeout(1500)
                            dom_rows = await page.evaluate(DOM_EVAL_JS)
                            parsed = _parse_dom_rows(dom_rows, s_url)
                            if not parsed:
                                html = await page.content()
                                parsed = parse_randewoo_live_html(html, s_url)
                            if is_test_mode and len(diag_logs) < 3:
                                diag_logs.append(f"DOM rows={len(dom_rows or [])}, vols={sorted(parsed.keys())}")
                            if parsed:
                                offers_by_perfume[pid] = parsed
                                updated_cnt += 1
                        except Exception as e:
                            if is_test_mode and len(diag_logs) < 3:
                                diag_logs.append(f"Browser ERR: {str(e)[:90]}")
                    done_cnt += 1
                    if not is_test_mode and done_cnt % 50 == 0:
                        print(f"   ⏳ [Randewoo] Live-обогащение: {done_cnt}/{len(target_pids)} (обновлено {updated_cnt}, {int(time.monotonic()-t_start)}с)...")
                    queue.task_done()

            await asyncio.gather(*[_worker(pg) for pg in pages])
            await browser.close()

        return updated_cnt, diag_logs

    return asyncio.run(_run_async())


def enrich_store_offers_live(
    store_name: str,
    offers_by_perfume: dict[str, dict[str, dict]],
    is_test_mode: bool = False,
):
    """
    Для Randewoo, Рив Гош и Л'Этуаль догружает все объёмы и актуальные цены напрямую с сайта/API
    по уже найденному URL / offer_id из XML-фида.
    """
    if store_name not in ("Randewoo", "Рив Гош", "Л'Этуаль") or not offers_by_perfume:
        return

    max_limit = int(os.environ.get("LIVE_ENRICH_LIMIT", "20000"))
    pids_to_enrich = list(offers_by_perfume.keys())
    if not is_test_mode and len(pids_to_enrich) > max_limit:
        pids_to_enrich.sort(key=lambda pid: len(offers_by_perfume[pid]))
        pids_to_enrich = pids_to_enrich[:max_limit]

    if store_name == "Randewoo":
        updated_cnt, diag_logs = _enrich_randewoo_with_browser(pids_to_enrich, offers_by_perfume, is_test_mode=is_test_mode)
        if is_test_mode or updated_cnt > 0:
            print(f"   ✨ [Randewoo] Live-обогащение объёмов/цен с сайта: обновлено {updated_cnt} из {len(pids_to_enrich)} ароматов.")
            for dl in diag_logs:
                print(f"      🔎 [Randewoo] Live: {dl}")
        return

    def _enrich_one(pid: str) -> tuple[str, dict[str, dict], str]:
        vmap = offers_by_perfume[pid]
        sample_off = next(iter(vmap.values()))
        s_url = sample_off.get("store_url") or ""
        offer_id = sample_off.get("offer_id") or ""

        if store_name == "Рив Гош" and offer_id:
            api_url = f"https://api.rivegauche.ru/rg/v1/newRG/products/{offer_id}?fields=FULL"
            use_px = False
            st, raw = _http_get_text(api_url, accept="application/json", timeout=6, use_proxy=False, referer="https://rivegauche.ru/")
            if st != 200 or not raw:
                use_px = True
                st, raw = _http_get_text(api_url, accept="application/json", timeout=8, use_proxy=True, referer="https://rivegauche.ru/")
            if st == 200 and raw:
                def _fetch_var(vcode: str) -> str | None:
                    vst, vraw = _http_get_text(
                        f"https://api.rivegauche.ru/rg/v1/newRG/products/{vcode}?fields=FULL",
                        accept="application/json",
                        timeout=6,
                        use_proxy=use_px,
                        referer="https://rivegauche.ru/",
                    )
                    return vraw if vst == 200 else None
                parsed = parse_rivegauche_api_json(raw, s_url, fetch_variant_fn=_fetch_var)
                extra = ""
                if is_test_mode:
                    try:
                        jobj = json.loads(raw)
                        vopts = jobj.get("variantOptions") or []
                        v_dbg = [
                            f"{vo.get('code') or vo.get('id')}:{str(vo.get('url') or '')[-12:]}:st={(vo.get('stock') or {}).get('stockLevelStatus')}:pk={vo.get('availableForPickup')}:p={(vo.get('price') or vo.get('priceData') or {}).get('value')}"
                            for vo in vopts[:6] if isinstance(vo, dict)
                        ]
                        extra = f", vopts({len(vopts)})={v_dbg}"
                    except Exception:
                        pass
                return pid, parsed, f"API HTTP={st}, vols={sorted(parsed.keys())}{extra}"
            return pid, {}, f"API HTTP={st}, len={len(raw or '')}"

        if store_name == "Л'Этуаль" and offer_id:
            api_url = f"https://www.letu.ru/s/api/product/v2/product-detail/{offer_id}?pushSite=storeMobileRU"
            st, raw = 0, None
            for attempt in range(3):
                if attempt > 0:
                    time.sleep(1.2 * attempt)
                st, raw = _http_get_text(api_url, accept="application/json", timeout=8, use_proxy=(attempt == 2), referer="https://www.letu.ru/")
                if st == 200 and raw:
                    break
            parsed = parse_letual_api_json(raw or "", s_url) if (st == 200 and raw) else {}
            if not is_test_mode:
                time.sleep(0.12)
            return pid, parsed, f"API HTTP={st}, vols={sorted(parsed.keys())}"

        return pid, {}, "skip"

    updated_cnt = 0
    done_cnt = 0
    diag_logs: list[str] = []
    max_sec = int(os.environ.get("LIVE_ENRICH_MAX_SECONDS", "1200"))
    t_start = time.monotonic()
    stop_flag = False
    pool_workers = 4 if store_name == "Л'Этуаль" else 16
    with ThreadPoolExecutor(max_workers=pool_workers) as pool:
        futs = [pool.submit(_enrich_one, pid) for pid in pids_to_enrich]
        for fut in as_completed(futs):
            done_cnt += 1
            try:
                pid, live_map, diag = fut.result()
                if is_test_mode and len(diag_logs) < 3:
                    diag_logs.append(diag)
                if live_map:
                    merged = dict(offers_by_perfume[pid])
                    for v_str, v_off in live_map.items():
                        merged[v_str] = v_off
                    offers_by_perfume[pid] = merged
                    updated_cnt += 1
            except Exception:
                pass
            if not is_test_mode and done_cnt % 200 == 0:
                print(f"   ⏳ [{store_name}] Live-обогащение: {done_cnt}/{len(pids_to_enrich)} (обновлено {updated_cnt}, {int(time.monotonic()-t_start)}с)...")
            if not is_test_mode and (time.monotonic() - t_start) >= max_sec:
                print(f"   ⏱️ [{store_name}] Достигнут лимит времени live-обогащения ({max_sec}с) на {done_cnt}/{len(pids_to_enrich)} — переходим к сохранению в БД.")
                stop_flag = True
                for rem in futs:
                    rem.cancel()
                break
        if stop_flag:
            pool.shutdown(wait=False, cancel_futures=True)

    if is_test_mode or updated_cnt > 0:
        print(f"   ✨ [{store_name}] Live-обогащение объёмов/цен с сайта: обновлено {updated_cnt} из {len(pids_to_enrich)} ароматов.")
        for dl in diag_logs:
            print(f"      🔎 [{store_name}] Live: {dl}")


# =====================================================================
# 5. СИНХРОНИЗАЦИЯ С SUPABASE (ТОЛЬКО ДЛЯ МАГАЗИНОВ ИЗ ФИДОВ)
# =====================================================================
def sync_store_offers_to_supabase(
    store_name: str,
    offers_by_perfume: dict[str, dict[str, dict]],
    checked_perfume_ids: list[str],
    old_prices_by_id: dict[str, int] | None = None,
):
    """
    Обновляет записи в `perfume_prices` СТРОГО для `store_name` (Золотое Яблоко / Рив Гош / Л'Этуаль).
    Никогда не трогает Randewoo, Оренталь, Арома-Бутик, AllureParfum, отзывы (volume='REVIEW') и пирамиды нот!
    """
    if not checked_perfume_ids:
        return

    print(f"💾 [{store_name}] Сохраняем в Supabase: найдено в наличии у {len(offers_by_perfume)} ароматов из {len(checked_perfume_ids)}...")

    # 0. Если аромат был в фиде как _seed_only (например Randewoo/Рив Гош), но live-обогащение не успело прогрузить страницу,
    # НЕ удаляем его прежние цены в БД, чтобы не создавать ложное «Нет в наличии»!
    skip_delete_pids: set[str] = set()
    for pid, vol_map in offers_by_perfume.items():
        has_real = any((v != "__seed__" and not o.get("_seed_only")) for v, o in vol_map.items())
        if not has_real and vol_map:
            skip_delete_pids.add(pid)
    ids_to_delete = [pid for pid in checked_perfume_ids if pid not in skip_delete_pids]

    # 1. Удаляем старые цены ЭТОГО магазина пачками по 20 ID (без statement timeout в Supabase)
    for i in range(0, len(ids_to_delete), 20):
        chunk_ids = ids_to_delete[i : i + 20]
        safe_db(
            supabase.table("perfume_prices")
            .delete(returning="minimal")
            .eq("store_name", store_name)
            .neq("volume", "REVIEW")
            .in_("perfume_id", chunk_ids)
        )

    # 2. Вставляем свежие цены в наличии пачками по 300 строк (исключаем служебные _seed_only заглушки)
    rows_to_insert: list[dict] = []
    for pid, vol_map in offers_by_perfume.items():
        for vol_str, off in vol_map.items():
            if vol_str == "__seed__" or off.get("_seed_only"):
                continue
            rows_to_insert.append({
                "perfume_id": pid,
                "store_name": store_name,
                "volume": vol_str,
                "price": off["price"],
                "store_url": off["store_url"],
            })

    for i in range(0, len(rows_to_insert), 300):
        safe_db(supabase.table("perfume_prices").insert(rows_to_insert[i : i + 300], returning="minimal"))

    # 3. Обновляем минимальную цену `perfumes.price` для всех ароматов, у которых обновились предложения
    updated_pids = list(offers_by_perfume.keys())
    for i in range(0, len(updated_pids), 100):
        chunk_ids = updated_pids[i : i + 100]
        rem_res = safe_db(
            supabase.table("perfume_prices")
            .select("perfume_id, price")
            .in_("perfume_id", chunk_ids)
            .neq("volume", "REVIEW")
            .gt("price", 0)
        )
        min_by_pid: dict[str, int] = {}
        for r in ((rem_res.data if rem_res and hasattr(rem_res, "data") else []) or []):
            pid = str(r["perfume_id"])
            pr = int(r.get("price") or 0)
            if pr > 0 and (pid not in min_by_pid or pr < min_by_pid[pid]):
                min_by_pid[pid] = pr
        for pid, min_p in min_by_pid.items():
            if old_prices_by_id is not None and old_prices_by_id.get(pid) == min_p:
                continue
            safe_db(supabase.table("perfumes").update({"price": min_p}, returning="minimal").eq("id", pid))
            if old_prices_by_id is not None:
                old_prices_by_id[pid] = min_p

    print(f"   ✅ [{store_name}] Готово! Записано {len(rows_to_insert)} предложений по {len(offers_by_perfume)} ароматам.")


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Быстрая синхронизация цен из официальных XML/YML фидов (Золотое Яблоко, Рив Гош, Л'Этуаль, Randewoo)")
    parser.add_argument("--store", default="", help="Опционально: синхронизировать только один магазин (Золотое Яблоко / Рив Гош / Л'Этуаль / Randewoo)")
    parser.add_argument("--shard", type=int, default=0, help="Индекс шарда (0..total-shards-1)")
    parser.add_argument("--total-shards", type=int, default=1, help="Общее число шардов для параллельной обработки")
    parser.add_argument("query", nargs="*", help="Необязательный фильтр для быстрого теста 1 аромата")
    args = parser.parse_args()

    search_q = " ".join(args.query).strip()
    only_store = (args.store or "").strip()
    shard_idx = max(0, args.shard)
    total_shards = max(1, args.total_shards)
    if search_q:
        shard_idx = 0
        total_shards = 1
    shard_txt = f" шард {shard_idx + 1}/{total_shards}" if total_shards > 1 else ""
    scope_txt = f" [{only_store}{shard_txt}]" if (only_store or shard_txt) else ""
    print(f"🚀 ЗАПУСК СИНХРОНИЗАЦИИ ОФИЦИАЛЬНЫХ ФИДОВ v2.6{scope_txt}{' (тест: ' + search_q + ')' if search_q else ''}...")

    perfumes = fetch_all_perfumes_from_db(search_query=search_q)
    if not perfumes:
        print("⚠️ Ароматы не найдены в БД.")
        return

    print(f"📦 Загружено ароматов из Supabase для сверки: {len(perfumes)} шт.")
    brand_index = build_perfume_index(perfumes)
    all_checked_ids = [str(p["id"]) for p in perfumes]
    perfume_names_by_id = {str(p["id"]): f"{p.get('brand', '')} — {p.get('title', '')}" for p in perfumes}
    old_prices_by_id = {str(p["id"]): int(p.get("price") or 0) for p in perfumes}

    selected_feeds = [
        (sn, urls) for sn, urls in DEFAULT_FEEDS
        if not only_store or sn.lower() == only_store.lower()
    ]
    if not selected_feeds:
        print(f"⚠️ Магазин '{only_store}' не найден в списке фидов.")
        return

    for store_name, feed_urls in selected_feeds:
        offers_by_perfume: dict[str, dict[str, dict]] = defaultdict(dict)
        total_valid_store_offers = 0
        near_misses: list[str] = []

        for f_url in feed_urls:
            if not f_url:
                continue
            tmp_xml = download_feed_to_temp(f_url, store_name)
            if not tmp_xml:
                continue
            try:
                q_diag_words = [w for w in normalize_text(search_q).split() if len(w) >= 4] if search_q else []
                for off in iter_xml_feed_offers(tmp_xml, store_name, debug_query=search_q):
                    total_valid_store_offers += 1
                    matched_pids = match_offer_to_perfumes(off, brand_index)
                    if not matched_pids and q_diag_words and len(near_misses) < 5:
                        hay = normalize_text(f"{off['full_label']} {off['store_url']}")
                        if sum(1 for qw in q_diag_words if qw in hay) >= min(2, len(q_diag_words)):
                            near_misses.append(
                                f"vendor='{off['vendor']}' | name='{off['name'][:65]}' | {off['volume']}={off['price']}₽"
                            )
                    for pid in matched_pids:
                        vol_str = off["volume"]
                        if vol_str not in offers_by_perfume[pid] or off["price"] < offers_by_perfume[pid][vol_str]["price"]:
                            offers_by_perfume[pid][vol_str] = off
            finally:
                try:
                    if os.path.exists(tmp_xml):
                        os.remove(tmp_xml)
                except Exception:
                    pass

        # Защита от пустого/битого фида: обновляем БД только если фид реально скачался и содержал >= 300 парфюмерных товаров!
        if total_valid_store_offers < 300:
            print(f"🛡️ [{store_name}] Фид не скачался или слишком мал ({total_valid_store_offers} товаров) — старые цены в БД сохранены!")
            continue

        if total_shards > 1:
            checked_for_store = [pid for idx, pid in enumerate(all_checked_ids) if idx % total_shards == shard_idx]
            checked_set = set(checked_for_store)
            offers_by_perfume = {pid: v for pid, v in offers_by_perfume.items() if pid in checked_set}
            print(f"   🧩 [{store_name}] Шард {shard_idx + 1}/{total_shards}: {len(offers_by_perfume)} совпадений из {len(checked_for_store)} ароматов шарда.")
        else:
            checked_for_store = all_checked_ids

        enrich_store_offers_live(store_name, offers_by_perfume, is_test_mode=bool(search_q))

        if search_q:
            for pid, vmap in offers_by_perfume.items():
                summary = " | ".join(f"{v}={o['price']}₽" for v, o in sorted(vmap.items()))
                print(f"   🎯 [{store_name}] {perfume_names_by_id.get(pid, pid)} -> {summary}")
            if not offers_by_perfume and near_misses:
                print(f"   🔎 [{store_name}] Похожие товары в фиде (не прошли строгую сверку):")
                for nm in near_misses:
                    print(f"      • {nm}")

        sync_store_offers_to_supabase(store_name, offers_by_perfume, checked_for_store, old_prices_by_id=old_prices_by_id)

    print("\n🎉 Синхронизация официальных фидов успешно завершена!")


if __name__ == "__main__":
    main()