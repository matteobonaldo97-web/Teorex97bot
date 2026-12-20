#!/usr/bin/env python3
"""Discogs Digging Radar v2

Modalità:
  python scanner.py scan    -> esplora Discogs, valuta i dischi e riempie il pool (state/pool.json)
  python scanner.py digest  -> ricontrolla i migliori del pool e ne invia N su Telegram

DRY_RUN=1 -> il digest stampa il messaggio senza inviarlo né registrarlo.
"""
import html
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests

BASE_URL = "https://api.discogs.com"
STATE_DIR = "state"
CFG_FILE = "config.json"
VARIOUS = {"various", "unknown artist", "no artist"}
NAME_SUFFIX = re.compile(r"\s*\(\d+\)$")
VGPLUS_KEY = "Very Good Plus (VG+)"


# ----------------------------------------------------------------- utilità
def now():
    return datetime.now(timezone.utc)


def today():
    return now().strftime("%Y-%m-%d")


def log(*a):
    print(*a, flush=True)


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def parse_dt(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)


def clean_name(n):
    return NAME_SUFFIX.sub("", n or "").strip()


def wsample(weights, k):
    """Campionamento pesato senza reinserimento (pesi appiattiti con sqrt)."""
    keys = list(weights)
    ws = [math.sqrt(max(weights[x], 1e-6)) for x in keys]
    out = []
    while keys and len(out) < k:
        i = random.choices(range(len(keys)), weights=ws)[0]
        out.append(keys.pop(i))
        ws.pop(i)
    return out


# ------------------------------------------------------------- client API
class ApiUnavailable(Exception):
    pass


class Discogs:
    def __init__(self, token, pause=1.1):
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Discogs token={token}",
            "User-Agent": "DiggingRadar/2.0 +https://github.com",
        })
        self.pause = pause
        self.sugg_ok = 0
        self.sugg_fail = 0
        self.sugg_enabled = True

    def get(self, path, params=None, soft=False):
        """GET con retry. 404 -> None. soft=True: ogni 4xx -> None invece di eccezione."""
        url = BASE_URL + path
        for attempt in range(4):
            try:
                r = self.s.get(url, params=params, timeout=25)
            except requests.RequestException:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After") or 20 * (attempt + 1))
                time.sleep(min(wait, 75))
                continue
            if r.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                if soft or r.status_code == 404:
                    return None
                r.raise_for_status()
            remaining = r.headers.get("X-Discogs-Ratelimit-Remaining")
            time.sleep(10 if remaining and remaining.isdigit() and int(remaining) < 4 else self.pause)
            return r.json()
        raise ApiUnavailable(path)

    def suggestions(self, rid):
        """Prezzi suggeriti per condizione (richiede seller settings compilate)."""
        if not self.sugg_enabled:
            return None
        d = self.get(f"/marketplace/price_suggestions/{rid}", soft=True)
        if d is None:
            self.sugg_fail += 1
            if self.sugg_ok == 0 and self.sugg_fail >= 5:
                self.sugg_enabled = False
                log("! price_suggestions non disponibile (seller settings?) -> disattivato")
        else:
            self.sugg_ok += 1
        return d


# ------------------------------------------------------------------ profilo
def empty_profile():
    return {
        "built": None, "username": "", "n_wants": 0,
        "wanted_release_ids": [], "wanted_master_ids": [],
        "owned_release_ids": [], "owned_master_ids": [],
        "style_w": {}, "label_w": {}, "artist_w": {}, "format_w": {},
        "year_aff": {}, "year_values": [],
    }


def paginate(api, path, key, max_items):
    out, page = [], 1
    while len(out) < max_items:
        data = api.get(path, {"page": page, "per_page": 100}, soft=True)
        if not data:
            break
        out += data.get(key) or []
        if page >= int((data.get("pagination") or {}).get("pages", 1) or 1):
            break
        page += 1
    return out[:max_items]


def recency_weight(date_added, half_life, floor):
    dt = parse_dt(date_added)
    if not dt:
        return 1.0
    age = max((now() - dt).days, 0)
    return max(floor, 0.5 ** (age / half_life))


