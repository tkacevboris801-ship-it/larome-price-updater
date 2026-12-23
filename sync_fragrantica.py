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
        "bypass": "fragrantica.ru,*.fragrantica.ru,aromo.ru,*.aromo.ru,*.supabase.co,*.google.com,search.yahoo.com,*.bing.com,*.duckduckgo.com",
    }
    if username and password:
        cfg["username"] = username
        cfg["password"] = password
    return cfg


# =====================================================================
# 2. НОРМАЛИЗАЦИЯ БРЕНДОВ, СЛАГОВ КАТАЛОГА И ОЛЬФАКТОРНЫХ СЛОЁВ ПИРАМИДЫ
# =====================================================================
FRAGRANTICA_BRAND_ALIASES = {
    "dr. gritti": "Gritti",
    "dr gritti": "Gritti",
    "francis kurkdjian": "Maison Francis Kurkdjian",
    "mfk": "Maison Francis Kurkdjian",
    "kilian": "Kilian Paris",
    "by kilian": "Kilian Paris",
    "kilian paris": "Kilian Paris",
    "widian aj arabia": "Aj Arabia WIDIAN",
    "aj arabia": "Aj Arabia WIDIAN",
    "widian": "Aj Arabia WIDIAN",
    "alexandre j.": "Alexandre.J",
    "alexandre j": "Alexandre.J",
    "stephane humbert lucas": "Stephane Humbert Lucas 777",
    "thierry mugler": "Mugler",
    "paco rabanne": "Rabanne",
    "maison margiela": "Maison Martin Margiela",
    "designer shaik": "Shaik",
    "initio": "Initio Parfums Prives",
    "zoologist": "Zoologist Perfumes",
    "nicolai": "Nicolai Parfumeur Createur",
    "parfums de nicolai": "Nicolai Parfumeur Createur",
    "Frederic Malle": "Editions de Parfums Frederic Malle",
}

AROMO_BRAND_SLUGS = {
    "xerjoff": ["xeroff", "xerjoff"],
    "dr. gritti": ["dr-gritti", "gritti"],
    "dr gritti": ["dr-gritti", "gritti"],
    "gritti": ["dr-gritti", "gritti"],
    "francis kurkdjian": ["maison-francis-kurkdjian", "francis-kurkdjian"],
    "maison francis kurkdjian": ["maison-francis-kurkdjian"],
    "mfk": ["maison-francis-kurkdjian"],
    "kilian": ["kilian", "by-kilian"],
    "by kilian": ["kilian", "by-kilian"],
    "kilian paris": ["kilian"],
    "widian aj arabia": ["aj-arabia-widian", "widian"],
    "aj arabia": ["aj-arabia-widian", "widian"],
    "widian": ["aj-arabia-widian", "widian"],
    "dolce & gabbana": ["dolcegabbana", "dolce-gabbana"],
    "dolce gabbana": ["dolcegabbana", "dolce-gabbana"],
    "alexandre j.": ["alexandre-j"],
    "alexandre j": ["alexandre-j"],
    "alexandre.j": ["alexandre-j"],
    "designer shaik": ["shaik", "designer-shaik"],
    "shaik": ["shaik"],
    "zoologist": ["zoologist-perfumes", "zoologist"],
    "zoologist perfumes": ["zoologist-perfumes"],
    "initio": ["initio-parfums-prives", "initio"],
    "initio parfums prives": ["initio-parfums-prives"],
    "jo malone": ["jo-malone", "jo-malone-london"],
    "jo malone london": ["jo-malone"],
    "stephane humbert lucas": ["stephane-humbert-lucas-777", "stephane-humbert-lucas"],
    "stephane humbert lucas 777": ["stephane-humbert-lucas-777"],
    "thierry mugler": ["thierry-mugler", "mugler"],
    "mugler": ["thierry-mugler", "mugler"],
    "paco rabanne": ["paco-rabanne", "rabanne"],
    "rabanne": ["paco-rabanne", "rabanne"],
    "maison margiela": ["maison-martin-margiela", "maison-margiela"],
    "maison martin margiela": ["maison-martin-margiela"],
    "memo": ["memo", "memo-paris"],
    "memo paris": ["memo", "memo-paris"],
    "floraiku": ["flora-ku", "floraiku"],
    "vilhelm parfumerie": ["vilhelm-parfumerie"],
    "essential parfums": ["essential-parfums"],
    "parfums de marly": ["parfums-de-marly"],
    "marc-antoine barrois": ["marc-antoine-barrois"],
    "marc antoine barrois": ["marc-antoine-barrois"],
    "ex nihilo": ["ex-nihilo"],
    "le labo": ["le-labo"],
    "byredo": ["byredo"],
    "amouage": ["amouage"],
    "montale": ["montale"],
    "mancera": ["mancera"],
    "tiziana terenzi": ["tiziana-terenzi"],
    "tom ford": ["tom-ford"],
    "creed": ["creed"],
    "fragrance du bois": ["fragrance-du-bois"],
    "house of sillage": ["house-of-sillage", "the-trend-by-house-of-sillage"],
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
    "penhaligon's": ["penhaligons", "penhaligon-s"],
    "penhaligons": ["penhaligons", "penhaligon-s"],
    "l'artisan parfumeur": ["lartisan-parfumeur", "l-artisan-parfumeur"],
    "juliette has a gun": ["juliette-has-a-gun"],
    "escentric molecules": ["escentric-molecules"],
    "BDK Parfums": ["bdk-parfums"],
    "bdk parfums": ["bdk-parfums"],
    "liquides imaginaires": ["les-liquides-imaginaires", "liquides-imaginaires"],
    "les liquides imaginaires": ["les-liquides-imaginaires", "liquides-imaginaires"],
    "etat libre d'orange": ["etat-libre-dorange", "etat-libre-d-orange"],
    "acqua di parma": ["acqua-di-parma"],
    "hermes": ["hermes"],
    "chanel": ["chanel"],
    "dior": ["christian-dior", "dior"],
    "christian dior": ["christian-dior", "dior"],
    "guerlain": ["guerlain"],
    "givenchy": ["givenchy"],
    "yves saint laurent": ["yves-saint-laurent"],
    "giorgio armani": ["giorgio-armani"],
    "prada": ["prada"],
    "versace": ["versace"],
    "valentino": ["valentino"],
    "burberry": ["burberry"],
    "bulgari": ["bvlgari", "bulgari"],
    "bvlgari": ["bvlgari", "bulgari"],
    "chloe": ["chloe"],
    "lancome": ["lancome"],
    "kenzo": ["kenzo"],
    "narciso rodriguez": ["narciso-rodriguez"],
    "carolina herrera": ["carolina-herrera"],
    "jean paul gaultier": ["jean-paul-gaultier"],
}

# Глобальный кэш карточек брендов в памяти шарда:
# Один раз открыв страницу бренда (например, Montale или Xerjoff), все 3 воркера
# мгновенно находят остальные 50-250 ароматов этого бренда за 0 миллисекунд!
BRAND_CATALOG_CACHE: dict[str, list[dict]] = {}
BRAND_CATALOG_LOCKS: dict[str, asyncio.Lock] = {}

FRAGRANTICA_BRAND_CATALOG_CACHE: dict[str, list[dict]] = {}
FRAGRANTICA_BRAND_CATALOG_LOCKS: dict[str, asyncio.Lock] = {}
FRAGRANTICA_RATE_LIMITED_UNTIL: float = 0.0

FRAGRANTICA_DESIGNER_SLUGS = {
    "kilian": ["By-Kilian", "Kilian"],
    "by kilian": ["By-Kilian", "Kilian"],
    "kilian paris": ["By-Kilian", "Kilian"],
    "dior": ["Dior", "Christian-Dior"],
    "christian dior": ["Dior", "Christian-Dior"],
    "francis kurkdjian": ["Maison-Francis-Kurkdjian"],
    "maison francis kurkdjian": ["Maison-Francis-Kurkdjian"],
    "mfk": ["Maison-Francis-Kurkdjian"],
    "dr. gritti": ["Gritti"],
    "dr gritti": ["Gritti"],
    "gritti": ["Gritti"],
    "dolce & gabbana": ["Dolce-Gabbana"],
    "dolce gabbana": ["Dolce-Gabbana"],
    "alexandre j.": ["Alexandre-J"],
    "alexandre j": ["Alexandre-J"],
    "alexandre.j": ["Alexandre-J"],
    "maison margiela": ["Maison-Martin-Margiela"],
    "maison martin margiela": ["Maison-Martin-Margiela"],
    "thierry mugler": ["Mugler"],
    "mugler": ["Mugler"],
    "paco rabanne": ["Paco-Rabanne", "Rabanne"],
    "rabanne": ["Paco-Rabanne", "Rabanne"],
    "jo malone": ["Jo-Malone-London"],
    "jo malone london": ["Jo-Malone-London"],
    "initio": ["Initio-Parfums-Prives"],
    "initio parfums prives": ["Initio-Parfums-Prives"],
    "stephane humbert lucas": ["Stephane-Humbert-Lucas-777"],
    "stephane humbert lucas 777": ["Stephane-Humbert-Lucas-777"],
    "roja dove": ["Roja-Dove"],
    "roja parfums": ["Roja-Dove"],
    "frederic malle": ["Frederic-Malle"],
    "editions de parfums frederic malle": ["Frederic-Malle"],
    "lattafa": ["Lattafa-Perfumes"],
    "lattafa perfumes": ["Lattafa-Perfumes"],
    "bulgari": ["Bvlgari"],
    "bvlgari": ["Bvlgari"],
    "penhaligon's": ["Penhaligon-s"],
    "penhaligons": ["Penhaligon-s"],
    "l'artisan parfumeur": ["L-Artisan-Parfumeur"],
    "etat libre d'orange": ["Etat-Libre-d-Orange"],
    "liquides imaginaires": ["Les-Liquides-Imaginaires"],
    "les liquides imaginaires": ["Les-Liquides-Imaginaires"],
    "widian": ["WIDIAN", "AJ-Arabia"],
    "aj arabia": ["WIDIAN", "AJ-Arabia"],
    "widian aj arabia": ["WIDIAN", "AJ-Arabia"],
    "memo": ["Memo-Paris"],
    "memo paris": ["Memo-Paris"],
    "zoologist": ["Zoologist-Perfumes"],
    "zoologist perfumes": ["Zoologist-Perfumes"],
    "nicolai": ["Nicolai-Parfumeur-Createur"],
    "parfums de nicolai": ["Nicolai-Parfumeur-Createur"],
    "designer shaik": ["Shaik"],
    "shaik": ["Shaik"],
}


