import html
import json
import os
import random
import re
import time
from urllib.parse import quote_plus
import requests

DISCOGS_TOKEN = os.environ["DISCOGS_TOKEN"].strip()
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

BASE_URL = "https://api.discogs.com"
HEADERS = {
    "Authorization": f"Discogs token={DISCOGS_TOKEN}",
    "User-Agent": "PersonalDiggingRadar/2.1 +https://github.com",
}

POSITIVE_KEYWORDS = [
    "hidden gem",
    "killer",
    "must have",
    "great pressing",
    "deep",
    "hypnotic",
    "dub",
    "acid",
    "raw",
    "underground",
    "underrated",
    "anthem",
]


def discogs_get(path: str, params: dict | None = None, pause: float = 1.05):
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


def normalize_release_key(title: str, artists: list[str]) -> str:
    artist_str = " ".join(artists).lower()
    artist_str = re.sub(r"\(\d+\)", "", artist_str)
    artist_str = re.sub(r"[^a-z0-9]+", " ", artist_str).strip()
    title_str = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return f"{artist_str}::{title_str}"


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


def resolve_discogs_username(configured_username: str) -> str:
    if configured_username and configured_username.strip():
        return configured_username.strip()
    try:
        ident = discogs_get("/oauth/identity")
        return str(ident.get("username") or "").strip()
    except Exception:
        return ""


def fetch_wantlist_profile(cfg: dict) -> dict:
    wl_cfg = cfg.get("wantlist", {})
    empty_profile = {
        "wanted_release_ids": set(),
        "wanted_master_ids": set(),
        "wanted_keys": set(),
        "styles": {},
        "labels": {},
        "label_ids": {},
        "artists": {},
    }
    if not wl_cfg.get("enabled", True):
        return empty_profile

    username = resolve_discogs_username(wl_cfg.get("username", ""))
    if not username:
        return empty_profile

    max_items = int(wl_cfg.get("max_items", 300))
    wanted_rids: set[int] = set()
    wanted_mids: set[int] = set()
    wanted_keys: set[str] = set()
    styles_count: dict[str, int] = {}
    labels_count: dict[str, int] = {}
    label_ids: dict[str, str] = {}
    artists_count: dict[str, int] = {}

    page = 1
    fetched = 0
    while fetched < max_items:
        per_page = min(50, max_items - fetched)
        try:
            data = discogs_get(
                f"/users/{username}/wants",
                params={"page": page, "per_page": per_page},
            )
        except Exception:
            break

        wants = data.get("wants") or []
        if not wants:
            break

        for item in wants:
            fetched += 1
            rid = item.get("id")
            if rid:
                wanted_rids.add(int(rid))

            basic = item.get("basic_information") or {}
            mid = basic.get("master_id")
            if mid:
                wanted_mids.add(int(mid))

            art_names = [a.get("name", "") for a in (basic.get("artists") or []) if a.get("name")]
            key = normalize_release_key(basic.get("title", ""), art_names)
            if key != "::":
                wanted_keys.add(key)

            for st in (basic.get("styles") or []) + (basic.get("genres") or []):
                if st:
                    styles_count[st] = styles_count.get(st, 0) + 1

            for lbl in basic.get("labels") or []:
                lname = lbl.get("name")
                lid = lbl.get("id")
                if lname:
                    labels_count[lname] = labels_count.get(lname, 0) + 1
                if lid and lname:
                    label_ids[str(lid)] = lname

            for art in basic.get("artists") or []:
                aname = art.get("name")
                if aname and aname.lower() not in {"various", "unknown artist"}:
                    artists_count[aname] = artists_count.get(aname, 0) + 1

        pagination = data.get("pagination") or {}
        if page >= int(pagination.get("pages", 1) or 1):
            break
        page += 1

    return {
        "wanted_release_ids": wanted_rids,
        "wanted_master_ids": wanted_mids,
        "wanted_keys": wanted_keys,
        "styles": styles_count,
        "labels": labels_count,
        "label_ids": label_ids,
        "artists": artists_count,
    }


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
    artists = {}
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

        for art in data.get("artists", []):
            aid = art.get("id")
            aname = art.get("name", "")
            if aid and aname and aname.lower() not in {"various", "unknown artist"}:
                artists[str(aid)] = aname

        for st in data.get("styles", []) + data.get("genres", []):
            if st in target_styles:
                style_counts[st] = style_counts.get(st, 0) + 1

    return {
        "labels": labels,
        "artists": artists,
        "style_counts": style_counts,
    }