def build_profile(api, cfg):
    P = cfg["profile"]
    user = (P.get("username") or "").strip()
    if not user:
        user = ((api.get("/oauth/identity", soft=True) or {}).get("username") or "").strip()
    if not user:
        return None

    wants = paginate(api, f"/users/{user}/wants", "wants", int(P["max_wantlist_items"]))
    owned = []
    if P.get("skip_owned", True):
        owned = paginate(api, f"/users/{user}/collection/folders/0/releases", "releases",
                         int(P["max_collection_items"]))

    prof = empty_profile()
    prof.update(username=user, built=now().isoformat(), n_wants=len(wants))
    half, floor = float(P["half_life_days"]), float(P["min_recency_weight"])
    years = []

    for it in wants:
        b = it.get("basic_information") or {}
        rid, mid = it.get("id") or b.get("id"), b.get("master_id")
        if rid:
            prof["wanted_release_ids"].append(int(rid))
        if mid:
            prof["wanted_master_ids"].append(int(mid))
        w = recency_weight(it.get("date_added"), half, floor)

        for s in (b.get("styles") or []) + [g for g in (b.get("genres") or []) if g != "Electronic"]:
            prof["style_w"][s] = prof["style_w"].get(s, 0.0) + w
        for l in b.get("labels") or []:
            if l.get("id") and not str(l.get("name", "")).startswith("Not On Label"):
                k = str(l["id"])
                prof["label_w"][k] = prof["label_w"].get(k, 0.0) + w
        for a in b.get("artists") or []:
            if a.get("id") and clean_name(a.get("name")).lower() not in VARIOUS:
                k = str(a["id"])
                prof["artist_w"][k] = prof["artist_w"].get(k, 0.0) + w
        for f in b.get("formats") or []:
            if f.get("name") in ("Vinyl", "CD"):
                prof["format_w"][f["name"]] = prof["format_w"].get(f["name"], 0.0) + w
        y = int(b.get("year") or 0)
        if 1970 <= y <= 2030:
            years.append((y, w))

    if years:
        raw = {y: sum(w * math.exp(-0.5 * ((y - yi) / 3.0) ** 2) for yi, w in years)
               for y in range(1975, 2031)}
        m = max(raw.values()) or 1.0
        prof["year_aff"] = {str(y): round(v / m, 3) for y, v in raw.items()}
        prof["year_values"] = [y for y, _ in years]

    for it in owned:
        b = it.get("basic_information") or {}
        if it.get("id"):
            prof["owned_release_ids"].append(int(it["id"]))
        if b.get("master_id"):
            prof["owned_master_ids"].append(int(b["master_id"]))
    return prof


def ensure_profile(cfg, api, state, force=False):
    cached = state.get("profile")
    if cached and not force:
        built = parse_dt(cached.get("built"))
        if built and now() - built < timedelta(hours=float(cfg["profile"]["refresh_hours"])):
            return cached
    try:
        prof = build_profile(api, cfg)
    except ApiUnavailable:
        prof = None
    if prof and prof["n_wants"] > 0:
        if not cached or prof["n_wants"] >= 0.5 * cached.get("n_wants", 0):
            state["profile"] = prof
            log(f"profilo aggiornato: {prof['n_wants']} want, {len(prof['owned_release_ids'])} in collezione")
            return prof
    return cached or empty_profile()


def is_known(e, prof, cfg):
    if e["id"] in prof["wanted_release_ids"] or e["id"] in prof["owned_release_ids"]:
        return True
    if cfg["profile"].get("exclude_same_master", True) and e.get("master_id"):
        m = e["master_id"]
        return m in prof["wanted_master_ids"] or m in prof["owned_master_ids"]
    return False


def year_range(cfg, prof):
    y = cfg["years"]
    lo, hi = int(y["min"]), int(y["max"])
    ys = sorted(prof.get("year_values") or [])
    if y.get("auto_from_wantlist") and len(ys) >= 25:
        lo = max(int(y["floor"]), ys[int(len(ys) * 0.05)] - 2)
        hi = min(int(y["ceil"]), ys[min(int(len(ys) * 0.95), len(ys) - 1)] + 2)
    return lo, hi


