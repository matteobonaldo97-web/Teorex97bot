import html
import json
import os
import random
import time
from urllib.parse import quote_plus
import requests

DISCOGS_TOKEN = os.environ["DISCOGS_TOKEN"].strip()
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

BASE_URL = "https://api.discogs.com"
HEADERS = {
    "Authorization": f"Discogs token={DISCOGS_TOKEN}",
    "User-Agent": "PersonalDiggingRadar/1.1 +https://github.com",
}


def discogs_get(path: str, params: dict | None = None, pause: float = 1.2):
    url = f"{BASE_URL}{path}"
    for attempt in range(3):
        resp = requests.get(url, headers=HEADERS, params=params, timeout=25)
        if resp.status_code == 429:
            wait = 15 * (attempt + 1)
            time.sleep(wait)
            continue
        resp.raise_for_status()
        time.sleep(pause)
        return resp.json()
    return {}


def load_json(filename: str, default):
    if not os.path.exists(filename):
        return default
    with open(filename, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(filename: str, data):
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, json=payload, timeout=20)
    resp.raise_for_status()


def build_seed_profile(seed_ids: list[int], target_styles: set[str]) -> dict:
    labels = {}
    style_counts = {}

    for rid in seed_ids[:15]:
        try:
            data = discogs_get(f"/releases/{rid}")
        except Exception:
            continue

        for lbl in data.get("labels", []):
            lid = lbl.get("id")
            lname = lbl.get("name", "")
            if lid and lname:
                labels[str(lid)] = lname

        for st in data.get("styles", []) + data.get("genres", []):
            if st in target_styles:
                style_counts[st] = style_counts.get(st, 0) + 1

    return {
        "labels": labels,
        "style_counts": style_counts,
    }


def compute_price_score(lowest_price, cfg: dict) -> float:
    market = cfg.get("market", {})
    ideal_max = market.get("ideal_max_price", 28.0)
    hard_max = market.get("hard_max_price")

    if not isinstance(lowest_price, (int, float)):
        return 0.5

    price = float(lowest_price)
    ideal_max = float(ideal_max) if ideal_max is not None else 28.0

    if price <= ideal_max:
        return 1.0

    if hard_max is not None:
        hard_max = float(hard_max)
        if price > hard_max:
            return 0.0
        span = max(hard_max - ideal_max, 1.0)
        return max(0.0, round(1.0 - ((price - ideal_max) / span), 3))

    # Se non c'è hard_max, scende gradualmente sopra ideal_max
    return max(0.1, round(1.0 - ((price - ideal_max) / max(ideal_max, 1.0)) * 0.7, 3))


def compute_score(release_detail: dict, cfg: dict, profile: dict) -> tuple[float, float, int, int]:
    community = release_detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(release_detail.get("year", 0) or 0)
    styles = set((release_detail.get("styles") or []) + (release_detail.get("genres") or []))
    lowest_price = release_detail.get("lowest_price")

    target_styles = set(cfg.get("styles", []))
    matched_styles = styles & target_styles

    # 1. Affinità stili
    style_score = min(1.0, len(matched_styles) / 2.0) if target_styles else 0.5

    # 2. Rapporto Want / Have
    ratio = (want / have) if have > 0 else float(want)
    min_ratio = float(cfg.get("scarcity", {}).get("min_want_have_ratio", 1.6))
    ratio_score = min(1.0, ratio / max(min_ratio * 2.0, 1.0))

    # 3. Fascia anni
    y_min = int(cfg.get("years", {}).get("min", 1991))
    y_max = int(cfg.get("years", {}).get("max", 2004))
    if y_min <= year <= y_max:
        era_score = 1.0
    elif abs(year - y_min) <= 2 or abs(year - y_max) <= 2:
        era_score = 0.5
    else:
        era_score = 0.0

    # 4. Convenienza prezzo
    price_score = compute_price_score(lowest_price, cfg)

    w = cfg.get("weights", {})
    total = (
        float(w.get("style_match", 0.35)) * style_score
        + float(w.get("ratio_score", 0.25)) * ratio_score
        + float(w.get("price_score", 0.25)) * price_score
        + float(w.get("era_match", 0.15)) * era_score
    )
    return round(total, 3), round(ratio, 2), have, want


def passes_hard_filters(detail: dict, cfg: dict, seed_label_ids: set[str]) -> bool:
    community = detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(detail.get("year", 0) or 0)
    num_for_sale = int(detail.get("num_for_sale", 0) or 0)
    lowest_price = detail.get("lowest_price")

    scarcity = cfg.get("scarcity", {})
    max_have = int(scarcity.get("max_have", 220))
    min_ratio = float(scarcity.get("min_want_have_ratio", 1.6))
    min_want = int(scarcity.get("min_want", 10))

    y_min = int(cfg.get("years", {}).get("min", 1991))
    y_max = int(cfg.get("years", {}).get("max", 2004))

    if year and not (y_min - 1 <= year <= y_max + 1):
        return False
    if have > max_have:
        return False
    if want < min_want:
        return False
    ratio = (want / have) if have > 0 else float(want)
    if ratio < min_ratio:
        return False

    discovery = cfg.get("discovery", {})
    if discovery.get("exclude_seed_labels", False):
        rel_label_ids = {str(l.get("id")) for l in detail.get("labels", []) if l.get("id")}
        if rel_label_ids & seed_label_ids:
            return False

    market = cfg.get("market", {})
    if market.get("require_for_sale", True):
        if num_for_sale < 1 or lowest_price is None:
            return False

    hard_max = market.get("hard_max_price")
    if hard_max is not None and isinstance(lowest_price, (int, float)):
        if float(lowest_price) > float(hard_max):
            return False

    return True