def is_best_deal(lowest_price, cfg: dict) -> bool:
    if not isinstance(lowest_price, (int, float)):
        return False
    price = float(lowest_price)
    ideal_max = float(cfg.get("market", {}).get("ideal_max_price", 22.0) or 22.0)
    discount_ratio = float(cfg.get("market", {}).get("best_deal_discount_ratio", 0.30))
    reference_price = ideal_max * 1.35
    return price <= reference_price * (1.0 - discount_ratio)


def compute_price_score(lowest_price, cfg: dict) -> float:
    market = cfg.get("market", {})
    ideal_max = float(market.get("ideal_max_price", 22.0) or 22.0)
    hard_max = float(market.get("hard_max_price", 35.0) or 35.0)

    if not isinstance(lowest_price, (int, float)):
        return 0.0

    price = float(lowest_price)
    if price > hard_max:
        return 0.0
    if price <= ideal_max:
        base = 1.0
    else:
        span = max(hard_max - ideal_max, 1.0)
        base = max(0.0, 1.0 - ((price - ideal_max) / span))

    if is_best_deal(lowest_price, cfg):
        base = min(1.0, base + 0.15)
    return round(base, 3)


def compute_format_score(release_detail: dict, cfg: dict) -> float:
    fmt_pref = cfg.get("format_preference", {})
    vinyl_score = float(fmt_pref.get("vinyl_score", 1.0))
    non_vinyl_score = float(fmt_pref.get("non_vinyl_score", 0.55))
    formats = release_detail.get("formats") or []
    format_names = {str(f.get("name", "")).lower() for f in formats}
    return vinyl_score if "vinyl" in format_names else non_vinyl_score


def compute_hybrid_score(release_detail: dict, cfg: dict) -> float:
    hy_cfg = cfg.get("hybrid_preference", {})
    if not hy_cfg.get("prefer_multi_style", True):
        return 0.5

    min_st = int(hy_cfg.get("min_styles_for_bonus", 2))
    styles_only = [s for s in (release_detail.get("styles") or []) if s]
    genres_only = [g for g in (release_detail.get("genres") or []) if g and g != "Electronic"]
    total_tags = len(set(styles_only + genres_only))

    if total_tags >= min_st + 1:
        return 1.0
    if total_tags >= min_st:
        return 0.85
    if total_tags == 1:
        return 0.30
    return 0.15


def extract_text_signals(release_detail: dict) -> tuple[float, list[str]]:
    parts = [
        str(release_detail.get("title") or ""),
        str(release_detail.get("notes") or ""),
    ]
    for tr in (release_detail.get("tracklist") or [])[:12]:
        if tr.get("title"):
            parts.append(str(tr.get("title")))
    corpus = " ".join(parts).lower()

    hits: list[str] = []
    for kw in POSITIVE_KEYWORDS:
        if re.search(r"\b" + re.escape(kw) + r"\b", corpus):
            hits.append(kw)

    if not hits:
        return 0.35, []
    return min(1.0, round(0.45 + 0.18 * len(hits), 3)), hits[:3]


def compute_taste_score(release_detail: dict, wl_profile: dict, seed_profile: dict) -> float:
    seed_styles = seed_profile.get("style_counts") or {}
    wl_styles = wl_profile.get("styles") or {}
    seed_labels = set((seed_profile.get("labels") or {}).values())
    seed_artists = set((seed_profile.get("artists") or {}).values())
    wl_labels = set((wl_profile.get("labels") or {}).keys())
    wl_artists = set((wl_profile.get("artists") or {}).keys())

    combined_styles = dict(seed_styles)
    for k, v in wl_styles.items():
        combined_styles[k] = combined_styles.get(k, 0) + min(v, 3)

    rel_styles = (release_detail.get("styles") or []) + (release_detail.get("genres") or [])
    rel_labels = [l.get("name", "") for l in (release_detail.get("labels") or []) if l.get("name")]
    rel_artists = [a.get("name", "") for a in (release_detail.get("artists") or []) if a.get("name")]

    points = 0.0
    if combined_styles and rel_styles:
        max_st = max(combined_styles.values())
        st_hits = sum(combined_styles.get(s, 0) for s in rel_styles)
        if st_hits > 0:
            points += min(0.45, (st_hits / max(max_st * 1.8, 1.0)) * 0.30 + 0.15)

    # Premia label e artisti sconosciuti rispetto ai seed e alla wantlist
    if rel_labels and not (set(rel_labels) & (seed_labels | wl_labels)):
        points += 0.25
    if rel_artists and not (set(rel_artists) & (seed_artists | wl_artists)):
        points += 0.25

    return min(1.0, round(points, 3))