# --------------------------------------------------------------- feedback
def features(e):
    f = [f"style:{s}" for s in e["styles"]]
    f += [f"style:{g}" for g in e["genres"] if g != "Electronic"]
    f += [f"label:{l['id']}" for l in e["labels"] if l.get("id")]
    f += [f"artist:{a['id']}" for a in e["artists"]
          if a.get("id") and a["name"].lower() not in VARIOUS]
    return f


def update_feedback(state, prof, cfg):
    """Impara dai dischi già proposti: aggiunto in wantlist = hit; ignorato dopo N giorni = miss."""
    F = cfg["feedback"]
    learned = {"mult": {}, "active": False, "resolved": 0, "hits": 0}
    if prof["n_wants"] == 0:
        return learned
    wr, wm = set(prof["wanted_release_ids"]), set(prof["wanted_master_ids"])
    cutoff = now() - timedelta(days=int(F["min_age_days"]))
    for s in state["sent"]:
        if s["id"] in wr or (s.get("master_id") and s["master_id"] in wm):
            s["outcome"] = "hit"
        elif s.get("outcome") is None:
            d = parse_dt(s["date"])
            if d and d < cutoff:
                s["outcome"] = "miss"

    resolved = [s for s in state["sent"] if s.get("outcome") in ("hit", "miss")]
    hits = sum(1 for s in resolved if s["outcome"] == "hit")
    learned.update(resolved=len(resolved), hits=hits)
    if len(resolved) >= int(F["min_resolved"]) and hits >= int(F["min_hits"]):
        learned["active"] = True
        p0, m = hits / len(resolved), float(F["prior_strength"])
        shown, hit_f = Counter(), Counter()
        for s in resolved:
            for f in s["features"]:
                shown[f] += 1
                hit_f[f] += 1 if s["outcome"] == "hit" else 0
        for f, n in shown.items():
            p = (hit_f[f] + m * p0) / (n + m)
            learned["mult"][f] = round(clamp(p / p0, float(F["mult_min"]), float(F["mult_max"])), 3)
    return learned


# ----------------------------------------------------------------- scoring
def snapshot(d, cfg):
    comm = d.get("community") or {}
    rating = comm.get("rating") or {}
    fmts = d.get("formats") or []
    corpus = " ".join(
        [str(d.get("title") or ""), str(d.get("notes") or "")]
        + [str(t.get("title") or "") for t in (d.get("tracklist") or [])[:12]]
    ).lower()
    return {
        "id": int(d["id"]),
        "master_id": d.get("master_id"),
        "title": d.get("title") or "?",
        "artists": [{"id": a.get("id"), "name": clean_name(a.get("name"))} for a in d.get("artists") or []],
        "labels": [{"id": l.get("id"), "name": l.get("name") or ""} for l in d.get("labels") or []],
        "styles": d.get("styles") or [],
        "genres": d.get("genres") or [],
        "year": int(d.get("year") or 0),
        "formats": [f.get("name", "") for f in fmts],
        "format_desc": [x for f in fmts for x in (f.get("descriptions") or [])],
        "have": int(comm.get("have") or 0),
        "want": int(comm.get("want") or 0),
        "r_avg": float(rating.get("average") or 0),
        "r_cnt": int(rating.get("count") or 0),
        "lowest": d.get("lowest_price"),
        "for_sale": int(d.get("num_for_sale") or 0),
        "kw": sum(1 for k in cfg.get("text_keywords", []) if k in corpus),
    }


def aff(weights, key, wmax):
    v = weights.get(key, 0.0)
    return math.log1p(v) / math.log1p(wmax) if v > 0 and wmax > 0 else 0.0


