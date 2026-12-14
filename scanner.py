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
    "User-Agent": "PersonalDiggingRadar/1.3 +https://github.com",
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


def resolve_seed_release_ids(seed_ids: list[int], master_ids: list[int]) -> list[int]:
    resolved = [int(x) for x in seed_ids if x]
    for mid in master_ids[:10]:
        try:
            mdata = discogs_get(f"/masters/{int(mid)}")
            main_rel = mdata.get("main_release")
            if main_rel:
                resolved.append(int(main_rel))
        except Exception:
            continue
    return list(dict.fromkeys(resolved))


def build_seed_profile(seed_ids: list[int], target_styles: set[str]) -> dict:
    labels = {}
    style_counts = {}

    for rid in seed_ids[:20]:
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
    ideal_max = market.get("ideal_max_price", 25.0)
    hard_max = market.get("hard_max_price")

    if not isinstance(lowest_price, (int, float)):
        return 0.7

    price = float(lowest_price)
    ideal_max = float(ideal_max) if ideal_max is not None else 25.0

    if price <= ideal_max:
        return 1.0

    if hard_max is not None:
        hard_max = float(hard_max)
        if price > hard_max:
            return 0.0
        span = max(hard_max - ideal_max, 1.0)
        return max(0.0, round(1.0 - ((price - ideal_max) / span), 3))

    return max(0.25, round(1.0 - ((price - ideal_max) / max(ideal_max * 2.0, 1.0)) * 0.6, 3))


def compute_format_score(release_detail: dict, cfg: dict) -> float:
    fmt_pref = cfg.get("format_preference", {})
    vinyl_score = float(fmt_pref.get("vinyl_score", 1.0))
    non_vinyl_score = float(fmt_pref.get("non_vinyl_score", 0.55))

    formats = release_detail.get("formats") or []
    format_names = {str(f.get("name", "")).lower() for f in formats}
    if "vinyl" in format_names:
        return vinyl_score
    return non_vinyl_score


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
    style_score = min(1.0, len(matched_styles) / 1.5) if target_styles else 0.5

    # 2. Rapporto Want / Have + bonus per pochissimi Have
    ratio = (want / have) if have > 0 else float(want)
    min_ratio = float(cfg.get("scarcity", {}).get("min_want_have_ratio", 1.2))
    base_ratio_score = min(1.0, ratio / max(min_ratio * 2.2, 1.0))
    scarcity_bonus = 0.15 if 0 < have <= 50 else (0.05 if have <= 120 else 0.0)
    ratio_score = min(1.0, base_ratio_score + scarcity_bonus)

    # 3. Fascia anni
    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))
    if y_min <= year <= y_max:
        era_score = 1.0
    elif year and (abs(year - y_min) <= 3 or abs(year - y_max) <= 3):
        era_score = 0.5
    else:
        era_score = 0.2

    # 4. Convenienza prezzo + preferenza formato (Vinile prioritario, CD se merita)
    price_score = compute_price_score(lowest_price, cfg)
    format_score = compute_format_score(release_detail, cfg)

    w = cfg.get("weights", {})
    total = (
        float(w.get("style_match", 0.30)) * style_score
        + float(w.get("ratio_score", 0.30)) * ratio_score
        + float(w.get("price_score", 0.15)) * price_score
        + float(w.get("era_match", 0.10)) * era_score
        + float(w.get("format_match", 0.15)) * format_score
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
    max_have = int(scarcity.get("max_have", 400))
    min_ratio = float(scarcity.get("min_want_have_ratio", 1.2))
    min_want = int(scarcity.get("min_want", 5))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    if year and not (y_min - 2 <= year <= y_max + 2):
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
    if market.get("require_for_sale", False):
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
    formats = ", ".join(f.get("name", "") for f in (detail.get("formats") or [])[:2]) or "?"

    title = html.escape(raw_title)
    year = html.escape(str(detail.get("year", "?")))
    labels = html.escape(raw_labels)
    styles = html.escape(raw_styles)
    fmt = html.escape(formats)

    price = detail.get("lowest_price")
    for_sale = int(detail.get("num_for_sale", 0) or 0)
    url = detail.get("uri", "")
    yt_query = quote_plus(f"{raw_title} {raw_labels}")
    yt_url = f"https://www.youtube.com/results?search_query={yt_query}"

    if isinstance(price, (int, float)) and for_sale > 0:
        price_str = f"da €{price:.2f} ({for_sale} in vendita)"
    elif for_sale > 0:
        price_str = f"{for_sale} in vendita (prezzo n/d)"
    else:
        price_str = "non disponibile su Discogs"

    return (
        f"🔥 <b>MINA RILEVATA</b> — Match <b>{int(score * 100)}%</b>\n"
        f"💿 <b>{title}</b> ({year}) · <i>{fmt}</i>\n"
        f"🏷️ Label: {labels}\n"
        f"🎛️ Stili: {styles}\n"
        f"📊 Have: {have} | Want: {want} (Ratio: <b>{ratio}x</b>)\n"
        f"💶 Mercato: {price_str}\n"
        f"🎧 <a href=\"{yt_url}\">Cerca su YouTube</a> | "
        f"<a href=\"{url}\">Apri su Discogs</a>"
    )


def main():
    cfg = load_json("config.json", {})
    seen = set(load_json("seen_ids.json", []))
    raw_seed_ids = cfg.get("seed_release_ids", [])
    master_ids = cfg.get("seed_master_ids", [])
    seed_ids = resolve_seed_release_ids(raw_seed_ids, master_ids)

    target_styles = set(cfg.get("styles", []))
    styles_list = list(cfg.get("styles", []))

    profile = build_seed_profile(seed_ids, target_styles)
    seed_label_ids = set(profile["labels"].keys())

    discovery = cfg.get("discovery", {})
    open_share = float(discovery.get("open_catalog_share", 0.75))
    exclude_seed_labels = bool(discovery.get("exclude_seed_labels", False))
    vinyl_search_share = float(cfg.get("format_preference", {}).get("vinyl_search_share", 0.80))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    candidate_ids: list[int] = []

    # Ricerca aperta sul catalogo Discogs: 80% vinile, 20% tutti i formati (per CD/rarità)
    open_queries = max(4, int(round(9 * open_share)))
    shuffled_styles = styles_list[:]
    random.shuffle(shuffled_styles)

    for st in shuffled_styles[:open_queries]:
        yr = random.randint(y_min, y_max)
        pg = random.randint(1, 8)
        search_params = {
            "type": "release",
            "style": st,
            "year": yr,
            "per_page": 10,
            "page": pg,
        }
        if random.random() < vinyl_search_share:
            search_params["format"] = "Vinyl"

        try:
            res = discogs_get("/database/search", params=search_params)
            for item in res.get("results", []):
                rid = item.get("id")
                if rid and int(rid) not in seen:
                    candidate_ids.append(int(rid))
        except Exception:
            continue

    # Quota sulle label collegate ai seed
    if not exclude_seed_labels and seed_label_ids:
        label_slots = max(2, int(round(8 * (1.0 - open_share))))
        shuffled_labels = list(seed_label_ids)
        random.shuffle(shuffled_labels)
        for label_id in shuffled_labels[:label_slots]:
            try:
                pg = random.randint(1, 3)
                res = discogs_get(f"/labels/{label_id}/releases", params={"per_page": 12, "page": pg})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    candidate_ids = list(dict.fromkeys(candidate_ids))[:45]

    alerts_sent = 0
    max_alerts = int(cfg.get("max_alerts_per_run", 6))
    min_score = float(cfg.get("min_alert_score", 0.58))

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