def compute_score(
    release_detail: dict, cfg: dict, profile: dict, wl_profile: dict
) -> tuple[float, float, int, int, list[str]]:
    community = release_detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(release_detail.get("year", 0) or 0)
    styles = set((release_detail.get("styles") or []) + (release_detail.get("genres") or []))
    lowest_price = release_detail.get("lowest_price")
    num_for_sale = int(release_detail.get("num_for_sale", 0) or 0)

    target_styles = set(cfg.get("styles", []))
    matched_styles = styles & target_styles

    # 1. Occhio specifico sui tuoi stili, ma senza azzerare altri generi interessanti
    base_style = min(1.0, len(matched_styles) / 1.5) if target_styles else 0.5
    style_score = min(1.0, (0.35 if not matched_styles else base_style) + (0.15 if len(matched_styles) >= 2 else 0.0))

    # 2. Ibridazione
    hybrid_score = compute_hybrid_score(release_detail, cfg)

    # 3. Rarità estrema: surplus Want - Have (target +100 / +200) e ratio
    surplus = want - have
    target_surplus = float(cfg.get("scarcity", {}).get("target_want_surplus", 200))
    ratio = (want / have) if have > 0 else float(want)
    surplus_score = min(1.0, max(0.0, surplus / max(target_surplus, 1.0)))
    ratio_score = min(1.0, 0.5 * surplus_score + 0.5 * min(1.0, ratio / 4.0))
    if 0 < num_for_sale <= 2:
        ratio_score = min(1.0, ratio_score + 0.12)

    # 4. Fascia anni
    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))
    if y_min <= year <= y_max:
        era_score = 1.0
    elif year and (abs(year - y_min) <= 3 or abs(year - y_max) <= 3):
        era_score = 0.5
    else:
        era_score = 0.2

    price_score = compute_price_score(lowest_price, cfg)
    format_score = compute_format_score(release_detail, cfg)
    taste_score = compute_taste_score(release_detail, wl_profile, profile)
    text_score, text_hits = extract_text_signals(release_detail)

    w = cfg.get("weights", {})
    total = (
        float(w.get("style_match", 0.16)) * style_score
        + float(w.get("hybrid_match", 0.14)) * hybrid_score
        + float(w.get("ratio_score", 0.28)) * ratio_score
        + float(w.get("taste_match", 0.12)) * taste_score
        + float(w.get("price_score", 0.16)) * price_score
        + float(w.get("text_signal", 0.06)) * text_score
        + float(w.get("era_match", 0.04)) * era_score
        + float(w.get("format_match", 0.04)) * format_score
    )
    return round(total, 3), round(ratio, 2), have, want, text_hits


def passes_hard_filters(detail: dict, cfg: dict, wl_profile: dict, session_keys: set[str]) -> bool:
    rid = detail.get("id")
    mid = detail.get("master_id")
    wl_cfg = cfg.get("wantlist", {})
    if wl_cfg.get("skip_already_wanted", True):
        if rid and int(rid) in wl_profile.get("wanted_release_ids", set()):
            return False
        if mid and int(mid) in wl_profile.get("wanted_master_ids", set()):
            return False

    art_names = [a.get("name", "") for a in (detail.get("artists") or []) if a.get("name")]
    key = normalize_release_key(detail.get("title", ""), art_names)
    if key != "::":
        if wl_cfg.get("skip_already_wanted", True) and key in wl_profile.get("wanted_keys", set()):
            return False
        if key in session_keys:
            return False

    rel_styles = {str(s).strip().lower() for s in (detail.get("styles") or [])}
    excluded = {str(s).strip().lower() for s in (cfg.get("excluded_styles") or [])}
    if rel_styles & excluded:
        return False

    community = detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(detail.get("year", 0) or 0)
    num_for_sale = int(detail.get("num_for_sale", 0) or 0)
    lowest_price = detail.get("lowest_price")

    scarcity = cfg.get("scarcity", {})
    max_have = int(scarcity.get("max_have", 100))
    min_want_above_have = int(scarcity.get("min_want_above_have", 100))
    min_ratio = float(scarcity.get("min_want_have_ratio", 2.0))
    ultra_rare_max_have = int(scarcity.get("ultra_rare_max_have", 35))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    if year and not (y_min - 2 <= year <= y_max + 2):
        return False
    if have > max_have:
        return False
    if (want - have) < min_want_above_have:
        return False

    ratio = (want / have) if have > 0 else float(want)
    if ratio < min_ratio:
        return False

    qual = cfg.get("quality", {})
    min_rating_avg = float(qual.get("min_rating_avg", 4.0))
    min_rating_count = int(qual.get("min_rating_count", 10))
    rating_obj = community.get("rating") or {}
    rating_avg = rating_obj.get("average")
    rating_count = int(rating_obj.get("count") or 0)

    is_ultra_rare = (have <= ultra_rare_max_have) and ((want - have) >= min_want_above_have)
    if isinstance(rating_avg, (int, float)) and rating_avg > 0 and not is_ultra_rare:
        if rating_count >= min_rating_count and float(rating_avg) < min_rating_avg:
            return False

    market = cfg.get("market", {})
    max_for_sale = market.get("max_for_sale")
    if market.get("require_for_sale", True):
        if num_for_sale < 1 or lowest_price is None:
            return False
    if max_for_sale is not None and num_for_sale > int(max_for_sale):
        return False

    hard_max = market.get("hard_max_price", 35)
    if hard_max is not None and isinstance(lowest_price, (int, float)):
        if float(lowest_price) > float(hard_max):
            return False

    if key != "::":
        session_keys.add(key)
    return True