def format_alert(detail: dict, score: float, ratio: float, have: int, want: int) -> str:
    raw_title = detail.get("title", "Senza titolo")
    raw_labels = ", ".join(l.get("name", "") for l in detail.get("labels", [])[:2]) or "?"
    raw_styles = ", ".join((detail.get("styles") or [])[:4]) or "n/d"

    title = html.escape(raw_title)
    year = html.escape(str(detail.get("year", "?")))
    labels = html.escape(raw_labels)
    styles = html.escape(raw_styles)

    price = detail.get("lowest_price")
    for_sale = detail.get("num_for_sale", 0)
    url = detail.get("uri", "")
    yt_query = quote_plus(f"{raw_title} {raw_labels}")
    yt_url = f"https://www.youtube.com/results?search_query={yt_query}"

    price_str = f"da €{price:.2f} ({for_sale} in vendita)" if isinstance(price, (int, float)) else "non indicato"

    return (
        f"🔥 <b>MINA RILEVATA</b> — Match <b>{int(score * 100)}%</b>\n"
        f"💿 <b>{title}</b> ({year})\n"
        f"🏷️ Label: {labels}\n"
        f"🎛️ Stili: {styles}\n"
        f"📊 Have: {have} | Want: {want} (Ratio: <b>{ratio}x</b>)\n"
        f"💶 Prezzo minimo: {price_str}\n"
        f"🎧 <a href=\"{yt_url}\">Cerca su YouTube</a> | "
        f"<a href=\"{url}\">Apri su Discogs</a>"
    )


def main():
    cfg = load_json("config.json", {})
    seen = set(load_json("seen_ids.json", []))
    seed_ids = cfg.get("seed_release_ids", [])
    target_styles = set(cfg.get("styles", []))
    styles_list = list(cfg.get("styles", []))

    profile = build_seed_profile(seed_ids, target_styles)
    seed_label_ids = set(profile["labels"].keys())

    discovery = cfg.get("discovery", {})
    open_share = float(discovery.get("open_catalog_share", 0.70))
    exclude_seed_labels = bool(discovery.get("exclude_seed_labels", False))

    y_min = int(cfg.get("years", {}).get("min", 1991))
    y_max = int(cfg.get("years", {}).get("max", 2004))

    candidate_ids: list[int] = []

    # Ricerca aperta su catalogo Discogs (stili + anni + formato Vinyl)
    open_queries = max(3, int(round(8 * open_share)))
    shuffled_styles = styles_list[:]
    random.shuffle(shuffled_styles)

    for st in shuffled_styles[:open_queries]:
        yr = random.randint(y_min, y_max)
        pg = random.randint(1, 5)
        try:
            res = discogs_get(
                "/database/search",
                params={
                    "type": "release",
                    "format": "Vinyl",
                    "style": st,
                    "year": yr,
                    "per_page": 10,
                    "page": pg,
                },
            )
            for item in res.get("results", []):
                rid = item.get("id")
                if rid and int(rid) not in seen:
                    candidate_ids.append(int(rid))
        except Exception:
            continue

    # Quota residua sulle label seed (solo se non escluse)
    if not exclude_seed_labels and open_share < 0.99:
        label_slots = max(1, int(round(6 * (1.0 - open_share))))
        for label_id in list(seed_label_ids)[:label_slots]:
            try:
                res = discogs_get(f"/labels/{label_id}/releases", params={"per_page": 12, "page": 1})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    candidate_ids = list(dict.fromkeys(candidate_ids))[:40]

    alerts_sent = 0
    max_alerts = int(cfg.get("max_alerts_per_run", 5))
    min_score = float(cfg.get("min_alert_score", 0.62))

    for rid in candidate_ids:
        if rid in seen:
            continue
        try:
            detail = discogs_get(f"/releases/{rid}")
        except Exception:
            continue

        seen.add(rid)

        if not passes_hard_filters(detail, cfg, seed_label_ids):
            continue

        score, ratio, have, want = compute_score(detail, cfg, profile)
        if score >= min_score and alerts_sent < max_alerts:
            msg = format_alert(detail, score, ratio, have, want)
            send_telegram(msg)
            alerts_sent += 1

    save_json("seen_ids.json", sorted(seen))


if __name__ == "__main__":
    main()
