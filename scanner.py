import html
import json
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
import requests

DISCOGS_TOKEN = os.environ["DISCOGS_TOKEN"].strip()
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()

BASE_URL = "https://api.discogs.com"
HEADERS = {
    "Authorization": f"Discogs token={DISCOGS_TOKEN}",
    "User-Agent": "PersonalDiggingRadar/3.1 +https://github.com",
}

HISTORY_FILE = "radar_history.json"
SEEN_FILE = "seen_ids.json"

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
]


def discogs_get(path: str, params: dict | None = None, pause: float = 1.05):
    url = f"{BASE_URL}{path}"
    for attempt in range(3):
        resp = requests.get(url, headers=HEADERS, params=params, timeout=25)
        if resp.status_code == 429:
            time.sleep(15 * (attempt + 1))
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


def fetch_wantlist_ids_and_masters(cfg: dict) -> tuple[set[int], set[int]]:
    wl_cfg = cfg.get("wantlist", {})
    if not wl_cfg.get("enabled", True):
        return set(), set()

    username = resolve_discogs_username(wl_cfg.get("username", ""))
    if not username:
        return set(), set()

    max_items = int(wl_cfg.get("max_items", 400))
    wanted_rids: set[int] = set()
    wanted_mids: set[int] = set()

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

        pagination = data.get("pagination") or {}
        if page >= int(pagination.get("pages", 1) or 1):
            break
        page += 1

    return wanted_rids, wanted_mids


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


def build_seed_profile(seed_ids: list[int]) -> dict:
    labels: dict[str, str] = {}
    artists: dict[str, str] = {}
    style_counts: dict[str, int] = {}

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

        for st in (data.get("styles") or []) + (data.get("genres") or []):
            if st and st != "Electronic":
                style_counts[st] = style_counts.get(st, 0) + 1

    return {
        "labels": labels,
        "artists": artists,
        "style_counts": style_counts,
    }


def build_proposal_feedback(history: dict, wanted_rids: set[int], wanted_mids: set[int]) -> dict:
    proposals = history.get("proposals") or {}
    pos_styles: dict[str, int] = {}
    neg_styles: dict[str, int] = {}
    pos_labels: dict[str, int] = {}
    neg_labels: dict[str, int] = {}
    pos_label_ids: dict[str, str] = {}
    pos_artists: dict[str, int] = {}
    neg_artists: dict[str, int] = {}

    liked_count = 0
    ignored_count = 0

    for rid_str, entry in proposals.items():
        try:
            rid = int(rid_str)
        except ValueError:
            continue
        mid = entry.get("master_id")
        is_liked = (rid in wanted_rids) or (mid is not None and int(mid) in wanted_mids)

        styles = entry.get("styles") or []
        labels = entry.get("labels") or []
        label_ids = entry.get("label_ids") or {}
        artists = entry.get("artists") or []

        if is_liked:
            liked_count += 1
            for s in styles:
                pos_styles[s] = pos_styles.get(s, 0) + 1
            for l in labels:
                pos_labels[l] = pos_labels.get(l, 0) + 1
            for lid, lname in label_ids.items():
                pos_label_ids[str(lid)] = lname
            for a in artists:
                pos_artists[a] = pos_artists.get(a, 0) + 1
        else:
            ignored_count += 1
            for s in styles:
                neg_styles[s] = neg_styles.get(s, 0) + 1
            for l in labels:
                neg_labels[l] = neg_labels.get(l, 0) + 1
            for a in artists:
                neg_artists[a] = neg_artists.get(a, 0) + 1

    return {
        "liked_count": liked_count,
        "ignored_count": ignored_count,
        "pos_styles": pos_styles,
        "neg_styles": neg_styles,
        "pos_labels": pos_labels,
        "neg_labels": neg_labels,
        "pos_label_ids": pos_label_ids,
        "pos_artists": pos_artists,
        "neg_artists": neg_artists,
    }