def format_alert(
    detail: dict, score: float, ratio: float, have: int, want: int, text_hits: list[str], cfg: dict
) -> str:
    raw_title = detail.get("title", "Senza titolo")
    raw_labels = ", ".join(l.get("name", "") for l in detail.get("labels", [])[:2]) or "?"
    raw_styles = ", ".join((detail.get("styles") or [])[:5]) or "n/d"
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

    deal_badge = " · 💎 <b>BEST DEAL</b>" if is_best_deal(price, cfg) else ""
    price_str = f"da €{price:.2f} ({for_sale} in vendita){deal_badge}"

    rating_obj = (detail.get("community") or {}).get("rating") or {}
    r_avg = rating_obj.get("average")
    r_cnt = int(rating_obj.get("count") or 0)
    rating_str = f"⭐ {float(r_avg):.2f}/5 ({r_cnt} voti)" if isinstance(r_avg, (int, float)) and r_cnt > 0 else "⭐ n/d"

    surplus = want - have
    signals_line = f"🔎 Segnali: <i>{html.escape(', '.join(text_hits))}</i>\n" if text_hits else ""

    return (
        f"🔥 <b>MINA RARA</b> — Match <b>{int(score * 100)}%</b>\n"
        f"💿 <b>{title}</b> ({year}) · <i>{fmt}</i>\n"
        f"🏷️ Label: {labels}\n"
        f"🎛️ Stili: {styles}\n"
        f"📊 Have: {have} | Want: {want} (<b>+{surplus}</b>, Ratio: <b>{ratio}x</b>) · {rating_str}\n"
        f"💶 Mercato: {price_str}\n"
        f"{signals_line}"
        f"🎧 <a href=\"{yt_url}\">Cerca su YouTube</a> | "
        f"<a href=\"{url}\">Apri su Discogs</a>"
    )