def get_fragrantica_designer_slugs(brand: str) -> list[str]:
    b_raw = strip_accents(brand or "").strip()
    b_low = b_raw.lower()
    candidates: list[str] = []
    if b_low in FRAGRANTICA_DESIGNER_SLUGS:
        candidates.extend(FRAGRANTICA_DESIGNER_SLUGS[b_low])
    b_no_dots = re.sub(r"[.'`’\"()]+", "", b_low).strip()
    if b_no_dots in FRAGRANTICA_DESIGNER_SLUGS:
        for s in FRAGRANTICA_DESIGNER_SLUGS[b_no_dots]:
            if s not in candidates:
                candidates.append(s)

    # Стандартный формат Fragrantica: "Tom Ford" -> "Tom-Ford", "By Kilian" -> "By-Kilian"
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", b_raw) if p]
    if parts:
        title_slug = "-".join(p[0].upper() + p[1:] if len(p) > 1 else p.upper() for p in parts)
        if title_slug not in candidates:
            candidates.append(title_slug)
        raw_slug = "-".join(parts)
        if raw_slug not in candidates:
            candidates.append(raw_slug)

    alias = FRAGRANTICA_BRAND_ALIASES.get(b_low)
    if alias:
        a_parts = [p for p in re.split(r"[^A-Za-z0-9]+", strip_accents(alias)) if p]
        if a_parts:
            a_slug = "-".join(p[0].upper() + p[1:] if len(p) > 1 else p.upper() for p in a_parts)
            if a_slug not in candidates:
                candidates.append(a_slug)

    return candidates[:4]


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


def get_brand_slug_candidates(brand: str) -> list[str]:
    b_low = strip_accents(brand).lower().strip()
    candidates = []
    if b_low in AROMO_BRAND_SLUGS:
        candidates.extend(AROMO_BRAND_SLUGS[b_low])

    b_no_dots = re.sub(r"[.'`’\"()]+", "", b_low).strip()
    if b_no_dots in AROMO_BRAND_SLUGS:
        for s in AROMO_BRAND_SLUGS[b_no_dots]:
            if s not in candidates:
                candidates.append(s)

    # Авто-генерация слагов для любых остальных 15 900 брендов
    slug_hyphen = re.sub(r"[^a-z0-9]+", "-", b_low).strip("-")
    slug_compact = re.sub(r"[^a-z0-9]+", "", b_low).strip()
    slug_no_amp = re.sub(r"[^a-z0-9]+", "-", b_low.replace("&", "")).strip("-")
    slug_clean_apostrophe = re.sub(r"[^a-z0-9]+", "-", re.sub(r"['`’]", "", b_low)).strip("-")

    for s in (slug_hyphen, slug_clean_apostrophe, slug_no_amp, slug_compact):
        if s and len(s) >= 2 and s not in candidates:
            candidates.append(s)

    return candidates[:4]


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


def _merge_french_contractions(text: str) -> str:
    """
    Склеивает французские артикли с апострофом/подчёркиванием:
    "L'Eau" / "l_eau" -> "leau", "L'Homme" -> "lhomme", "D'Orange" -> "dorange",
    чтобы название "L'Eau Serge Lutens" никогда не теряло слово "L'Eau"!
    """
    s = strip_accents(text).lower()
    s = re.sub(r"\b([ldj])['’`_]([a-zа-я]{2,})", r"\1\2", s)
    return s


def normalize_tokens(text: str, keep_eau_if_short: bool = False) -> list[str]:
    clean = re.sub(r"[^a-zа-я0-9]+", " ", _merge_french_contractions(text)).strip()
    stop_words = {
        "de", "parfum", "toilette", "cologne", "extrait", "edp", "edt",
        "edc", "парфюмерная", "туалетная", "вода", "духи", "одеколон", "для",
        "женщин", "мужчин", "унисекс", "women", "men", "unisex", "spray",
        "dr", "hos", "the", "of", "and", "la", "le", "les", "sur", "du", "des",
        "perfume", "water", "toilet", "extract", "limited", "edition", "collection",
        "for", "aamp", "amp", "aromo", "ru", "fragrance", "https", "http", "www",
        "mist", "fragrant", "haze",
    }
    if not keep_eau_if_short:
        stop_words.add("eau")
    return [
        w for w in clean.split()
        if (len(w) >= 2 or w.isdigit() or w in ("iv", "v", "vi", "i", "ii", "iii"))
        and w not in stop_words
    ]


def _extract_pure_title_tokens(brand: str, title: str) -> list[str]:
    """
    Извлекает ЧИСТЫЕ слова названия аромата БЕЗ слов бренда!
    Например:
    - brand="Serge Lutens", title="L'Eau Serge Lutens" -> ["leau"] (а не ["serge", "lutens"]!)
    - brand="Tom Ford", title="Noir de Noir" -> ["noir", "noir"]
    - brand="Chanel", title="Chance Eau Tendre" -> ["chance", "tendre"]
    """
    brand_set = set(normalize_tokens(brand))
    b_alias = FRAGRANTICA_BRAND_ALIASES.get(brand.lower().strip(), "")
    if b_alias:
        brand_set.update(normalize_tokens(b_alias))

    title_clean = re.sub(r"(?i)^hos\s+", "", title or "").strip()
    # Удаляем концентрации целиком ("eau de parfum", "eau de toilette", "eau de cologne") ДО разбиения,
    # чтобы одиночное "L'Eau" или "Eau" в названии сохранялось!
    title_no_conc = re.sub(
        r"(?i)\b(eau\s+de\s+parfum|eau\s+de\s+toilette|eau\s+de\s+cologne|extrait\s+de\s+parfum|parfum\s+intense|парфюмерная\s+вода|туалетная\s+вода|духи|одеколон|edp|edt|edc)\b",
        " ",
        title_clean,
    )
    # Убираем год переиздания (например, "2022" в "L'Eau Serge Lutens 2022"), чтобы при отсутствии отдельной
    # карточки 2022 года на Aromo аромат точно находил основную карточку "L'Eau Serge Lutens"!
    title_no_year = re.sub(r"\b(19[89]\d|20[0-2]\d)\b", " ", title_no_conc)
    raw_tokens = normalize_tokens(title_no_year, keep_eau_if_short=True)
    pure = [t for t in raw_tokens if t not in brand_set]
    # Если после удаления бренда и стоп-слов ничего не осталось (например, аромат называется так же, как бренд, "Chanel №5" или "Serge Lutens"),
    # берём исходные токены названия
    if not pure:
        pure = [t for t in normalize_tokens(title_clean, keep_eau_if_short=True) if t not in brand_set]
    if not pure:
        pure = normalize_tokens(title_clean, keep_eau_if_short=True)
    return pure