def taste_score(e, cfg, prof, learned):
    if prof["n_wants"] < int(cfg["profile"]["min_items_for_taste"]):
        return 0.5
    mult = learned.get("mult", {})
    tw = cfg["taste_weights"]

    tags = list(e["styles"]) + [g for g in e["genres"] if g != "Electronic"]
    smax = max(prof["style_w"].values(), default=0.0)
    a = sorted((aff(prof["style_w"], s, smax) * mult.get(f"style:{s}", 1.0) for s in tags), reverse=True)[:3]
    a += [0.0] * (3 - len(a))
    style_p = clamp((a[0] + 0.5 * a[1] + 0.5 * a[2]) / 1.5)

    lmax = max(prof["label_w"].values(), default=0.0)
    label_p = clamp(max((aff(prof["label_w"], str(l["id"]), lmax) * mult.get(f"label:{l['id']}", 1.0)
                         for l in e["labels"] if l.get("id")), default=0.0))
    amax = max(prof["artist_w"].values(), default=0.0)
    artist_p = clamp(max((aff(prof["artist_w"], str(a_["id"]), amax) * mult.get(f"artist:{a_['id']}", 1.0)
                          for a_ in e["artists"] if a_.get("id")), default=0.0))

    year_p = prof["year_aff"].get(str(e["year"]), 0.15) if prof["year_aff"] else 0.5
    fmax = max(prof["format_w"].values(), default=0.0)
    names = [n for n in e["formats"] if n in ("Vinyl", "CD")]
    fmt_p = max((0.5 + 0.5 * prof["format_w"].get(n, 0.0) / fmax for n in names), default=0.5) if fmax else 0.5

    return clamp(tw["style"] * style_p + tw["label"] * label_p + tw["artist"] * artist_p
                 + tw["year"] * year_p + tw["format"] * fmt_p)


def vgplus_eur(sugg, cfg):
    d = (sugg or {}).get(VGPLUS_KEY)
    if not d or d.get("value") is None:
        return None
    cur = d.get("currency") or "EUR"
    rate = 1.0 if cur == "EUR" else cfg["market"].get("fx_to_eur", {}).get(cur)
    return float(d["value"]) * rate if rate else None


def price_info(e, sugg, cfg):
    M = cfg["market"]
    item, est = float(e["lowest"]), False
    v = vgplus_eur(sugg, cfg)
    if v is not None:
        item, est = max(item, v * float(M["vgplus_listing_factor"])), True
    ship = float(M["assumed_shipping_eur"])
    return item, est, item + ship


def evaluate(e, cfg, prof, learned, sugg=None):
    """Ritorna (entry, None) se il disco è valido, altrimenti (None, motivo)."""
    if "Electronic" not in e["genres"]:
        return None, "non_elettronica"
    if not set(e["formats"]) & set(cfg["formats_allowed"]):
        return None, "formato"
    if set(e["format_desc"]) & set(cfg["exclude_descriptions"]):
        return None, "unofficial"
    lo, hi = year_range(cfg, prof)
    if e["year"] and not lo <= e["year"] <= hi:
        return None, "anno"
    if is_known(e, prof, cfg):
        return None, "gia_wantlist_o_collezione"
    if e["for_sale"] < 1 or not isinstance(e["lowest"], (int, float)):
        return None, "non_in_vendita"

    M = cfg["market"]
    item, est, total = price_info(e, sugg, cfg)
    if total > float(M["max_total_eur"]):
        return None, "prezzo"

    have, want = e["have"], e["want"]
    ratio = want / have if have else float(want)
    Q = cfg["quality"]
    if e["r_cnt"] >= int(Q["min_rating_count"]) and e["r_avg"] < float(Q["min_rating_avg"]) \
            and have > int(Q["exempt_have"]):
        return None, "rating"

    taste = taste_score(e, cfg, prof, learned)
    cold = prof["n_wants"] < int(cfg["profile"]["min_items_for_taste"])
    R, G = cfg["lanes"]["rarity"], cfg["lanes"]["gem"]
    lane = None
    if have <= int(R["max_have"]) and want >= int(R["min_want"]) and ratio >= float(R["min_ratio"]):
        lane = "rarity"
    elif have <= int(G["max_have"]) and want >= int(G["min_want"]) and (cold or taste >= float(G["min_taste"])):
        lane = "gem"
    if not lane:
        return None, "lane"

    ratio_s = clamp(math.log(max(ratio, 1.0)) / math.log(8))
    have_s = 1 - clamp(math.log10(have + 1) / math.log10(301))
    want_s = clamp(math.log10(max(want, 1)) / 2)
    demand = 0.45 * ratio_s + 0.30 * have_s + 0.25 * want_s

    ideal, mx = float(M["ideal_total_eur"]), float(M["max_total_eur"])
    price_s = 1.0 if total <= ideal else clamp(1 - (total - ideal) / max(mx - ideal, 1.0))
    quality = 0.5 if e["r_cnt"] < 5 else clamp((e["r_avg"] - 3.5) / 1.5)
    text_s = min(1.0, 0.3 + 0.35 * e["kw"]) if e["kw"] else 0.3

    w = cfg["weights"]
    score = (w["taste"] * taste + w["demand"] * demand + w["price"] * price_s
             + w["quality"] * quality + w["text"] * text_s)
    entry = dict(e, lane=lane, score=round(score, 3), item=round(item, 2), est=est,
                 total=round(total, 2), ratio=round(ratio, 2), taste=round(taste, 3))
    entry.setdefault("added", today())
    return entry, None