def count_alerts_last_24h(history: dict, now_utc: datetime) -> int:
    cutoff = now_utc - timedelta(hours=24)
    proposals = history.get("proposals") or {}
    count = 0
    for entry in proposals.values():
        ts = entry.get("sent_at")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                count += 1
        except ValueError:
            continue
    return count


def is_best_deal(lowest_price, cfg: dict) -> bool:
    if not isinstance(lowest_price, (int, float)):
        return False
    price = float(lowest_price)
    ideal_max = float(cfg.get("market", {}).get("ideal_max_price", 20.0) or 20.0)
    discount_ratio = float(cfg.get("market", {}).get("best_deal_discount_ratio", 0.30))
    return price <= (ideal_max * 1.35) * (1.0 - discount_ratio)


def compute_price_score(lowest_price, cfg: dict) -> float:
    market = cfg.get("market", {})
    ideal_max = float(market.get("ideal_max_price", 20.0) or 20.0)
    hard_max = float(market.get("hard_max_price", 35.0) or 35.0)
    if not isinstance(lowest_price, (int, float)):
        return 0.0
    price = float(lowest_price)
    if price > hard_max:
        return 0.0
    if price <= ideal_max:
        base = 1.0
    else:
        base = max(0.0, 1.0 - ((price - ideal_max) / max(hard_max - ideal_max, 1.0)))
    if is_best_deal(lowest_price, cfg):
        base = min(1.0, base + 0.15)
    return round(base, 3)


def compute_format_score(release_detail: dict, cfg: dict) -> float:
    fmt_pref = cfg.get("format_preference", {})
    vinyl_score = float(fmt_pref.get("vinyl_score", 1.0))
    non_vinyl_score = float(fmt_pref.get("non_vinyl_score", 0.50))
    formats = release_detail.get("formats") or []
    names = {str(f.get("name", "")).lower() for f in formats}
    return vinyl_score if "vinyl" in names else non_vinyl_score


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
    parts = [str(release_detail.get("title") or ""), str(release_detail.get("notes") or "")]
    for tr in (release_detail.get("tracklist") or [])[:12]:
        if tr.get("title"):
            parts.append(str(tr.get("title")))
    corpus = " ".join(parts).lower()
    hits = [kw for kw in POSITIVE_KEYWORDS if re.search(r"\b" + re.escape(kw) + r"\b", corpus)]
    if not hits:
        return 0.35, []
    return min(1.0, round(0.45 + 0.18 * len(hits), 3)), hits[:3]


def compute_taste_score(release_detail: dict, seed_profile: dict, feedback: dict) -> float:
    seed_styles = seed_profile.get("style_counts") or {}
    seed_labels = set((seed_profile.get("labels") or {}).values())
    seed_artists = set((seed_profile.get("artists") or {}).values())

    rel_styles = (release_detail.get("styles") or []) + (release_detail.get("genres") or [])
    rel_labels = [l.get("name", "") for l in (release_detail.get("labels") or []) if l.get("name")]
    rel_artists = [a.get("name", "") for a in (release_detail.get("artists") or []) if a.get("name")]

    score = 0.45

    if seed_styles and rel_styles:
        max_s = max(seed_styles.values())
        hits = sum(seed_styles.get(s, 0) for s in rel_styles)
        if hits > 0:
            score += min(0.25, (hits / max(max_s * 1.5, 1.0)) * 0.25)

    pos_s = feedback.get("pos_styles") or {}
    pos_l = feedback.get("pos_labels") or {}
    pos_a = feedback.get("pos_artists") or {}
    if any(s in pos_s for s in rel_styles):
        score += 0.20
    if any(l in pos_l for l in rel_labels):
        score += 0.15
    if any(a in pos_a for a in rel_artists):
        score += 0.15

    neg_s = feedback.get("neg_styles") or {}
    neg_l = feedback.get("neg_labels") or {}
    if feedback.get("ignored_count", 0) >= 15:
        for s in rel_styles:
            if neg_s.get(s, 0) >= 10 and s not in pos_s and s not in seed_styles:
                score -= 0.12
        for l in rel_labels:
            if neg_l.get(l, 0) >= 5 and l not in pos_l and l not in seed_labels:
                score -= 0.10

    if rel_labels and not (set(rel_labels) & seed_labels) and not (set(rel_labels) & set(pos_l.keys())):
        score += 0.05
    if rel_artists and not (set(rel_artists) & seed_artists) and not (set(rel_artists) & set(pos_a.keys())):
        score += 0.05

    return max(0.0, min(1.0, round(score, 3)))