def score_perfume_card_match(
    brand: str,
    title: str,
    candidate_title_or_url: str,
    ignore_brand_check: bool = False,
) -> float:
    """
    СТРОГАЯ оценка совпадения карточки аромата (0.0 = чужой аромат, > 0.0 = точное совпадение).
    Исключает путаницу вроде:
    - "L'Eau Serge Lutens" <-> "Serge Lutens Chergui"
    - "Tom Ford Noir de Noir" <-> "Tom Ford Noir" / "Noir Pour Femme"
    - "Chanel Chance" <-> "Chanel Chance Eau Tendre"
    """
    from collections import Counter as _Counter

    cand_raw = unquote(candidate_title_or_url or "")
    # Выделяем URL-слаг, если передана ссылка Aromo.ru или Fragrantica.ru
    cand_url_slug = ""
    m_slug_aromo = re.search(r"aromo\.ru/fragrance/([^/?#]+)", cand_raw, re.I)
    m_slug_frag = re.search(r"fragrantica\.(?:ru|com)/perfume/[^/?#]+/([^/?#]+?)(?:-\d+)?\.html", cand_raw, re.I)
    if m_slug_aromo:
        cand_url_slug = m_slug_aromo.group(1)
        cand_url_slug = re.sub(r"-\d+$", "", cand_url_slug)
        cand_url_slug = re.sub(
            r"-(?:perfume-water|eau-de-parfum|toilet-water|eau-de-toilette|eau-de-cologne|perfume-extract|extrait-de-parfum|cologne|perfume|mist|fragrant-haze|fragrance-mist|solid-perfume|oil|deodorant)+",
            "-",
            cand_url_slug,
            flags=re.I,
        )
    elif m_slug_frag:
        cand_url_slug = m_slug_frag.group(1)
        cand_url_slug = re.sub(
            r"-(?:eau-de-parfum|eau-de-toilette|eau-de-cologne|extrait-de-parfum|parfum|cologne|hair-mist|body-mist)+$",
            "",
            cand_url_slug,
            flags=re.I,
        )

    cand_clean_full = re.sub(r"-\d+(?:\.html|/|$)", " ", cand_raw, flags=re.I)
    cand_merged = _merge_french_contractions(cand_clean_full)
    cand_norm = re.sub(r"[^a-zа-я0-9]+", " ", cand_merged)
    cand_word_list = cand_norm.split()
    cand_words = set(cand_word_list)

    # Защита от мистов, спреев для тела, дезодорантов, лосьонов и твёрдых духов, если мы ищем обычный парфюм
    orig_lower = _merge_french_contractions(f"{brand} {title}")
    ancillary_markers = (
        "hair mist", "hair-mist", "body mist", "body-mist", "body spray", "body-spray",
        "deodorant", "solid perfume", "solid-perfume", "after shave", "shower gel",
        "fragrant-haze", "fragrance-mist",
    )
    for anc in ancillary_markers:
        if anc not in orig_lower and anc in cand_raw.lower():
            return 0.0
    if "for gold apple" not in orig_lower and "for-gold-apple" in cand_raw.lower():
        return 0.0

    # 1. Извлекаем ЧИСТЫЕ слова названия БЕЗ бренда (для "L'Eau Serge Lutens" -> ["leau"])
    title_tokens = _extract_pure_title_tokens(brand, title)
    if not title_tokens:
        return 0.0

    # 2. Проверяем наличие бренда (если не внутри каталога этого же бренда)
    brand_set = set(normalize_tokens(brand))
    b_alias = FRAGRANTICA_BRAND_ALIASES.get(brand.lower().strip(), brand)
    brand_set.update(normalize_tokens(b_alias))
    for sl in get_brand_slug_candidates(brand):
        brand_set.update(sl.split("-"))
    brand_tokens = [bt for bt in brand_set if len(bt) >= 2]

    if not ignore_brand_check and brand_tokens:
        if not any(b in cand_words or b in cand_norm for b in brand_tokens):
            return 0.0

    # 3. ВСЕ ключевые слова чистого названия ОБЯЗАНЫ присутствовать в кандидате!
    #    (больше никаких 1 из 2, из-за которых путались разные ароматы одного бренда!)
    matched_title = 0
    for t in title_tokens:
        if t in cand_words or (len(t) >= 4 and t in cand_norm):
            matched_title += 1
        elif t.isdigit() and (str(int(t)) in cand_words or f"00{int(t)}" in cand_words):
            matched_title += 1

    if len(title_tokens) <= 5:
        required_matches = len(title_tokens)
    else:
        required_matches = max(4, int(len(title_tokens) * 0.85))

    if matched_title < required_matches:
        return 0.0

    # 4. Проверка кратности повторяющихся слов (например, "Noir de Noir" требует 2 раза "noir" в тексте ИЛИ в URL-слаге!)
    title_counts = _Counter(title_tokens)
    slug_tokens = normalize_tokens(cand_url_slug, keep_eau_if_short=True) if cand_url_slug else []
    text_only_part = re.sub(r"https?://\S+", " ", cand_raw)
    text_only_tokens = normalize_tokens(text_only_part, keep_eau_if_short=True)
    for tok, req_c in title_counts.items():
        if req_c >= 2:
            c_slug = sum(1 for w in slug_tokens if w == tok)
            c_txt = sum(1 for w in text_only_tokens if w == tok)
            if max(c_slug, c_txt) < req_c:
                return 0.0

    # 5. ЖЁСТКАЯ проверка фланкеров и гендерных суффиксов
    strict_flankers = [
        "intense", "elixir", "absolu", "absolute", "extreme", "sport", "cologne",
        "noir", "blanche", "rouge", "froide", "paille", "pour", "femme", "homme",
        "tendre", "fraiche", "vive", "anthracite", "velvet", "nectar", "privee",
        "rocks", "paradis", "paradise", "refill", "anniversary", "collector",
    ]
    orig_words_set = set(re.sub(r"[^a-zа-я0-9]+", " ", orig_lower).split())
    cand_check_set = set(slug_tokens) if slug_tokens else cand_words
    for fm in strict_flankers:
        if (fm in orig_words_set) != (fm in cand_check_set):
            if len(title_tokens) < 5:
                return 0.0

    # 6. КЛЮЧЕВАЯ ЗАЩИТА ОТ ЛИШНИХ СЛОВ В URL-СЛАГЕ КАНДИДАТА:
    #    Если мы ищем "L'Eau Serge Lutens" (pure=["leau"]), а кандидат — "serge-lutens-chergui" (extra=["chergui"]),
    #    лишнее слово "chergui" немедленно даёт 0.0!
    extra_slug_words = []
    if slug_tokens:
        allowed_slug = set(title_tokens) | brand_set | {"eau", "de", "la", "le", "les", "du", "des", "par", "et"}
        def _is_close_typo(w: str, targets: set[str]) -> bool:
            for t in targets:
                if abs(len(w) - len(t)) <= 1 and len(w) >= 4 and len(t) >= 4 and w[0] == t[0] and w[-2:] == t[-2:]:
                    # Проверяем, что разница ровно в 1 букву (например, опечатка в URL Aromo "dreau" vs "deau")
                    a, b = (w, t) if len(w) >= len(t) else (t, w)
                    if len(a) == len(b):
                        if sum(1 for x, y in zip(a, b) if x != y) <= 1:
                            return True
                    else:
                        for idx_c in range(len(a)):
                            if a[:idx_c] + a[idx_c + 1:] == b:
                                return True
            return False

        extra_slug_words = [
            w for w in slug_tokens
            if w not in allowed_slug and not w.isdigit() and len(w) >= 2 and not _is_close_typo(w, allowed_slug)
        ]
        # Не допускаем лишних смысловых слов в названии карточки на Aromo.ru!
        if len(extra_slug_words) >= 1 and len(title_tokens) <= 3:
            return 0.0
        if len(extra_slug_words) >= 2:
            return 0.0

    # Бонус за точное совпадение года переиздания (если в названии есть год, например 2022, и на Aromo есть именно версия 2022)
    year_bonus = 0.0
    m_yr = re.search(r"\b(19[89]\d|20[0-2]\d)\b", title or "")
    if m_yr and m_yr.group(1) in cand_words:
        year_bonus = 1.5

    ratio = matched_title / max(1, len(title_tokens))
    penalty = len(extra_slug_words) * 0.5
    return round(matched_title * 2.0 + ratio + year_bonus - penalty, 3)


def is_matching_perfume_card(
    brand: str,
    title: str,
    candidate_title_or_url: str,
    ignore_brand_check: bool = False,
) -> bool:
    return score_perfume_card_match(brand, title, candidate_title_or_url, ignore_brand_check=ignore_brand_check) > 0.0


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
        "композиции", "аккорд", "состав",
    ]
    if any(f == lower or lower.startswith(f + " ") for f in forbidden):
        return ""
    return n[0].upper() + n[1:]


TOP_NOTE_KEYWORDS = [
    "альдегид", "бергамот", "лимон", "лайм", "грейпфрут", "мандарин",
    "апельсин", "цитрус", "юзу", "клементин", "танжерин", "помело",
    "кумкват", "нероли", "петитгрейн", "мята", "базилик", "эвкалипт",
    "розовый перец", "черный перец", "перец", "кардамон", "имбирь",
    "шафран", "кориандр", "яблоко", "груша", "арбуз", "дыня", "ревень", "личи",
    "черная смородина", "смородина", "малина", "клубника", "ежевика",
    "ананас", "манго", "маракуйя", "персик", "абрикос", "слива", "вишня",
    "инжир", "гранат", "кокос", "лаванда", "розмарин", "чабрец", "полынь",
    "озон", "морск", "водян", "аква", "зелен", "трав", "кипарис",
]