# --------------------------------------------------------------- discovery
def prefilter_ok(have, want, cfg):
    R, G = cfg["lanes"]["rarity"], cfg["lanes"]["gem"]
    return (have <= int(R["max_have"]) and want >= int(R["min_want"])) or \
           (have <= int(G["max_have"]) and want >= int(G["min_want"]))


def discover(api, cfg, prof, seen):
    D = cfg["discovery"]
    lo, hi = year_range(cfg, prof)
    log(f"range anni: {lo}-{hi}")
    cands = {}

    def add(rid, prio=1.5):
        if rid and str(rid) not in seen:
            cands[int(rid)] = max(cands.get(int(rid), 0), prio)

    def run_search(style):
        fmt = random.choice(cfg["formats_allowed"])
        params = {"type": "release", "genre": "Electronic", "style": style,
                  "year": random.randint(lo, hi), "format": fmt,
                  "per_page": 100, "page": random.randint(1, 3)}
        data = api.get("/database/search", params, soft=True) or {}
        for it in data.get("results") or []:
            rid = it.get("id")
            ud = it.get("user_data") or {}
            if not rid or ud.get("in_wantlist") or ud.get("in_collection"):
                continue
            comm = it.get("community") or {}
            if comm:
                have, want = int(comm.get("have") or 0), int(comm.get("want") or 0)
                if not prefilter_ok(have, want, cfg):
                    continue
                add(rid, (want / have) if have else float(want))
            else:
                add(rid)

    try:
        smax = prof["style_w"]
        for i in range(int(D["style_queries"]) + int(D["explore_queries"])):
            exploit = i < int(D["style_queries"]) and smax
            style = wsample(smax, 1)[0] if exploit else random.choice(D["styles_pool"])
            run_search(style)

        for aid in wsample(prof["artist_w"], int(D["artist_queries"])):
            data = api.get(f"/artists/{aid}/releases",
                           {"sort": "year", "sort_order": "desc", "per_page": 100}, soft=True) or {}
            for it in data.get("releases") or []:
                if it.get("role") != "Main":
                    continue
                rid = it.get("main_release") if it.get("type") == "master" else it.get("id")
                yr = int(it.get("year") or 0)
                if yr and not lo - 1 <= yr <= hi + 1:
                    continue
                add(rid)

        for lid in wsample(prof["label_w"], int(D["label_queries"])):
            data = api.get(f"/labels/{lid}/releases",
                           {"per_page": 100, "page": random.randint(1, 3)}, soft=True) or {}
            for it in data.get("releases") or []:
                add(it.get("id"))
    except ApiUnavailable:
        log("! API non disponibile durante la discovery, uso i candidati raccolti")

    ordered = sorted(cands, key=lambda r: (-cands[r], random.random()))
    log(f"candidati: {len(ordered)}")
    return ordered