def compute_score(
    release_detail: dict, cfg: dict, seed_profile: dict, feedback: dict, active_styles: set[str]
) -> tuple[float, float, int, int, list[str]]:
    community = release_detail.get("community", {})
    have = int(community.get("have", 0) or 0)
    want = int(community.get("want", 0) or 0)
    year = int(release_detail.get("year", 0) or 0)
    styles = set((release_detail.get("styles") or []) + (release_detail.get("genres") or []))
    lowest_price = release_detail.get("lowest_price")

    matched = styles & active_styles
    base_style = min(1.0, len(matched) / 1.5) if active_styles else 0.5
    style_score = min(1.0, base_style + (0.15 if len(matched) >= 2 else 0.0))

    hybrid_score = compute_hybrid_score(release_detail, cfg)

    surplus = want - have
    target_surplus = float(cfg.get("scarcity", {}).get("target_want_surplus", 100))
    ratio = (want / have) if have > 0 else float(want)
    ratio_score = min(1.0, 0.5 * max(0.0, surplus / max(target_surplus, 1.0)) + 0.5 * min(1.0, ratio / 3.0))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))
    era_score = 1.0 if y_min <= year <= y_max else (0.5 if year else 0.2)

    price_score = compute_price_score(lowest_price, cfg)
    format_score = compute_format_score(release_detail, cfg)
    taste_score = compute_taste_score(release_detail, seed_profile, feedback)
    text_score, text_hits = extract_text_signals(release_detail)

    w = cfg.get("weights", {})
    total = (
        float(w.get("style_match", 0.22)) * style_score
        + float(w.get("hybrid_match", 0.14)) * hybrid_score
        + float(w.get("ratio_score", 0.14)) * ratio_score
        + float(w.get("taste_match", 0.24)) * taste_score
        + float(w.get("price_score", 0.14)) * price_score
        + float(w.get("text_signal", 0.05)) * text_score
        + float(w.get("era_match", 0.03)) * era_score
        + float(w.get("format_match", 0.04)) * format_score
    )
    return round(total, 3), round(ratio, 2), have, want, text_hits


