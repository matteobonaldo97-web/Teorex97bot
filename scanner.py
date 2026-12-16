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
    "User-Agent": "PersonalDiggingRadar/1.6 +https://github.com",
}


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
        "styles": {},
        "labels": {},
        "label_ids": {},
        "artists": {},
        "artist_ids": {},
        "years": [],
    }
    if not wl_cfg.get("enabled", True):
        return empty_profile

    username = resolve_discogs_username(wl_cfg.get("username", ""))
    if not username:
        return empty_profile

    max_items = int(wl_cfg.get("max_items", 300))
    wanted_rids: set[int] = set()
    wanted_mids: set[int] = set()
    styles_count: dict[str, int] = {}
    labels_count: dict[str, int] = {}
    label_ids: dict[str, str] = {}
    artists_count: dict[str, int] = {}
    artist_ids: dict[str, str] = {}
    years_list: list[int] = []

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

            yr = int(basic.get("year") or 0)
            if 1980 <= yr <= 2015:
                years_list.append(yr)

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
                aid = art.get("id")
                if aname and aname.lower() not in {"various", "unknown artist"}:
                    artists_count[aname] = artists_count.get(aname, 0) + 1
                    if aid:
                        artist_ids[str(aid)] = aname

        pagination = data.get("pagination") or {}
        if page >= int(pagination.get("pages", 1) or 1):
            break
        page += 1

    return {
        "wanted_release_ids": wanted_rids,
        "wanted_master_ids": wanted_mids,
        "styles": styles_count,
        "labels": labels_count,
        "label_ids": label_ids,
        "artists": artists_count,
        "artist_ids": artist_ids,
        "years": years_list,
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

    for rid in seed_ids[:18]:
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


def compute_price_score(lowest_price, cfg: dict) -> float:
    market = cfg.get("market", {})
    ideal_max = float(market.get("ideal_max_price", 20.0) or 20.0)
    hard_max = market.get("hard_max_price", 30.0)

    if not isinstance(lowest_price, (int, float)):
        return 0.8

    price = float(lowest_price)
    if price <= ideal_max:
        return 1.0

    if hard_max is not None:
        hard_max = float(hard_max)
        if price > hard_max:
            return 0.0
        span = max(hard_max - ideal_max, 1.0)
        return max(0.0, round(1.0 - ((price - ideal_max) / span), 3))

    return max(0.2, round(1.0 - ((price - ideal_max) / max(ideal_max * 2.0, 1.0)) * 0.6, 3))


def compute_format_score(release_detail: dict, cfg: dict) -> float:
    fmt_pref = cfg.get("format_preference", {})
    vinyl_score = float(fmt_pref.get("vinyl_score", 1.0))
    non_vinyl_score = float(fmt_pref.get("non_vinyl_score", 0.55))

    formats = release_detail.get("formats") or []
    format_names = {str(f.get("name", "")).lower() for f in formats}
    if "vinyl" in format_names:
        return vinyl_score
    return non_vinyl_score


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
        return 0.8
    if total_tags == 1:
        return 0.25
    return 0.1


def compute_taste_score(release_detail: dict, wl_profile: dict, seed_profile: dict) -> float:
    wl_styles = wl_profile.get("styles") or {}
    wl_labels = wl_profile.get("labels") or {}
    wl_artists = wl_profile.get("artists") or {}
    seed_styles = seed_profile.get("style_counts") or {}

    # Attenuiamo i picchi eccessivi della wantlist così non schiacciano gli altri stili
    combined_styles = dict(seed_styles)
    for k, v in wl_styles.items():
        combined_styles[k] = combined_styles.get(k, 0) + min(v, 5)

    if not (combined_styles or wl_labels or wl_artists):
        return 0.5

    rel_styles = (release_detail.get("styles") or []) + (release_detail.get("genres") or [])
    rel_labels = [l.get("name", "") for l in (release_detail.get("labels") or []) if l.get("name")]
    rel_artists = [a.get("name", "") for a in (release_detail.get("artists") or []) if a.get("name")]

    points = 0.0
    if combined_styles and rel_styles:
        max_st = max(combined_styles.values())
        st_hits = sum(combined_styles.get(s, 0) for s in rel_styles)
        if st_hits > 0:
            points += min(0.55, (st_hits / max(max_st * 2.0, 1.0)) * 0.45 + 0.2)

    if wl_labels and rel_labels:
        max_lbl = max(wl_labels.values())
        lbl_hits = sum(wl_labels.get(l, 0) for l in rel_labels)
        if lbl_hits > 0:
            points += min(0.25, (lbl_hits / max(max_lbl, 1.0)) * 0.15 + 0.15)

    if wl_artists and rel_artists:
        art_hits = sum(1 for a in rel_artists if wl_artists.get(a, 0) > 0)
        if art_hits > 0:
            points += min(0.25, art_hits * 0.25)

    return min(1.0, round(points, 3))


def compute_score(
    release_detail: dict, cfg: dict, profile: dict, wl_profile: dict
) -> tuple[float, float, int, int]:
    community = release_detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(release_detail.get("year", 0) or 0)
    styles = set((release_detail.get("styles") or []) + (release_detail.get("genres") or []))
    lowest_price = release_detail.get("lowest_price")

    target_styles = set(cfg.get("styles", []))
    matched_styles = styles & target_styles

    # 1. Affinità stili + spinta se incrocia più stili target
    base_style = min(1.0, len(matched_styles) / 2.0) if target_styles else 0.5
    multi_target_bonus = 0.15 if len(matched_styles) >= 2 else 0.0
    style_score = min(1.0, base_style + multi_target_bonus)

    # 2. Ibridazione / incrocio stili
    hybrid_score = compute_hybrid_score(release_detail, cfg)

    # 3. Rapporto Want / Have + bonus per pochissimi Have
    ratio = (want / have) if have > 0 else float(want)
    min_ratio = float(cfg.get("scarcity", {}).get("min_want_have_ratio", 1.15))
    base_ratio_score = min(1.0, ratio / max(min_ratio * 2.0, 1.0))
    scarcity_bonus = 0.20 if 0 < have <= 45 else (0.10 if have <= 120 else 0.0)
    ratio_score = min(1.0, base_ratio_score + scarcity_bonus)

    # 4. Fascia anni
    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))
    if y_min <= year <= y_max:
        era_score = 1.0
    elif year and (abs(year - y_min) <= 3 or abs(year - y_max) <= 3):
        era_score = 0.5
    else:
        era_score = 0.2

    # 5. Prezzo basso, formato e affinità Wantlist
    price_score = compute_price_score(lowest_price, cfg)
    format_score = compute_format_score(release_detail, cfg)
    taste_score = compute_taste_score(release_detail, wl_profile, profile)

    w = cfg.get("weights", {})
    total = (
        float(w.get("style_match", 0.20)) * style_score
        + float(w.get("hybrid_match", 0.16)) * hybrid_score
        + float(w.get("ratio_score", 0.22)) * ratio_score
        + float(w.get("taste_match", 0.17)) * taste_score
        + float(w.get("price_score", 0.12)) * price_score
        + float(w.get("era_match", 0.06)) * era_score
        + float(w.get("format_match", 0.07)) * format_score
    )
    return round(total, 3), round(ratio, 2), have, want