# -------------------------------------------------------------------- scan
def run_scan(cfg, api, state):
    S = cfg["scan"]
    t0 = time.time()
    prof = ensure_profile(cfg, api, state)
    learned = state["learned"]
    cands = discover(api, cfg, prof, state["seen"])
    stats = Counter()
    try:
        for rid in cands[: int(S["max_details_per_run"])]:
            if time.time() - t0 > float(S["time_budget_sec"]):
                log("budget di tempo esaurito")
                break
            d = api.get(f"/releases/{rid}", {"curr_abbr": "EUR"}, soft=True)
            state["seen"][str(rid)] = today()
            if not d:
                stats["404"] += 1
                continue
            e, why = evaluate(snapshot(d, cfg), cfg, prof, learned)
            if e is None:
                stats[why] += 1
            elif e["score"] >= float(S["min_pool_score"]):
                state["pool"][str(rid)] = e
                stats["IN_POOL"] += 1
            else:
                stats["score_basso"] += 1
    except ApiUnavailable:
        log("! API non disponibile, interrompo la scansione")
    log("esito scan:", dict(stats), f"| pool={len(state['pool'])}")


# ------------------------------------------------------------------ digest
def primary_style(e, prof):
    tags = e["styles"] or [g for g in e["genres"] if g != "Electronic"] or ["?"]
    sw = prof.get("style_w", {})
    return max(tags, key=lambda s: sw.get(s, 0.0))


def select(cands, cfg):
    D = cfg["digest"]
    n, max_style = int(D["count"]), int(D["max_per_style"])
    ranked = sorted(cands, key=lambda c: -c["score"])
    chosen, styles, labels, artists = [], Counter(), set(), set()

    def try_add(c, relax):
        lab = {l["id"] for l in c["labels"] if l.get("id")}
        art = {a["id"] for a in c["artists"] if a.get("id") and a["name"].lower() not in VARIOUS}
        if styles[c["primary"]] >= max_style + relax:
            return
        if relax < 2 and (lab & labels or art & artists):
            return
        chosen.append(c)
        styles[c["primary"]] += 1
        labels.update(lab)
        artists.update(art)

    def taken():
        return {x["id"] for x in chosen}

    for lane, quota in D["lane_quota"].items():
        got = 0
        for c in ranked:
            if got >= int(quota):
                break
            if c["lane"] == lane and c["id"] not in taken():
                before = len(chosen)
                try_add(c, 0)
                got += len(chosen) - before
    for relax in (0, 1, 2):
        for c in ranked:
            if len(chosen) >= n:
                break
            if c["id"] not in taken():
                try_add(c, relax)
    return sorted(chosen, key=lambda c: -c["score"])[:n]


def format_digest(items, cfg):
    q = cfg.get("link", {}).get("marketplace_query", "")
    ship = float(cfg["market"]["assumed_shipping_eur"])
    lines = [f"🎧 <b>Digging del giorno</b> · {len(items)} dischi\n"]
    for i, c in enumerate(items, 1):
        link = f"https://www.discogs.com/sell/release/{c['id']}{q}"
        artist = html.escape(", ".join(a["name"] for a in c["artists"]) or "?")
        label = html.escape(c["labels"][0]["name"] if c["labels"] else "?")
        tag = "VG+" if c["est"] else "da"
        lines.append(
            f"{i}. <a href=\"{html.escape(link, quote=True)}\">{html.escape(c['title'])}</a>\n"
            f"   👤 {artist} · 🏷️ {label}\n"
            f"   💶 ~€{c['total']:.0f} con sped. ({tag} €{c['item']:.0f} + ~€{ship:.0f})"
        )
    lines.append("\n<i>Sped. Italia stimata a forfait. «VG+» = prezzo stimato da Discogs, «da» = annuncio più basso (condizione non nota).</i>")
    return "\n".join(lines)


def send_telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN'].strip()}/sendMessage",
        json={"chat_id": os.environ["TELEGRAM_CHAT_ID"].strip(), "text": text,
              "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=20,
    )
    r.raise_for_status()