def passes_hard_filters(
    detail: dict,
    cfg: dict,
    wanted_rids: set[int],
    wanted_mids: set[int],
    seed_profile: dict,
    session_keys: set[str],
) -> bool:
    rid = detail.get("id")
    mid = detail.get("master_id")
    wl_cfg = cfg.get("wantlist", {})
    if wl_cfg.get("skip_already_wanted", True):
        if rid and int(rid) in wanted_rids:
            return False
        if mid and int(mid) in wanted_mids:
            return False

    art_names = [a.get("name", "") for a in (detail.get("artists") or []) if a.get("name")]
    key = normalize_release_key(detail.get("title", ""), art_names)
    if key != "::" and key in session_keys:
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

    seed_labels = set((seed_profile.get("labels") or {}).values())
    seed_artists = set((seed_profile.get("artists") or {}).values())
    rel_labels = {l.get("name", "") for l in (detail.get("labels") or []) if l.get("name")}
    is_seed_match = bool((rel_labels & seed_labels) or (set(art_names) & seed_artists))

    scarcity = cfg.get("scarcity", {})
    max_have = int(scarcity.get("max_have", 200))
    min_surplus = int(scarcity.get("min_want_above_have", 0))
    min_ratio = float(scarcity.get("min_want_have_ratio", 0.9))
    ultra_rare_max_have = int(scarcity.get("ultra_rare_max_have", 40))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    if year and not (y_min - 2 <= year <= y_max + 2):
        return False

    # Nessuna release proposta può superare i 200 Have
    if have > max_have:
        return False

    if not is_seed_match:
        if (want - have) < min_surplus:
            return False
        ratio = (want / have) if have > 0 else float(want)
        if ratio < min_ratio:
            return False

    qual = cfg.get("quality", {})
    min_rating_avg = float(qual.get("min_rating_avg", 4.0))
    min_rating_count = int(qual.get("min_rating_count", 12))
    rating_obj = community.get("rating") or {}
    rating_avg = rating_obj.get("average")
    rating_count = int(rating_obj.get("count") or 0)
    is_ultra_rare = have <= ultra_rare_max_have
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
    signals_line = f"🔎 Segnali: <i>{html.escape(', '.join(text_hits))}</i>\n" if text_hits else ""

    return (
        f"🔥 <b>RADAR</b> — Match <b>{int(score * 100)}%</b>\n"
        f"💿 <b>{title}</b> ({year}) · <i>{fmt}</i>\n"
        f"🏷️ Label: {labels}\n"
        f"🎛️ Stili: {styles}\n"
        f"📊 Have: {have} | Want: {want} (Ratio: <b>{ratio}x</b>)\n"
        f"💶 Mercato: {price_str}\n"
        f"{signals_line}"
        f"🎧 <a href=\"{yt_url}\">Cerca su YouTube</a> | "
        f"<a href=\"{url}\">Apri su Discogs</a>"
    )