def passes_hard_filters(detail: dict, cfg: dict, wl_profile: dict) -> bool:
    rid = detail.get("id")
    mid = detail.get("master_id")
    wl_cfg = cfg.get("wantlist", {})
    if wl_cfg.get("skip_already_wanted", True):
        if rid and int(rid) in wl_profile.get("wanted_release_ids", set()):
            return False
        if mid and int(mid) in wl_profile.get("wanted_master_ids", set()):
            return False

    community = detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(detail.get("year", 0) or 0)
    num_for_sale = int(detail.get("num_for_sale", 0) or 0)
    lowest_price = detail.get("lowest_price")

    scarcity = cfg.get("scarcity", {})
    max_have = int(scarcity.get("max_have", 450))
    min_ratio = float(scarcity.get("min_want_have_ratio", 1.15))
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

    market = cfg.get("market", {})
    if market.get("require_for_sale", False):
        if num_for_sale < 1 or lowest_price is None:
            return False

    hard_max = market.get("hard_max_price", 30)
    if hard_max is not None and isinstance(lowest_price, (int, float)):
        if float(lowest_price) > float(hard_max):
            return False

    return True


def format_alert(detail: dict, score: float, ratio: float, have: int, want: int) -> str:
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

    wl_profile = fetch_wantlist_profile(cfg)
    profile = build_seed_profile(seed_ids, target_styles)

    discovery = cfg.get("discovery", {})
    wl_artist_q = int(discovery.get("wantlist_artist_queries", 2))
    wl_label_q = int(discovery.get("wantlist_label_queries", 2))
    style_q = int(discovery.get("targeted_style_queries", 6))
    seed_label_q = int(discovery.get("seed_label_queries", 2))
    combo_q = int(cfg.get("hybrid_preference", {}).get("combo_search_queries", 4))
    max_candidates = int(discovery.get("max_candidates_per_run", 70))

    vinyl_search_share = float(cfg.get("format_preference", {}).get("vinyl_search_share", 0.85))
    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    candidate_ids: list[int] = []

    # 1. Ricerche incrociate su due stili diversi (per far emergere dischi ibridi)
    if len(styles_list) >= 2 and combo_q > 0:
        for _ in range(combo_q):
            s1, s2 = random.sample(styles_list, 2)
            yr = random.randint(y_min, y_max)
            pg = random.randint(1, 5)
            search_params = {
                "type": "release",
                "style": [s1, s2],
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

    # 2. Ricerca mirata sugli artisti presenti nella tua Wantlist / Seed
    all_artist_ids = list(wl_profile.get("artist_ids", {}).keys()) + list(profile.get("artists", {}).keys())
    all_artist_ids = list(dict.fromkeys(all_artist_ids))
    if all_artist_ids and wl_artist_q > 0:
        random.shuffle(all_artist_ids)
        for aid in all_artist_ids[:wl_artist_q]:
            try:
                res = discogs_get(f"/artists/{aid}/releases", params={"per_page": 20, "page": 1})
                for item in res.get("releases", []):
                    rid = item.get("main_release") or item.get("id")
                    yr = int(item.get("year") or 0)
                    if rid and int(rid) not in seen and (yr == 0 or y_min - 2 <= yr <= y_max + 2):
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    # 3. Ricerca mirata sulle etichette della tua Wantlist
    wl_label_ids = list(wl_profile.get("label_ids", {}).keys())
    if wl_label_ids and wl_label_q > 0:
        random.shuffle(wl_label_ids)
        for lid in wl_label_ids[:wl_label_q]:
            try:
                pg = random.randint(1, 3)
                res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 15, "page": pg})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    # 4. Ricerca bilanciata per stile + anno (evitando che uno stile schiacci gli altri)
    weighted_styles = styles_list[:]
    for st, cnt in (wl_profile.get("styles") or {}).items():
        if st in target_styles:
            weighted_styles.extend([st] * min(cnt, 2))

    for _ in range(style_q):
        st = random.choice(weighted_styles) if weighted_styles else random.choice(styles_list)
        yr = random.randint(y_min, y_max)
        pg = random.randint(1, 6)
        search_params = {
            "type": "release",
            "style": st,
            "year": yr,
            "per_page": 12,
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

    # 5. Piccola quota sulle etichette dei seed originali
    seed_label_ids = list(profile.get("labels", {}).keys())
    if seed_label_ids and seed_label_q > 0:
        random.shuffle(seed_label_ids)
        for lid in seed_label_ids[:seed_label_q]:
            try:
                pg = random.randint(1, 3)
                res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 12, "page": pg})
                for item in res.get("releases", []):
                    rid = item.get("id")
                    if rid and int(rid) not in seen:
                        candidate_ids.append(int(rid))
            except Exception:
                continue

    random.shuffle(candidate_ids)
    candidate_ids = list(dict.fromkeys(candidate_ids))[:max_candidates]

    scored_hits: list[tuple[float, dict, float, int, int]] = []
    max_alerts = int(cfg.get("max_alerts_per_run", 5))
    min_score = float(cfg.get("min_alert_score", 0.48))

    for rid in candidate_ids:
        if rid in seen:
            continue
        try:
            detail = discogs_get(f"/releases/{rid}")
        except Exception:
            continue

        seen.add(rid)

        if not passes_hard_filters(detail, cfg, wl_profile):
            continue

        score, ratio, have, want = compute_score(detail, cfg, profile, wl_profile)
        if score >= min_score:
            scored_hits.append((score, detail, ratio, have, want))

    scored_hits.sort(key=lambda x: x[0], reverse=True)
    for score, detail, ratio, have, want in scored_hits[:max_alerts]:
        msg = format_alert(detail, score, ratio, have, want)
        send_telegram(msg)

    save_json("seen_ids.json", sorted(seen))


if __name__ == "__main__":
    main()