def run_digest(cfg, api, state, dry=False):
    D, S = cfg["digest"], cfg["scan"]
    prof = ensure_profile(cfg, api, state, force=True)
    learned = update_feedback(state, prof, cfg)
    state["learned"] = learned
    log(f"feedback: risolti={learned['resolved']} hit={learned['hits']} attivo={learned['active']}")

    sent_ids = {s["id"] for s in state["sent"]}
    cutoff = now() - timedelta(days=int(S["pool_max_age_days"]))
    for k, e in list(state["pool"].items()):
        added = parse_dt(e.get("added"))
        if e["id"] in sent_ids or is_known(e, prof, cfg) or (added and added < cutoff):
            state["pool"].pop(k, None)

    top = sorted(state["pool"].values(), key=lambda e: -e["score"])[: int(D["recheck_top_n"])]
    fresh = []
    try:
        for old in top:
            d = api.get(f"/releases/{old['id']}", {"curr_abbr": "EUR"}, soft=True)
            if not d:
                state["pool"].pop(str(old["id"]), None)
                continue
            snap = snapshot(d, cfg)
            snap["added"] = old.get("added", today())
            e, why = evaluate(snap, cfg, prof, learned, api.suggestions(snap["id"]))
            if e is None:
                state["pool"].pop(str(old["id"]), None)
                continue
            e["primary"] = primary_style(e, prof)
            fresh.append(e)
    except ApiUnavailable:
        log("! API non disponibile durante il ricontrollo")

    picks = select(fresh, cfg)
    log(f"ricontrollati={len(fresh)} scelti={len(picks)}")
    if not picks:
        log("Nessun disco valido oggi: non invio nulla.")
        return
    msg = format_digest(picks, cfg)
    if dry:
        print(msg)
        return
    send_telegram(msg)
    for c in picks:
        state["sent"].append({"id": c["id"], "master_id": c.get("master_id"), "date": today(),
                              "features": features(c), "outcome": None, "title": c["title"]})
        state["pool"].pop(str(c["id"]), None)


# -------------------------------------------------------------------- main
def load_state(cfg):
    ttl = int(cfg["scan"]["seen_ttl_days"])
    seen = load_json(f"{STATE_DIR}/seen_ids.json", {})
    if isinstance(seen, list):
        seen = {str(x): today() for x in seen}
    cutoff = now() - timedelta(days=ttl)
    seen = {k: v for k, v in seen.items() if (parse_dt(v) or now()) >= cutoff}
    return {
        "seen": seen,
        "pool": load_json(f"{STATE_DIR}/pool.json", {}),
        "sent": load_json(f"{STATE_DIR}/sent_log.json", []),
        "profile": load_json(f"{STATE_DIR}/profile_cache.json", None),
        "learned": load_json(f"{STATE_DIR}/learned.json", {"mult": {}}),
    }


def save_state(state, cfg):
    pool = state["pool"]
    cap = int(cfg["scan"]["pool_max_size"])
    if len(pool) > cap:
        keep = sorted(pool.items(), key=lambda kv: -kv[1]["score"])[:cap]
        state["pool"] = dict(keep)
    save_json(f"{STATE_DIR}/seen_ids.json", state["seen"])
    save_json(f"{STATE_DIR}/pool.json", state["pool"])
    save_json(f"{STATE_DIR}/sent_log.json", state["sent"])
    save_json(f"{STATE_DIR}/learned.json", state["learned"])
    if state["profile"]:
        save_json(f"{STATE_DIR}/profile_cache.json", state["profile"])


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "scan"
    dry = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    cfg = load_json(CFG_FILE, None)
    if not cfg:
        sys.exit("config.json mancante o non valido")
    api = Discogs(os.environ["DISCOGS_TOKEN"].strip())
    state = load_state(cfg)
    try:
        if mode == "scan":
            run_scan(cfg, api, state)
        elif mode == "digest":
            run_digest(cfg, api, state, dry=dry)
        else:
            sys.exit("uso: scanner.py [scan|digest]")
    finally:
        save_state(state, cfg)


if __name__ == "__main__":
    main()