def main():
    cfg = load_json("config.json", {})
    seen = {int(x) for x in load_json(SEEN_FILE, []) if str(x).isdigit()}
    history = load_json(HISTORY_FILE, {"proposals": {}})
    proposals = history.setdefault("proposals", {})

    now_utc = datetime.now(timezone.utc)
    max_daily = int(cfg.get("max_alerts_per_day", 15))
    sent_24h = count_alerts_last_24h(history, now_utc)
    remaining_daily = max(0, max_daily - sent_24h)
    if remaining_daily == 0:
        save_json(SEEN_FILE, sorted(seen))
        save_json(HISTORY_FILE, history)
        return

    wanted_rids, wanted_mids = fetch_wantlist_ids_and_masters(cfg)
    feedback = build_proposal_feedback(history, wanted_rids, wanted_mids)

    raw_seed_ids = cfg.get("seed_release_ids", [])
    master_ids = cfg.get("seed_master_ids", [])
    seed_ids = resolve_seed_release_ids(raw_seed_ids, master_ids)
    seed_profile = build_seed_profile(seed_ids)

    configured_styles = [s for s in (cfg.get("styles") or []) if s]
    seed_styles = list((seed_profile.get("style_counts") or {}).keys())
    liked_styles = list((feedback.get("pos_styles") or {}).keys())
    active_styles_list = list(dict.fromkeys(configured_styles or (seed_styles + liked_styles)))
    active_styles = set(active_styles_list)

    discovery = cfg.get("discovery", {})
    seed_artist_q = int(discovery.get("seed_artist_queries", 4))
    seed_label_q = int(discovery.get("seed_label_queries", 4))
    style_q = int(discovery.get("targeted_style_queries", 4))
    liked_label_q = int(discovery.get("liked_label_queries", 2))
    combo_q = int(cfg.get("hybrid_preference", {}).get("combo_search_queries", 4))
    max_candidates = int(discovery.get("max_candidates_per_run", 65))
    vinyl_search_share = float(cfg.get("format_preference", {}).get("vinyl_search_share", 0.88))

    y_min = int(cfg.get("years", {}).get("min", 1989))
    y_max = int(cfg.get("years", {}).get("max", 2008))

    candidate_ids: list[int] = []

    def add_ids(ids):
        for x in ids:
            if x and int(x) not in seen and int(x) not in candidate_ids:
                candidate_ids.append(int(x))

    seed_artist_ids = list((seed_profile.get("artists") or {}).keys())
    random.shuffle(seed_artist_ids)
    for aid in seed_artist_ids[:seed_artist_q]:
        try:
            res = discogs_get(f"/artists/{aid}/releases", params={"per_page": 20, "page": 1})
            add_ids([
                (item.get("main_release") or item.get("id"))
                for item in res.get("releases", [])
                if (int(item.get("year") or 0) == 0 or y_min - 2 <= int(item.get("year") or 0) <= y_max + 2)
            ])
        except Exception:
            continue

    seed_label_ids = list((seed_profile.get("labels") or {}).keys())
    random.shuffle(seed_label_ids)
    for lid in seed_label_ids[:seed_label_q]:
        try:
            pg = random.randint(1, 3)
            res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 12, "page": pg})
            add_ids([item.get("id") for item in res.get("releases", [])])
        except Exception:
            continue

    liked_label_ids = list((feedback.get("pos_label_ids") or {}).keys())
    random.shuffle(liked_label_ids)
    for lid in liked_label_ids[:liked_label_q]:
        try:
            pg = random.randint(1, 3)
            res = discogs_get(f"/labels/{lid}/releases", params={"per_page": 12, "page": pg})
            add_ids([item.get("id") for item in res.get("releases", [])])
        except Exception:
            continue

    if len(active_styles_list) >= 2 and combo_q > 0:
        for _ in range(combo_q):
            s1, s2 = random.sample(active_styles_list, 2)
            params = {
                "type": "release",
                "style": [s1, s2],
                "year": random.randint(y_min, y_max),
                "per_page": 10,
                "page": random.randint(1, 4),
            }
            if random.random() < vinyl_search_share:
                params["format"] = "Vinyl"
            try:
                res = discogs_get("/database/search", params=params)
                add_ids([item.get("id") for item in res.get("results", [])])
            except Exception:
                continue

    weighted = active_styles_list[:]
    for s, c in (feedback.get("pos_styles") or {}).items():
        if s in active_styles:
            weighted.extend([s] * min(c, 3))
    if weighted:
        for _ in range(style_q):
            params = {
                "type": "release",
                "style": random.choice(weighted),
                "year": random.randint(y_min, y_max),
                "per_page": 12,
                "page": random.randint(1, 5),
            }
            if random.random() < vinyl_search_share:
                params["format"] = "Vinyl"
            try:
                res = discogs_get("/database/search", params=params)
                add_ids([item.get("id") for item in res.get("results", [])])
            except Exception:
                continue

    random.shuffle(candidate_ids)
    candidate_ids = candidate_ids[:max_candidates]

    session_keys: set[str] = set()
    scored_hits = []
    max_alerts = min(int(cfg.get("max_alerts_per_run", 4)), remaining_daily)
    min_score = float(cfg.get("min_alert_score", 0.44))

    for rid in candidate_ids:
        if rid in seen:
            continue
        try:
            detail = discogs_get(f"/releases/{rid}")
        except Exception:
            continue
        seen.add(rid)

        if not passes_hard_filters(detail, cfg, wanted_rids, wanted_mids, seed_profile, session_keys):
            continue

        score, ratio, have, want, text_hits = compute_score(detail, cfg, seed_profile, feedback, active_styles)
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

        rid = int(detail.get("id"))
        proposals[str(rid)] = {
            "master_id": detail.get("master_id"),
            "styles": (detail.get("styles") or []) + (detail.get("genres") or []),
            "labels": [l.get("name", "") for l in (detail.get("labels") or []) if l.get("name")],
            "label_ids": {
                str(l.get("id")): l.get("name", "")
                for l in (detail.get("labels") or [])
                if l.get("id") and l.get("name")
            },
            "artists": art_names,
            "score": score,
            "sent_at": now_utc.isoformat(),
        }

        if key != "::":
            sent_keys.add(key)
        sent_count += 1
        if sent_count >= max_alerts:
            break

    save_json(SEEN_FILE, sorted(seen))
    save_json(HISTORY_FILE, history)


if __name__ == "__main__":
    main()