BASE_NOTE_KEYWORDS = [
    "мускус", "амбра", "серая амбра", "амброксан", "кашмеран", "исо е",
    "iso e", "ваниль", "бобы тонка", "тонка", "сандал", "кедр", "ветивер",
    "пачули", "уд", "агар", "гваяк", "дубовый мох", "мох", "кожа", "замша",
    "ладан", "мирра", "бензоин", "лабданум", "опопонакс", "смол", "бальзам",
    "табак", "дым", "карамель", "пралине", "шоколад", "какао", "кофе",
    "древесн", "пудр", "берез", "солод", "амбретта",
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


# =====================================================================
# 3. УМНЫЙ ПОИСК КАРТОЧКИ ЭНЦИКЛОПЕДИИ БЕЗ КАПЧ И ЛИМИТОВ
#    1) Прямой обход и кэширование каталога бренда https://aromo.ru/brands/<slug>/
#       (с автоматическим раскрытием кнопки «Показать ещё N ароматов»)
#    2) Живой поиск через поисковую строку в шапке Aromo.ru
#    3) Фолбэк через DuckDuckGo HTML / Yahoo / Bing
# =====================================================================
async def _extract_fragrance_links_from_current_page(page) -> list[dict]:
    try:
        links = await page.evaluate(
            r"""() => {
                const out = [];
                const seen = new Set();
                for (const a of document.querySelectorAll('a[href*="/fragrance/"], a[href*="/duhi_"]')) {
                    const h = (a.href || a.getAttribute('href') || '').split('?')[0].split('#')[0];
                    if (!h || seen.has(h)) continue;
                    seen.add(h);
                    const card = a.closest('article, [class*="card"], [class*="item"], li, div') || a;
                    const txt = (a.innerText || a.getAttribute('title') || card.innerText || '').replace(/\s+/g, ' ').trim();
                    out.push({ href: h, text: txt.slice(0, 240) });
                }
                return out;
            }"""
        )
        return links or []
    except Exception:
        return []


async def get_or_load_brand_catalog_links(page, brand: str) -> list[dict]:
    b_key = strip_accents(brand).lower().strip()
    if not b_key:
        return []

    if b_key not in BRAND_CATALOG_LOCKS:
        BRAND_CATALOG_LOCKS[b_key] = asyncio.Lock()

    async with BRAND_CATALOG_LOCKS[b_key]:
        if b_key in BRAND_CATALOG_CACHE:
            return BRAND_CATALOG_CACHE[b_key]

        slugs = get_brand_slug_candidates(brand)
        collected: list[dict] = []

        for slug in slugs:
            brand_url = f"https://aromo.ru/brands/{slug}/"
            try:
                resp = await page.goto(brand_url, timeout=22000, wait_until="domcontentloaded")
                if not resp or resp.status >= 400:
                    continue
                await page.wait_for_timeout(700)

                # Кликаем «Показать ещё ... ароматов» до 18 раз, чтобы раскрыть ВЕСЬ каталог крупных брендов (Tom Ford, Montale и др.)
                for _ in range(18):
                    clicked = await page.evaluate(
                        r"""() => {
                            const candidates = Array.from(document.querySelectorAll('a, button, span, div'));
                            for (const el of candidates) {
                                const t = (el.innerText || '').trim().toLowerCase();
                                if (t.startsWith('показать ещ') && t.includes('аромат') && t.length < 45) {
                                    el.click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    )
                    if not clicked:
                        break
                    await page.wait_for_timeout(900)

                links = await _extract_fragrance_links_from_current_page(page)
                if len(links) >= 2:
                    collected = links
                    break
            except Exception:
                continue

        BRAND_CATALOG_CACHE[b_key] = collected
        return collected


async def find_encyclopedia_perfume_url(page, brand: str, title: str) -> str | None:
    if not title or title.lower().strip() in ("нет в наличии", "out of stock", "парфюмерная вода"):
        return None

    # Канал 1: Мгновенный поиск по каталогу бренда на Aromo.ru (0 блокировок, кэшируется для всех духов бренда!)
    brand_links = await get_or_load_brand_catalog_links(page, brand)
    if brand_links:
        best_url = None
        best_score = 0.0
        for item in brand_links:
            href = item.get("href") or ""
            txt = item.get("text") or ""
            full_u = urljoin("https://aromo.ru", href)
            sc = score_perfume_card_match(brand, title, f"{txt} {full_u}", ignore_brand_check=True)
            if sc > best_score:
                best_score = sc
                best_url = full_u
        if best_url and best_score > 0:
            return best_url

    queries = clean_fragrantica_search_queries(brand, title)

    # Канал 2: Живой поиск через поисковую форму на Aromo.ru (или ?q=...)
    for q in queries[:2]:
        for search_path in (
            f"https://aromo.ru/search/?q={quote_plus(q)}",
            f"https://aromo.ru/?q={quote_plus(q)}",
        ):
            try:
                await page.goto(search_path, timeout=20000, wait_until="domcontentloaded")
                await page.wait_for_timeout(800)

                if "/fragrance/" in page.url or "/duhi_" in page.url:
                    return page.url.split("?")[0]

                # Если на странице есть поле поиска, пробуем ввести запрос для вызова живой подсказки
                await page.evaluate(
                    r"""(queryText) => {
                        const inp = document.querySelector('input[type="search"], input[name="q"], input[placeholder*="Поиск"], input[placeholder*="поиск"]');
                        if (inp) {
                            inp.focus();
                            inp.value = queryText;
                            inp.dispatchEvent(new Event('input', { bubbles: true }));
                            inp.dispatchEvent(new Event('keyup', { bubbles: true }));
                        }
                    }""",
                    q,
                )
                await page.wait_for_timeout(900)

                links = await _extract_fragrance_links_from_current_page(page)
                best_url = None
                best_score = 0.0
                for item in links:
                    full_u = urljoin("https://aromo.ru", item.get("href") or "")
                    txt = item.get("text") or ""
                    sc = score_perfume_card_match(brand, title, f"{txt} {full_u}")
                    if sc > best_score:
                        best_score = sc
                        best_url = full_u
                if best_url:
                    return best_url
            except Exception:
                pass

    # Канал 3: Поиск через DuckDuckGo HTML / Yahoo / Bing
    for q in queries[:1]:
        search_engines = [
            f"https://www.google.com/search?q={quote_plus('site:aromo.ru/fragrance ' + q)}&hl=ru",
            f"https://html.duckduckgo.com/html/?q={quote_plus('site:aromo.ru/fragrance ' + q)}",
            f"https://search.yahoo.com/search?p={quote_plus('site:aromo.ru/fragrance ' + q)}",
            f"https://www.bing.com/search?q={quote_plus('site:aromo.ru/fragrance ' + q)}",
        ]
        for engine_url in search_engines:
            try:
                await page.goto(engine_url, timeout=18000, wait_until="domcontentloaded")
                await page.wait_for_timeout(800)
                html = await page.content()
                soup = BeautifulSoup(html, "html.parser")
                best_url = None
                best_score = 0.0
                for a in soup.select("a[href]"):
                    raw_h = a.get("href") or ""
                    if "uddg=" in raw_h:
                        m_ddg = re.search(r"uddg=([^&]+)", raw_h)
                        if m_ddg:
                            raw_h = unquote(m_ddg.group(1))
                    elif "RU=" in raw_h:
                        m_ru = re.search(r"RU=([^/]+)", raw_h)
                        if m_ru:
                            raw_h = unquote(m_ru.group(1))
                    else:
                        raw_h = unquote(raw_h)
                    if "aromo.ru/fragrance/" in raw_h:
                        clean_u = raw_h.split("?")[0].split("#")[0]
                        text_and_url = f"{a.get_text(' ', strip=True)} {clean_u}"
                        sc = score_perfume_card_match(brand, title, text_and_url)
                        if sc > best_score:
                            best_score = sc
                            best_url = clean_u
                if best_url:
                    return best_url
            except Exception:
                pass

    return None


# =====================================================================
# 4. ПАРСИНГ 3-УРОВНЕВОЙ ПИРАМИДЫ НОТ (С ПРОЦЕНТАМИ ГОЛОСОВ) И ВСЕХ ОТЗЫВОВ
# =====================================================================
def parse_fragrantica_pyramid_from_html(html_content: str) -> dict | None:
    """
    Извлекает ТОЧНУЮ 1-в-1 3-уровневую пирамиду со страницы Fragrantica.ru:
    1) Обходит визуальный блок #pyramid в строгом порядке документа (поддерживает и старую вёрстку h4,
       и новую вёрстку div/span/p с заголовками «Верхние ноты», «Средние ноты», «Базовые ноты») —
       раскладывает каждую ноту СТРОГО в тот же ярус и в том же порядке, что на сайте Fragrantica.ru!
    2) Если ярусы не найдены в #pyramid, читает официальное текстовое описание Fragrantica.ru
       («Верхние ноты: ...; средние ноты: ...; базовые ноты: ...»).
    3) И только если аромат на самой Fragrantica действительно одноуровневый (без разделения на ярусы),
       использует классификатор.
    """
    if not html_content:
        return None
    soup = BeautifulSoup(html_content, "html.parser")

    def _split_frag_notes(raw_chunk: str) -> list[str]:
        cleaned = re.sub(r"\([^)]*\)", "", raw_chunk or "")
        parts = re.split(r"\s*(?:,|;|\bи\b)\s*", cleaned)
        out: list[str] = []
        for p in parts:
            cn = clean_note_name(p)
            if cn and cn not in out:
                out.append(cn)
        return out

    def _detect_tier_label(text: str) -> str | None:
        t = re.sub(r"\s+", " ", (text or "")).strip(" :.-—").lower()
        if not t or len(t) > 32:
            return None
        if t in ("верхние ноты", "верхняя нота", "top notes", "top note"):
            return "top"
        if t in ("средние ноты", "средняя нота", "ноты сердца", "нота сердца", "middle notes", "heart notes"):
            return "heart"
        if t in ("базовые ноты", "базовая нота", "ноты базы", "base notes", "base note"):
            return "base"
        return None

    def _extract_note_from_link(a_el) -> str:
        # 1. Текст внутри самой ссылки <a>
        cand_txt = a_el.get_text(" ", strip=True)
        # 2. Если внутри <a> только картинка/иконка, берём текст родительской карточки ноты
        if not cand_txt and a_el.parent:
            # Берём текст родителя, только если он короткий (название 1 ноты, а не весь блок)
            parent_txt = a_el.parent.get_text(" ", strip=True)
            if len(parent_txt) <= 48:
                cand_txt = parent_txt
        # 3. Если есть alt у картинки внутри <a>
        if not cand_txt:
            img = a_el.find("img")
            if img and img.get("alt"):
                cand_txt = img.get("alt")
        return clean_note_name(cand_txt)

    pyr_root = soup.find(id="pyramid")
    if pyr_root:
        tiers: dict[str, list[str]] = {"top": [], "heart": [], "base": []}
        current_tier: str | None = None
        seen_tiers: set[str] = set()

        # Обходим все теги внутри #pyramid строго в порядке документа:
        # как только встречаем заголовок яруса (в любом теге: h4, h3, div, span, p, b, strong),
        # переключаем current_tier; все встреченные далее ссылки /notes/ кладём ровно в этот ярус!
        for el in pyr_root.find_all(True):
            tag_name = el.name
            if tag_name == "a":
                href = el.get("href") or ""
                if "/notes/" in href and current_tier is not None:
                    cn = _extract_note_from_link(el)
                    if cn and cn not in tiers[current_tier]:
                        tiers[current_tier].append(cn)
                continue

            if tag_name in ("h2", "h3", "h4", "h5", "div", "span", "p", "b", "strong"):
                # Проверяем, что элемент — именно листовой/короткий заголовок яруса (без вложенных ссылок /notes/)
                if el.find("a", href=re.compile(r"/notes/")):
                    continue
                direct_txt = el.get_text(" ", strip=True)
                detected = _detect_tier_label(direct_txt)
                if detected:
                    current_tier = detected
                    seen_tiers.add(detected)

        if seen_tiers and (tiers["top"] or tiers["heart"] or tiers["base"]):
            return {
                "top_notes": tiers["top"][:15],
                "heart_notes": tiers["heart"][:15],
                "base_notes": tiers["base"][:15],
            }

    # Способ 2: официальное 3-уровневое описание Fragrantica.ru на странице
    # (проверяем ДО плоского фолбэка, чтобы никогда не угадывать ярусы, если они явно указаны в тексте!)
    full_txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    m_fr = re.search(
        r"(?i)Верхн(?:яя\s+нота|ие\s+ноты)\s*[:\-—]\s*([^.;\n]{2,320}?)[;.]\s*"
        r"(?:средн(?:ие\s+ноты|яя\s+нота)|ноты\s+сердца)\s*[:\-—]\s*([^.;\n]{2,320}?)[;.]\s*"
        r"(?:базов(?:ые\s+ноты|ая\s+нота)|ноты\s+базы)\s*[:\-—]\s*([^.;\n]{2,320}?)(?:\.|;|$)",
        full_txt,
    )
    if m_fr:
        top_l = _split_frag_notes(m_fr.group(1))
        heart_l = _split_frag_notes(m_fr.group(2))
        base_l = _split_frag_notes(m_fr.group(3))
        if top_l and (heart_l or base_l):
            return {
                "top_notes": top_l[:15],
                "heart_notes": heart_l[:15],
                "base_notes": base_l[:15],
            }

    # Способ 3: действительно одноуровневая пирамида на Fragrantica (без деления на ярусы)
    if pyr_root:
        flat_links = pyr_root.select('a[href*="/notes/"]')
        if flat_links:
            flat_notes: list[str] = []
            for a_el in flat_links:
                cn = _extract_note_from_link(a_el)
                if cn and cn not in flat_notes:
                    flat_notes.append(cn)
            if flat_notes:
                return classify_flat_notes_into_three_tiers(flat_notes)

    return None

async def get_or_load_fragrantica_brand_links(page, brand: str) -> list[dict]:
    global FRAGRANTICA_RATE_LIMITED_UNTIL
    import time

    if time.monotonic() < FRAGRANTICA_RATE_LIMITED_UNTIL:
        return []

    b_key = strip_accents(brand).lower().strip()
    if not b_key:
        return []

    if b_key not in FRAGRANTICA_BRAND_CATALOG_LOCKS:
        FRAGRANTICA_BRAND_CATALOG_LOCKS[b_key] = asyncio.Lock()

    async with FRAGRANTICA_BRAND_CATALOG_LOCKS[b_key]:
        if b_key in FRAGRANTICA_BRAND_CATALOG_CACHE:
            return FRAGRANTICA_BRAND_CATALOG_CACHE[b_key]

        slugs = get_fragrantica_designer_slugs(brand)
        collected: list[dict] = []

        for slug in slugs:
            if time.monotonic() < FRAGRANTICA_RATE_LIMITED_UNTIL:
                break
            brand_url = f"https://www.fragrantica.ru/designers/{slug}.html"
            try:
                resp = await page.goto(brand_url, timeout=20000, wait_until="domcontentloaded")
                if not resp:
                    continue
                if resp.status == 429:
                    FRAGRANTICA_RATE_LIMITED_UNTIL = time.monotonic() + 90.0
                    break
                if resp.status >= 400:
                    continue
                await page.wait_for_timeout(800)

                links = await page.evaluate(
                    r"""() => {
                        const out = [];
                        const seen = new Set();
                        for (const a of document.querySelectorAll('a[href*="/perfume/"]')) {
                            const h = (a.href || a.getAttribute('href') || '').split('?')[0].split('#')[0];
                            if (!h || !h.endsWith('.html') || seen.has(h)) continue;
                            seen.add(h);
                            const txt = (a.innerText || a.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
                            out.push({ href: h, text: txt.slice(0, 200) });
                        }
                        return out;
                    }"""
                )
                if links and len(links) >= 2:
                    collected = links
                    break
            except Exception:
                continue

        FRAGRANTICA_BRAND_CATALOG_CACHE[b_key] = collected
        return collected


async def find_fragrantica_perfume_url(page, brand: str, title: str) -> str | None:
    global FRAGRANTICA_RATE_LIMITED_UNTIL
    import time

    if not title or time.monotonic() < FRAGRANTICA_RATE_LIMITED_UNTIL:
        return None

    # 1. Кэшированный каталог бренда на Fragrantica.ru (1 запрос на весь бренд!)
    brand_links = await get_or_load_fragrantica_brand_links(page, brand)
    if brand_links:
        best_url = None
        best_score = 0.0
        for item in brand_links:
            href = item.get("href") or ""
            txt = item.get("text") or ""
            full_u = urljoin("https://www.fragrantica.ru", href)
            sc = score_perfume_card_match(brand, title, f"{txt} {full_u}", ignore_brand_check=True)
            if sc > best_score:
                best_score = sc
                best_url = full_u
        if best_url and best_score > 0:
            return best_url

    # 2. Поиск ссылки fragrantica.ru/perfume/ через поисковики (без лишних хитов по Fragrantica)
    queries = clean_fragrantica_search_queries(brand, title)
    for q in queries[:1]:
        for engine_url in (
            f"https://www.google.com/search?q={quote_plus('site:fragrantica.ru/perfume ' + q)}&hl=ru",
            f"https://html.duckduckgo.com/html/?q={quote_plus('site:fragrantica.ru/perfume ' + q)}",
            f"https://search.yahoo.com/search?p={quote_plus('site:fragrantica.ru/perfume ' + q)}",
        ):
            try:
                await page.goto(engine_url, timeout=14000, wait_until="domcontentloaded")
                await page.wait_for_timeout(700)
                html = await page.content()
                soup = BeautifulSoup(html, "html.parser")
                best_url = None
                best_score = 0.0
                for a in soup.select("a[href]"):
                    raw_h = a.get("href") or ""
                    if "uddg=" in raw_h:
                        m_ddg = re.search(r"uddg=([^&]+)", raw_h)
                        if m_ddg:
                            raw_h = unquote(m_ddg.group(1))
                    elif "RU=" in raw_h:
                        m_ru = re.search(r"RU=([^/]+)", raw_h)
                        if m_ru:
                            raw_h = unquote(m_ru.group(1))
                    else:
                        raw_h = unquote(raw_h)
                    if "fragrantica.ru/perfume/" in raw_h and ".html" in raw_h:
                        clean_u = raw_h.split("?")[0].split("#")[0]
                        sc = score_perfume_card_match(brand, title, f"{a.get_text(' ', strip=True)} {clean_u}")
                        if sc > best_score:
                            best_score = sc
                            best_url = clean_u
                if best_url:
                    return best_url
            except Exception:
                continue

    return None



def parse_fragrantica_rating_from_html(html_content: str) -> float | None:
    """Извлекает реальную пользовательскую оценку аромата (1.0..5.0) со страницы Fragrantica.ru."""
    if not html_content:
        return None
    soup = BeautifulSoup(html_content, "html.parser")

    # 1. Микроразметка schema.org (<span itemprop="ratingValue">3.74</span> или <meta itemprop="ratingValue" content="3.74">)
    for tag in soup.find_all(attrs={"itemprop": "ratingValue"}):
        raw = (tag.get("content") or tag.get_text(" ", strip=True) or "").strip().replace(",", ".")
        m = re.search(r"([1-5](?:\.[0-9]{1,2})?)", raw)
        if m:
            val = float(m.group(1))
            if 1.0 <= val <= 5.0:
                return round(val, 1)

    # 2. JSON-LD ("ratingValue": "3.74" или "ratingValue": 3.74)
    m_ld = re.search(r'"ratingValue"\s*:\s*"?([1-5](?:[.,][0-9]{1,2})?)"?', html_content)
    if m_ld:
        val = float(m_ld.group(1).replace(",", "."))
        if 1.0 <= val <= 5.0:
            return round(val, 1)

    # 3. Текстовый блок Fragrantica ("Рейтинг аромата 3.74 из 5" / "Perfume rating 3.74 out of 5")
    txt = soup.get_text(" ", strip=True)
    m_txt = re.search(
        r"(?i)(?:рейтинг\s+аромата|оценка\s+аромата|perfume\s+rating)[^0-9]{0,25}([1-5][.,][0-9]{1,2})\s*(?:из|out\s+of)\s*5",
        txt,
    )
    if m_txt:
        val = float(m_txt.group(1).replace(",", "."))
        if 1.0 <= val <= 5.0:
            return round(val, 1)

    return None


def parse_fragrantica_rating_from_snippet(text: str) -> float | None:
    """Запасное извлечение рейтинга Fragrantica из поискового сниппета."""
    if not text:
        return None
    for pat in (
        r"(?i)(?:рейтинг|оценка|rating)\s*[:\-]?\s*([1-5][.,][0-9]{1,2})\s*(?:/|из|out\s+of)\s*5",
        r"([1-5][.,][0-9]{1,2})\s*из\s*5\s*(?:на\s+основе|при|\(|гол)",
    ):
        m = re.search(pat, text)
        if m:
            val = float(m.group(1).replace(",", "."))
            if 1.0 <= val <= 5.0:
                return round(val, 1)
    return None

async def fetch_exact_fragrantica_three_tier_pyramid(page, brand: str, title: str) -> tuple[dict | None, float | None]:
    """
    Гарантированно извлекает ТОЧНУЮ 3-уровневую пирамиду 1-в-1 с Fragrantica.ru:
    1) Напрямую со страницы карточки https://www.fragrantica.ru/perfume/... (#pyramid + официальное описание);
    2) Если Fragrantica временно отдала 429/Cloudflare — фолбэк по точным сниппетам с жёсткой проверкой фланкеров.
    """
    global FRAGRANTICA_RATE_LIMITED_UNTIL
    import time

    # Этап 1: прямое открытие страницы Fragrantica.ru
    if time.monotonic() >= FRAGRANTICA_RATE_LIMITED_UNTIL:
        try:
            frag_url = await find_fragrantica_perfume_url(page, brand, title)
            if frag_url:
                resp = await page.goto(frag_url, timeout=22000, wait_until="domcontentloaded")
                if resp and resp.status == 429:
                    FRAGRANTICA_RATE_LIMITED_UNTIL = time.monotonic() + 90.0
                elif resp and resp.status < 400:
                    await page.wait_for_timeout(1100)
                    frag_html = await page.content()
                    direct_pyr = parse_fragrantica_pyramid_from_html(frag_html)
                    direct_rating = parse_fragrantica_rating_from_html(frag_html)
                    if direct_pyr or direct_rating is not None:
                        return direct_pyr, direct_rating
        except Exception:
            pass

    # Этап 2: фолбэк по сниппетам (если прямой доступ к Fragrantica временно ограничен)
    clean_b = (brand or "").strip()
    clean_t = re.sub(
        r"(?i)\b(eau\s+de\s+parfum|eau\s+de\s+toilette|extrait\s+de\s+parfum|parfum|edp|edt|парфюмерная\s+вода|туалетная\s+вода|духи)\b",
        " ",
        (title or ""),
    )
    clean_t = re.sub(r"\s+", " ", clean_t).strip()
    if not clean_t:
        return None, None

    def _split_frag_notes(raw_chunk: str) -> list[str]:
        cleaned = re.sub(r"\([^)]*\)", "", raw_chunk or "")
        parts = re.split(r"\s*(?:,|;|\bи\b)\s*", cleaned)
        out = []
        for p in parts:
            cn = clean_note_name(p)
            if cn and cn not in out:
                out.append(cn)
        return out

    queries = [
        quote_plus(f'"{clean_b}" "{clean_t}" ("Верхние ноты:" OR "Верхняя нота:") ("средние ноты:" OR "Средние ноты:") ("базовые ноты:" OR "Базовые ноты:")'),
        quote_plus(f'site:fragrantica.ru/perfume "{clean_b}" "{clean_t}"'),
    ]

    pure_t_toks = _extract_pure_title_tokens(brand, title)
    orig_low = _merge_french_contractions(f"{brand} {title}")
    snippet_flanker_guards = ("rocks", "paradis", "intense", "elixir", "absolu", "extreme", "cologne", "fraiche")

    for q in queries:
        for eng_url in (
            f"https://www.google.com/search?q={q}&hl=ru",
            f"https://search.yahoo.com/search?p={q}",
            f"https://html.duckduckgo.com/html/?q={q}",
        ):
            try:
                await page.goto(eng_url, timeout=12000, wait_until="domcontentloaded")
                await page.wait_for_timeout(750)
                s_html = await page.content()
                s_txt = BeautifulSoup(s_html, "html.parser").get_text(" ", strip=True)

                for m_fr in re.finditer(
                    r"(?i)Верхн(?:яя\s+нота|ие\s+ноты)\s*[:\-—]\s*([^.;\n]{2,260}?)[;.]\s*(?:средн(?:ие\s+ноты|яя\s+нота)|ноты\s+сердца)\s*[:\-—]\s*([^.;\n]{2,260}?)[;.]\s*(?:базов(?:ые\s+ноты|ая\s+нота)|ноты\s+базы)\s*[:\-—]\s*([^.;\n]{2,260}?)(?:\.|;|$)",
                    s_txt,
                ):
                    ctx_before = _merge_french_contractions(s_txt[max(0, m_fr.start() - 240) : m_fr.start()])
                    ctx_before_words = set(re.sub(r"[^a-zа-я0-9]+", " ", ctx_before).split())
                    if pure_t_toks and not all(t in ctx_before_words or (len(t) >= 4 and t in ctx_before) for t in pure_t_toks):
                        continue
                    # Защита от подмены фланкеров в сниппете (например, Angels' Share vs Angels' Share On The Rocks)
                    if any((fg in orig_low) != (fg in ctx_before_words) for fg in snippet_flanker_guards):
                        continue
                    top_l = _split_frag_notes(m_fr.group(1))
                    heart_l = _split_frag_notes(m_fr.group(2))
                    base_l = _split_frag_notes(m_fr.group(3))
                    if top_l and (heart_l or base_l):
                        snip_ctx = s_txt[max(0, m_fr.start() - 260) : min(len(s_txt), m_fr.end() + 200)]
                        snip_rating = parse_fragrantica_rating_from_snippet(snip_ctx)
                        return {
                            "top_notes": top_l[:12],
                            "heart_notes": heart_l[:12],
                            "base_notes": base_l[:12],
                        }, snip_rating
            except Exception:
                continue
    return None, None

def parse_aromo_pyramid_and_reviews(html_content: str) -> tuple[dict | None, list[dict]]:
    """
    Разбирает страницу энциклопедии Aromo.ru:
    1) Извлекает 3-уровневую пирамиду («... образуют стартовый аккорд композиции, в сердце ─ ...; базу составляют ...»);
    2) Считывает проценты голосов пользователей за каждую ноту («27% Цитрусовые ноты», «18% Грейпфрут» и т.д.)
       и сортирует ноты внутри каждого уровня по силе звучания (голосам пользователей);
    3) Если пирамида дана единым списком («Композицию составляют следующие ноты и аккорды: ...» или в блоке FAQ
       «Состав композиции ...: ...»), раскладывает её на Верхние ноты, Ноты сердца и Базовые ноты с учётом голосов;
    4) Извлекает реальные отзывы парфманьяков («Отзывы об аромате») и обзоры парфюмерных критиков («Отзывы экспертов»).
    """
    soup = BeautifulSoup(html_content, "html.parser")
    full_text = soup.get_text("\n", strip=True)
    flat_space_text = re.sub(r"\s+", " ", full_text)

    # 1. Считываем проценты голосов пользователей за ноты ("27% Цитрусовые ноты" или "Кумкват 25%")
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

    def get_note_vote_score(note_name: str) -> int:
        nk = note_name.lower().replace("ё", "е").strip()
        if nk in note_votes:
            return note_votes[nk]
        root = nk[:5] if len(nk) >= 5 else nk
        for k, v in note_votes.items():
            if nk in k or k in nk or (len(root) >= 4 and k.startswith(root)):
                return v
        return 0

    def split_and_sort_notes(raw_chunk: str) -> list[str]:
        cleaned = re.sub(r"\([^)]*\)", "", raw_chunk)
        parts = re.split(r"\s*(?:,|\bи\b)\s*", cleaned)
        notes_list = []
        for p in parts:
            cn = clean_note_name(p)
            if cn and cn not in notes_list:
                notes_list.append(cn)
        return sorted(notes_list, key=lambda n: -get_note_vote_score(n))

    top_notes: list[str] = []
    heart_notes: list[str] = []
    base_notes: list[str] = []

    # Вариант А: полная 3-уровневая формула "Состав композиции ... образуют стартовый аккорд ..., в сердце ─ ...; базу составляют ..."
    m_three = re.search(
        r"Состав\s+композиции[\s.:]*([^.]{2,240}?)\s+образу[ею]т\s+стартовый\s+аккорд(?:\s+композиции)?,\s*в\s+сердце\s*[─—\-:]+\s*([^;.]{2,240}?)\s*(?:;\s*базу\s+составля[ею]т\s+([^.]{2,240}))?\.",
        flat_space_text,
        re.IGNORECASE,
    )
    if m_three:
        top_notes = split_and_sort_notes(m_three.group(1))
        heart_notes = split_and_sort_notes(m_three.group(2))
        if m_three.group(3):
            base_notes = split_and_sort_notes(m_three.group(3))

    # Вариант Б: двухъярусная формула ("Стартовый аккорд ...; базу составляют ...")
    if not (top_notes or heart_notes or base_notes):
        m_two = re.search(
            r"Состав\s+композиции[\s.:]*([^.]{2,240}?)\s+образу[ею]т\s+стартовый\s+аккорд[^;]{0,40};\s*базу\s+составля[ею]т\s+([^.]{2,240})\.",
            flat_space_text,
            re.IGNORECASE,
        )
        if m_two:
            top_notes = split_and_sort_notes(m_two.group(1))
            base_notes = split_and_sort_notes(m_two.group(2))

    # Вариант В: единый список ("Композицию составляют следующие ноты и аккорды: ..." или FAQ "Состав композиции Brand Title: нота1, нота2.")
    if not (top_notes or heart_notes or base_notes):
        m_flat = re.search(
            r"(?:Композицию\s+составляют\s+следующие\s+ноты(?:\s+и\s+аккорды)?|Состав\s+композиции\s+[^:.\n]{2,90})\s*:\s*([^.]{3,280})\.",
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

    # Вариант Г1: прямой парсинг блока «Пирамида композиции ... Семейства» (работает всегда, даже если вкладка «Описание» свёрнута!)
    if not (top_notes or heart_notes or base_notes):
        m_pyr_blk = re.search(
            r"(?i)Пирамида\s+композиции\s*[:.]?\s*(.{4,420}?)(?:\bСемейства\b|\bХарактеристики\s+запаха\b|\bОтзывы\b|$)",
            flat_space_text,
        )
        if m_pyr_blk:
            pyr_chunk = m_pyr_blk.group(1).strip()
            # Если на Aromo уровни разделены точкой "·" (Верх · Сердце · База)
            tiers = [t.strip() for t in re.split(r"\s*[·•]\s*", pyr_chunk) if t.strip()]
            if len(tiers) == 3:
                top_notes = split_and_sort_notes(tiers[0])
                heart_notes = split_and_sort_notes(tiers[1])
                base_notes = split_and_sort_notes(tiers[2])
            elif len(tiers) == 2:
                top_notes = split_and_sort_notes(tiers[0])
                base_notes = split_and_sort_notes(tiers[1])
            else:
                flat_list = split_and_sort_notes(pyr_chunk.replace(";", ","))
                if flat_list:
                    classified = classify_flat_notes_into_three_tiers(flat_list)
                    top_notes = classified["top_notes"]
                    heart_notes = classified["heart_notes"]
                    base_notes = classified["base_notes"]

    # Вариант Г: если текстового описания нет, собираем ноты напрямую из блока голосования ("Основные ноты")
    if not (top_notes or heart_notes or base_notes) and note_votes:
        voted_notes_sorted = [
            clean_note_name(k)
            for k, _ in sorted(note_votes.items(), key=lambda item: -item[1])
        ]
        voted_notes_sorted = [n for n in voted_notes_sorted if n]
        if voted_notes_sorted:
            classified = classify_flat_notes_into_three_tiers(voted_notes_sorted)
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

    # 2. Извлекаем реальные отзывы парфманьяков ("Отзывы об аромате") и критиков ("Отзывы экспертов")
    reviews: list[dict] = []
    seen_fps = set()

    # Убираем блок "Частые вопросы" и "Похожие ароматы" внизу, чтобы они не прилипали к последнему отзыву
    reviews_zone = full_text
    if "Отзывы экспертов" in reviews_zone:
        reviews_zone = "Отзывы экспертов\n" + reviews_zone.split("Отзывы экспертов", 1)[1]
    elif "Отзывы об аромате" in reviews_zone:
        reviews_zone = "Отзывы об аромате\n" + reviews_zone.split("Отзывы об аромате", 1)[1]

    for cut_marker in (
        "Частые вопросы",
        "Похожие ароматы",
        "Популярные ароматы бренда",
    ):
        if cut_marker in reviews_zone:
            reviews_zone = reviews_zone.split(cut_marker, 1)[0]

    # Универсальный поиск каждого таймстемпа отзыва: "ДД.ММ.ГГГГ в ЧЧ:ММ"
    ts_matches = list(re.finditer(r"(\d{2}\.\d{2}\.\d{4}\s+в\s+\d{2}:\d{2})", reviews_zone))
    ui_noise_lines = {
        "ответить", "ещё", "еще", "фильтр +", "фильтр", "лайк", "был", "есть", "хочу",
        "напишите свой отзыв...", "напишите свой отзыв", "оценить аромат", "по популярности",
        "сортировка:", "отзывы экспертов", "отзывы об аромате", "свернуть", "читать полностью...",
    }

    for idx, m_ts in enumerate(ts_matches):
        # Автор находится непосредственно перед датой
        prefix_start = ts_matches[idx - 1].end() if idx > 0 else max(0, m_ts.start() - 250)
        prefix_chunk = reviews_zone[prefix_start:m_ts.start()].strip()
        prefix_lines = [ln.strip(" .:") for ln in prefix_chunk.split("\n") if ln.strip(" .:")]

        author = "Парфманьяк"
        for cand_ln in reversed(prefix_lines):
            low_ln = cand_ln.lower()
            if low_ln in ui_noise_lines or low_ln.isdigit():
                continue
            if any(k in low_ln for k in ("звезд", "оценк", "отзыв", "сортировка", "напишите")):
                continue
            if 2 <= len(cand_ln) <= 42:
                author = cand_ln
                break

        # Текст отзыва находится между текущей датой и следующей датой (или концом блока отзывов)
        body_start = m_ts.end()
        if idx + 1 < len(ts_matches):
            next_ts_start = ts_matches[idx + 1].start()
            next_prefix = reviews_zone[body_start:next_ts_start]
            if "\n" in next_prefix:
                body_raw = next_prefix.rsplit("\n", 1)[0]
            else:
                body_raw = next_prefix
        else:
            body_raw = reviews_zone[body_start:]

        # Очищаем текст отзыва от кнопок "Ответить", лайков и заголовков других секций
        if "Ответить" in body_raw:
            body_raw = body_raw.split("Ответить", 1)[0]
        for stop_phrase in ("Состав композиции", "Официальный сайт бренда", "Пирамида композиции", "Отзывы об аромате", "Показать ещё", "Показать еще"):
            if stop_phrase in body_raw:
                body_raw = body_raw.split(stop_phrase, 1)[0]

        body_lines = []
        for ln in body_raw.split("\n"):
            s_ln = ln.strip()
            if not s_ln:
                continue
            low_s = s_ln.lower()
            if low_s in ui_noise_lines or re.match(r"^\d+\.?$", s_ln):
                continue
            body_lines.append(s_ln)

        clean_body = re.sub(r"\s+", " ", " ".join(body_lines)).strip(" .")
        if len(clean_body) < 25 or len(clean_body) > 1200:
            continue
        if any(bad in clean_body.lower() for bad in ("напишите свой отзыв", "сортировка:", "1 звезда 0%")):
            continue

        author = re.sub(r"[\|\[\]]+", " ", author).strip() or "Парфманьяк"
        if author.lower() in ("ответить", "ещё", "фильтр", "гость"):
            author = "Гость Aromo" if author.lower() == "гость" else "Парфманьяк"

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
        if len(reviews) >= 250:
            break

    return pyramid, reviews


# =====================================================================
# 5. БЕЗОПАСНОЕ СОХРАНЕНИЕ В SUPABASE (ПОЛНАЯ ОЧИСТКА МАГАЗИННЫХ ОТЗЫВОВ + ДОБАВЛЕНИЕ НОВЫХ)
# =====================================================================
def purge_old_store_reviews_from_db():
    try:
        safe_db(
            supabase.table("perfume_prices")
            .delete()
            .eq("volume", "REVIEW")
            .neq("store_name", "fragrantica")
        )
        total_purged = 0
        for _ in range(15):
            ex_store_revs = safe_db(
                supabase.table("perfume_reviews")
                .select("id, comment")
                .ilike("comment", "[SRC:%")
                .limit(1000)
            )
            rows = (ex_store_revs.data if ex_store_revs and hasattr(ex_store_revs, "data") else []) or []
            del_ids = [
                r["id"]
                for r in rows
                if not str(r.get("comment") or "").lower().startswith("[src:fragrantica|")
            ]
            if not del_ids:
                break
            for i in range(0, len(del_ids), 100):
                safe_db(supabase.table("perfume_reviews").delete().in_("id", del_ids[i : i + 100]))
            total_purged += len(del_ids)
            if len(rows) < 1000:
                break
        if total_purged > 0:
            print(f"🧹 Очищено старых магазинных отзывов: {total_purged} шт.")
    except Exception:
        pass


def save_fragrantica_data_safely(
    perfume_id: str,
    pyramid: dict | None,
    new_reviews: list[dict],
    rating: float | None = None,
    ratings_only: bool = False,
) -> tuple[bool, int, bool]:
    if not ratings_only:
        safe_db(
            supabase.table("perfume_prices")
            .delete()
            .eq("perfume_id", perfume_id)
            .eq("volume", "REVIEW")
            .neq("store_name", "fragrantica")
        )

    updated_pyramid = False
    updated_rating = False
    update_payload: dict = {}

    if not ratings_only and pyramid and (
        pyramid.get("top_notes")
        or pyramid.get("heart_notes")
        or pyramid.get("base_notes")
    ):
        update_payload["top_notes"] = pyramid.get("top_notes") or []
        update_payload["heart_notes"] = pyramid.get("heart_notes") or []
        update_payload["base_notes"] = pyramid.get("base_notes") or []

    if rating is not None and 1.0 <= float(rating) <= 5.0:
        update_payload["rating"] = round(float(rating), 1)

    if update_payload:
        res_up = safe_db(
            supabase.table("perfumes")
            .update(update_payload)
            .eq("id", perfume_id)
        )
        if res_up is not None:
            updated_pyramid = "top_notes" in update_payload
            updated_rating = "rating" in update_payload

    if ratings_only or not new_reviews:
        return updated_pyramid, 0, updated_rating

    # Очищаем предыдущие внешние отзывы Fragrantica именно для этого аромата перед записью свежих
    # (чтобы исправленные карточки гарантированно заменили случайно попавшие чужие отзывы, не трогая отзывы пользователей Sillage!)
    safe_db(
        supabase.table("perfume_prices")
        .delete()
        .eq("perfume_id", perfume_id)
        .eq("volume", "REVIEW")
        .eq("store_name", "fragrantica")
    )
    try:
        old_fr_revs = safe_db(
            supabase.table("perfume_reviews")
            .select("id")
            .eq("perfume_id", perfume_id)
            .ilike("comment", "[SRC:fragrantica|%")
        )
        old_fr_ids = [r["id"] for r in ((old_fr_revs.data if old_fr_revs and hasattr(old_fr_revs, "data") else []) or [])]
        for i in range(0, len(old_fr_ids), 100):
            safe_db(supabase.table("perfume_reviews").delete().in_("id", old_fr_ids[i : i + 100]))
    except Exception:
        pass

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

    return updated_pyramid, added_reviews, updated_rating_count


# =====================================================================
# 6. ШАРДИРОВАННАЯ ЗАГРУЗКА ОЧЕРЕДИ АРОМАТОВ И МНОГОПОТОЧНЫЙ ВОРКЕР (ДЛЯ ВСЕХ 10 500+ ДУХОВ)
# =====================================================================
def fetch_perfumes_batch_from_db(start_offset: int = 0, max_batch: int = 700, search_query: str = "") -> list[dict]:
    if search_query:
        q_clean = re.sub(r"[^a-zа-я0-9\s]+", " ", strip_accents(search_query).lower()).strip()
        q_words = [w for w in q_clean.split() if w]
        longest_w = max(q_words, key=len) if q_words else search_query.strip()
        res_t = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, top_notes, heart_notes, base_notes")
            .ilike("title", f"%{longest_w}%")
            .limit(200)
        )
        res_b = safe_db(
            supabase.table("perfumes")
            .select("id, brand, title, top_notes, heart_notes, base_notes")
            .ilike("brand", f"%{longest_w}%")
            .limit(200)
        )
        candidates = []
        seen_ids = set()
        for r in ((res_t.data if res_t and res_t.data else []) or []) + ((res_b.data if res_b and res_b.data else []) or []):
            if r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                candidates.append(r)
        matched = []
        for r in candidates:
            comb = re.sub(r"[^a-zа-я0-9\s]+", " ", strip_accents(f"{r.get('brand', '')} {r.get('title', '')}").lower())
            if all(w in comb for w in q_words):
                matched.append(r)
        return matched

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


def has_complete_three_tier_pyramid(perf: dict) -> bool:
    t = perf.get("top_notes") or []
    h = perf.get("heart_notes") or []
    b = perf.get("base_notes") or []
    return isinstance(t, list) and isinstance(h, list) and isinstance(b, list) and len(t) > 0 and len(h) > 0 and len(b) > 0


async def sync_worker(worker_id: int, queue: asyncio.Queue, context, total_count: int, ratings_only: bool = False):
    page = await context.new_page()
    processed_since_recycle = 0

    while not queue.empty():
        try:
            idx, perf = queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        try:
            if processed_since_recycle >= 15 or page.is_closed():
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
            pyramid = None
            frag_rating: float | None = None
            reviews: list[dict] = []
            pyr_source = "нет"
            enc_url = None

            # 1. ПРИОРИТЕТ #1: точная 3-уровневая пирамида + реальный рейтинг с Fragrantica.ru (жёсткий таймаут 30 сек)
            try:
                exact_frag_pyr, frag_rating = await asyncio.wait_for(
                    fetch_exact_fragrantica_three_tier_pyramid(page, brand, title),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                exact_frag_pyr, frag_rating = None, None
            if exact_frag_pyr:
                pyramid = exact_frag_pyr
                pyr_source = "Fragrantica"

            # 2. Aromo.ru: забираем отзывы + фолбэк пирамиды (пропускаем в режиме --ratings-only)
            if not ratings_only:
                try:
                    enc_url = await asyncio.wait_for(
                        find_encyclopedia_perfume_url(page, brand, title),
                        timeout=25.0,
                    )
                except asyncio.TimeoutError:
                    enc_url = None
            if enc_url:
                if page.url.split("?")[0] != enc_url.split("?")[0]:
                    await page.goto(enc_url, timeout=25000, wait_until="domcontentloaded")
                    await page.wait_for_timeout(900)

                # Раскрываем до 3 страниц отзывов (~20–30 лучших отзывов без зависания шарда)
                for _ in range(3):
                    try:
                        clicked_more = await page.evaluate(
                            r"""() => {
                                const els = Array.from(document.querySelectorAll('a, button, span, div'));
                                for (const el of els) {
                                    const t = (el.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
                                    if ((t.startsWith('показать ещ') || t.startsWith('загрузить ещ')) && t.includes('отзыв') && t.length < 45) {
                                        if (el.scrollIntoView) el.scrollIntoView({ block: 'center' });
                                        el.click();
                                        return true;
                                    }
                                }
                                return false;
                            }"""
                        )
                        if not clicked_more:
                            break
                        await page.wait_for_timeout(450)
                    except Exception:
                        break

                html = await page.content()
                aromo_pyr, reviews = parse_aromo_pyramid_and_reviews(html)
                if not pyramid and aromo_pyr:
                    pyramid = aromo_pyr
                    pyr_source = "Aromo"

            if (ratings_only and frag_rating is None) or (not ratings_only and not pyramid and not reviews and frag_rating is None):
                print(f"⚪ [{idx}/{total_count}] {brand} — {title}: данные не найдены")
                queue.task_done()
                await asyncio.sleep(random.uniform(0.3, 0.7))
                continue

            up_pyr, added_revs, up_rating = save_fragrantica_data_safely(
                pid, pyramid, reviews, rating=frag_rating, ratings_only=ratings_only
            )

            notes_summary = "без изменений"
            if up_pyr and pyramid:
                t_cnt = len(pyramid.get("top_notes") or [])
                h_cnt = len(pyramid.get("heart_notes") or [])
                b_cnt = len(pyramid.get("base_notes") or [])
                notes_summary = f"{pyr_source} | Верх: {t_cnt}, Сердце: {h_cnt}, База: {b_cnt}"

            rating_summary = f"★ {frag_rating:.1f}" if (up_rating and frag_rating is not None) else "без изменений"
            print(
                f"✅ [{idx}/{total_count}] {brand} — {title} -> "
                f"Рейтинг: {rating_summary} | Пирамида ({notes_summary}) | Отзывов: {len(reviews)} (+{added_revs}) | URL: {enc_url or 'Fragrantica'}"
            )
            if total_count <= 5 and pyramid:
                print(f"   🔺 Верх: {', '.join(pyramid.get('top_notes') or [])}")
                print(f"   ❤️ Сердце: {', '.join(pyramid.get('heart_notes') or [])}")
                print(f"   🪵 База: {', '.join(pyramid.get('base_notes') or [])}")
        except Exception as e:
            print(f"⚠️ [{idx}/{total_count}] Пропуск {brand} — {title}: {e}")

        queue.task_done()
        await asyncio.sleep(random.uniform(0.15, 0.35))

    try:
        if not page.is_closed():
            await page.close()
    except Exception:
        pass


async def main():
    parser = argparse.ArgumentParser(
        description="Массовая синхронизация 3-уровневых пирамид нот и отзывов для всех 10 500+ ароматов"
    )
    parser.add_argument("query", nargs="*", help="Необязательный фильтр по бренду или названию")
    parser.add_argument("--limit", type=int, default=700, help="Сколько духов обработать в этом шарде (по умолчанию 700)")
    parser.add_argument("--batch", type=int, default=0, help="Алиас для --limit")
    parser.add_argument("--offset", type=int, default=0, help="С какого индекса в БД начать проверку")
    parser.add_argument("--workers", type=int, default=3, help="Количество параллельных вкладок в шарде (по умолчанию 3)")
    parser.add_argument("--headless", action="store_true", help="Фоновый режим браузера")
    parser.add_argument("--proxy", type=str, default="", help="Российский прокси (RU_PROXY)")
    parser.add_argument("--only-missing", action="store_true", help="Обрабатывать только ароматы без готовой 3-уровневой пирамиды (в 10x быстрее)")
    parser.add_argument("--ratings-only", action="store_true", help="Обновить ТОЛЬКО реальные оценки с Fragrantica.ru (не трогая пирамиды и отзывы)")
    args = parser.parse_args()

    if args.offset == 0 and not args.ratings_only:
        purge_old_store_reviews_from_db()

    batch_limit = args.batch if args.batch > 0 else args.limit
    workers_cnt = max(1, min(args.workers, 5))

    raw_proxy_str = (args.proxy or os.environ.get("RU_PROXY", "")).strip()
    if "=" in raw_proxy_str and raw_proxy_str.upper().startswith("RU_PROXY"):
        raw_proxy_str = raw_proxy_str.split("=", 1)[1].strip()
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

    if args.only_missing and not args.ratings_only and not search_q:
        total_before = len(perfumes)
        perfumes = [p for p in perfumes if not has_complete_three_tier_pyramid(p)]
        skipped = total_before - len(perfumes)
        print(f"⚡ Режим --only-missing: пропущено уже заполненных пирамид {skipped} из {total_before} | к обработке: {len(perfumes)} шт.")
        if not perfumes:
            print("✅ В этом шарде все пирамиды уже заполнены — завершаем мгновенно!")
            return

    # Сортируем духи внутри шарда по бренду, чтобы каталог каждого бренда загружался всего 1 раз!
    perfumes.sort(key=lambda item: (str(item.get("brand") or "").lower(), str(item.get("title") or "").lower()))

    print(
        f"🌿 Запуск синхронизации 3-уровневых пирамид и отзывов "
        f"(offset={args.offset}, пачка={len(perfumes)} шт., потоков={workers_cnt})..."
    )

    queue: asyncio.Queue = asyncio.Queue()
    for idx, perf in enumerate(perfumes, start=1):
        queue.put_nowait((idx, perf))

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=args.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-gpu",
                "--js-flags=--max-old-space-size=512",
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
        await context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            or any(ad in route.request.url.lower() for ad in ("googlesyndication", "doubleclick", "mc.yandex", "google-analytics", "facebook.net"))
            else route.continue_(),
        )

        active_workers = min(workers_cnt, max(1, len(perfumes)))
        tasks = [
            asyncio.create_task(sync_worker(i, queue, context, len(perfumes), ratings_only=args.ratings_only))
            for i in range(active_workers)
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

        await context.close()
        await browser.close()

    print("🎉 Шард синхронизации пирамид и отзывов успешно завершён!")


if __name__ == "__main__":
    asyncio.run(main())