def main():
    cfg = load_json("config.json", {})
    seen_raw = load_json("seen_ids.json", [])
    seen = {int(x) for x in seen_raw if str(x).isdigit()}

    raw_seed_ids = cfg.get("seed_release_ids", [])
    master_ids = cfg.get("seed_master_ids", [])
    seed_ids = resolve_seed_release_ids(raw_seed_ids, master_ids)

    target_styles = set(cfg.get("styles", []))
    styles_list = list(cfg.get("styles", []))

    wl_profile = fetch_wantlist_profile(cfg)
    wanted_mids = wl_profile.get("wanted_master_ids", set())
    profile = build_seed_profile(seed_ids, target_styles)

    discovery = cfg.get("discovery", {})
    seed_artist_q = int(discovery.get("seed_artist_queries", 2))
    seed_label_q = int(discovery.get("seed_label_queries", 2))
    style_q = int(discovery.get("targeted_style_queries", 6))
    wl_label_q = int(discovery.get("wantlist_label_queries", 2))
    combo_q = int(cfg.get("hybrid_preference", {}).get("combo_search_queries", 5))
    max_candidates = int(discovery.get("max_candidates_per_run", 70))

    vinyl_search_share = float(cfg.get("format_preference", {}).get("vinyl_search_share", 0.85))
    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    # Deduplica preventiva su ID, master_id e chiave artista+titolo già nella coda
    candidate_ids: list[int] = []
    queued_keys: set[str] = set()

    def add_search_results(results: list[dict]):
        for item in results:
            rid = item.get("id")
            if not rid:
                continue
            rid_int = int(rid)
            if rid_int in seen or rid_int in candidate_ids:
                continue
            mid = item.get("master_id")
            if mid and int(mid) in wanted_mids:
                continue
            item_title = item.get("title", "")
            key = normalize_release_key(item_title, [])
            if key != "::" and key in queued_keys:
                continue
            candidate_ids.append(rid_int)
            if key != "::":
                queued_keys.add(key)

    # 1. Ricerche incrociate multi-genere
    if len(styles_list) >= 2 and combo_q > 0:
        for _ in range(combo_q):
            s1, s2 = random.sample(styles_list, 2)
            yr = random.randint(y_min, y_max)
            pg = random.randint(1, 5)
            params = {"type": "release", "style": [s1, s2], "year": yr, "per_page": 10, "page": pg}
            if random.random() < vinyl_search_share:
                params["format"] = "Vinyl"
            try:
                res = discogs_get("/database/search", params=params)
                add_search_results(res.get("results", []))
            except Exception:
                continue

    # 2. Ricerca per singolo stile su tutto lo spettro configurato
    for _ in range(style_q):
        st = random.choice(styles_list)
        yr = random.randint(y_min, y_max)
        pg = random.randint(1, 6)
        params = {"type": "release", "style": st, "year": yr, "per_page": 12, "page": pg}
        if random.random() < vinyl_search_share:
            params["format"] = "Vinyl"
        try:
            res = discogs_get("/database/search", params=params)
            add_search_results(res.get("results", []))
        except Exception:
            continue

    # 3. Artisti delle reference
    seed_artist_ids = list(profile.get("artists", {}).keys())
    if seed_artist_ids and seed_artist_q > 0:
        random.shuffle(seed_artist_ids)
        for aid in seed_artist_ids[:seed_artist_q]:
            try:
                res = discogs_get(f"/artists/{aid}/releases", params={"per_page": 20, "page": 1})
                for item in res.get("releases", []):
                    rid = item.get("main_release") or item.get("id")
                    yr = int(item.get("year") or 0)
                    if rid and int(rid) not in seen and int(rid) not in candidate_ids:
                        if yr == 0 or (y_min - 2 <= yr <= y_max + 2):
                            candidate_ids.append(int(rid))
            except Exception:
                continue

    # 4. Etichette dei seed + Wantlist
    label_pool = list(profile.get("labels", {}).keys())
    if label_pool and seed_label_q > 0:
        random.shuffle(label_pool)
        for lid in label_pool[:seed_label_q]:
            try:
                pg = random.randint(1, 3)
                res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 12, "page": pg})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen and int(rid) not in candidate_ids:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    wl_label_ids = list(wl_profile.get("label_ids", {}).keys())
    if wl_label_ids and wl_label_q > 0:
        random.shuffle(wl_label_ids)
        for lid in wl_label_ids[:wl_label_q]:
            try:
                pg = random.randint(1, 3)
                res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 12, "page": pg})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen and int(rid) not in candidate_ids:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    random.shuffle(candidate_ids)
    candidate_ids = list(dict.fromkeys(candidate_ids))[:max_candidates]

    session_keys: set[str] = set()
    scored_hits: list[tuple[float, dict, float, int, int, list[str]]] = []
    max_alerts = int(cfg.get("max_alerts_per_run", 4))
    min_score = float(cfg.get("min_alert_score", 0.50))

    for rid in candidate_ids:
        if rid in seen:
            continue
        try:
            detail = discogs_get(f"/releases/{rid}")
        except Exception:
            continue

        seen.add(rid)

        if not passes_hard_filters(detail, cfg, wl_profile, session_keys):
            continue

        score, ratio, have, want, text_hits = compute_score(detail, cfg, profile, wl_profile)
        if score >= min_score:
            scored_hits.append((score, detail, ratio, have, want, text_hits))

    scored_hits.sort(key=lambda x: x[0], reverse=True)
    sent_keys: set[str] = set()
    sent_count = 0
    for score, detail, ratio, have, want, text_hits in scored_hits:
        art_names = [a.get("name", "") for a in (detail.get("artists") or []) if a.get("name")]
        key = normalize_release_key(detail.get("title", ""), art_names)
        if key != "::" and key in sent_keys:
            continue
        msg = format_alert(detail, score, ratio, have, want, text_hits, cfg)
        send_telegram(msg)
        if key != "::":
            sent_keys.add(key)
        sent_count += 1
        if sent_count >= max_alerts:
            break

    save_json("seen_ids.json", sorted(seen))


if __name__ == "__main__":
    main()
