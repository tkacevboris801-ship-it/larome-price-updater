import json
import os
import re
import sys
import time
from collections import defaultdict

import boto3
from botocore.config import Config
from supabase import ClientOptions, create_client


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
    return s


SUPABASE_URL = _clean_env_url(os.environ.get("SUPABASE_URL"))
SUPABASE_KEY = _clean_env_key(os.environ.get("SUPABASE_KEY"))

YC_BUCKET = os.environ.get("YC_BUCKET", "sillage-club").strip().strip('"').strip("'")
YC_ACCESS_KEY_ID = os.environ.get("YC_ACCESS_KEY_ID", "").strip().strip('"').strip("'")
YC_SECRET_ACCESS_KEY = os.environ.get("YC_SECRET_ACCESS_KEY", "").strip().strip('"').strip("'")
YC_ENDPOINT_URL = os.environ.get("YC_ENDPOINT_URL", "https://storage.yandexcloud.net").strip()

# Временно скрытые магазины (до подключения официальных YML-фидов)
HIDDEN_STORES = {"Оренталь", "AllureParfum"}


def fetch_all_rows(client, table: str, select_cols: str, step: int = 1000, only_in_stock_prices: bool = False) -> list[dict]:
    all_rows: list[dict] = []
    seen_ids: set[str] = set()
    offset = 0

    while True:
        batch = None
        last_err = None
        for attempt in range(5):
            try:
                q = client.table(table).select(select_cols).order("id")
                if only_in_stock_prices:
                    q = q.neq("volume", "REVIEW").eq("is_in_stock", True).gt("price", 0)
                res = q.range(offset, offset + step - 1).execute()
                batch = (res.data if res and hasattr(res, "data") else []) or []
                break
            except Exception as e:
                last_err = e
                wait_sec = 1.5 * (attempt + 1)
                print(f"  [повтор {attempt + 1}/5 {table} offset={offset}] {e} -> ждём {wait_sec:.1f}с...")
                time.sleep(wait_sec)

        if batch is None:
            raise RuntimeError(f"Не удалось скачать пачку {table} (offset={offset}): {last_err}")

        if not batch:
            break

        for row in batch:
            rid = str(row.get("id") or "")
            if not rid or rid not in seen_ids:
                if rid:
                    seen_ids.add(rid)
                all_rows.append(row)

        if len(all_rows) % 5000 < step or len(batch) < step:
            print(f"  [{table}] загружено {len(all_rows)} записей...")

        if len(batch) < step:
            break
        offset += len(batch)

    return all_rows


def upload_to_yandex_bucket(local_path: str, object_key: str = "catalog_data.json") -> None:
    if not YC_ACCESS_KEY_ID or not YC_SECRET_ACCESS_KEY:
        raise RuntimeError(
            "Не заданы секреты YC_ACCESS_KEY_ID / YC_SECRET_ACCESS_KEY для загрузки в Yandex Object Storage!"
        )

    s3 = boto3.client(
        "s3",
        endpoint_url=YC_ENDPOINT_URL,
        aws_access_key_id=YC_ACCESS_KEY_ID,
        aws_secret_access_key=YC_SECRET_ACCESS_KEY,
        region_name="ru-central1",
        config=Config(signature_version="s3v4"),
    )

    with open(local_path, "rb") as f:
        s3.put_object(
            Bucket=YC_BUCKET,
            Key=object_key,
            Body=f,
            ContentType="application/json; charset=utf-8",
            CacheControl="no-cache, max-age=0",
        )
    print(f"☁️ Загружено в Yandex Object Storage: https://{YC_BUCKET}.website.yandexcloud.net/{object_key}")


def main() -> None:
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("❌ Не заданы SUPABASE_URL / SUPABASE_KEY", file=sys.stderr)
        sys.exit(1)

    t0 = time.time()
    client = create_client(
        SUPABASE_URL,
        SUPABASE_KEY,
        options=ClientOptions(postgrest_client_timeout=30),
    )

    print("1/4. Скачиваем все ароматы из Supabase (perfumes)...")
    perfumes = fetch_all_rows(
        client,
        "perfumes",
        "id,title,brand,image_url,concentration,top_notes,heart_notes,base_notes,rating,longevity,sillage,gender,price",
        step=1000,
    )

    print("2/4. Скачиваем актуальные цены в наличии (perfume_prices)...")
    raw_prices = fetch_all_rows(
        client,
        "perfume_prices",
        "id,perfume_id,store_name,volume,price,old_price,store_url,is_in_stock",
        step=1000,
        only_in_stock_prices=True,
    )

    # Фильтруем скрытые магазины и вычисляем честную минимальную цену по каждому аромату
    prices: list[dict] = []
    min_price_by_pid: dict[str, int] = defaultdict(int)
    for pr in raw_prices:
        st = str(pr.get("store_name") or "").strip()
        if st in HIDDEN_STORES:
            continue
        pid = str(pr.get("perfume_id") or "")
        pval = int(pr.get("price") or 0)
        if not pid or pval <= 0:
            continue
        prices.append(pr)
        cur = min_price_by_pid[pid]
        if cur == 0 or pval < cur:
            min_price_by_pid[pid] = pval

    # Гарантируем, что в catalog_data.json у ароматов без наличия price == 0 (никаких фантомных цен!)
    for p in perfumes:
        pid = str(p.get("id") or "")
        p["price"] = min_price_by_pid.get(pid, 0)

    payload = {
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(perfumes),
        "perfumes": perfumes,
        "prices": prices,
    }

    out_path = "catalog_data.json"
    print("3/4. Сохраняем catalog_data.json...")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    in_stock_count = sum(1 for p in perfumes if (p.get("price") or 0) > 0)
    print(
        f"   Файл готов: {out_path} ({size_mb:.2f} МБ | ароматов: {len(perfumes)} | "
        f"в наличии: {in_stock_count} | цен: {len(prices)})"
    )

    print("4/4. Загружаем catalog_data.json в бакет Yandex Cloud...")
    upload_to_yandex_bucket(out_path, "catalog_data.json")
    print(f"🎉 Готово за {time.time() - t0:.1f} сек!")


if __name__ == "__main__":
    main()
