#!/usr/bin/env python3
"""
fotbaLOVE Radar – cloudová verze (GitHub Actions, zdarma, bez PC).

Spouští ho workflow .github/workflows/radar.yml každých ~10 min. Jeden běh = jeden sken:
stáhne RSS zdroje, sloučí stejné zprávy, ohodnotí je (pravidla + volitelně Gemini),
bangery pošle přes ntfy na mobil a výsledky zapíše do DATA_DIR/feed.json pro web.

Tajné údaje jen z proměnných prostředí (GitHub Secrets): GEMINI_API_KEY, NTFY_TOPIC.
  python fotbalove_radar.py --data DIR          jeden sken
  python fotbalove_radar.py --test-push         zkušební notifikace
  python fotbalove_radar.py --selftest          test bez internetu
"""
import argparse, difflib, html, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 (fotbaLOVE radar; +https://instagram.com/ifotbalove)"


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["gemini_api_key"] = os.environ.get("GEMINI_API_KEY", "").strip()
    cfg["ntfy_topic"] = os.environ.get("NTFY_TOPIC", "").strip() or cfg.get("ntfy_topic", "")
    return cfg


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- fetching
def http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml,application/xml,text/xml,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def gnews_url(query, lang="cs"):
    q = urllib.parse.quote(f"{query} when:1h")
    if lang == "cs":
        return f"https://news.google.com/rss/search?q={q}&hl=cs&gl=CZ&ceid=CZ:cs"
    return f"https://news.google.com/rss/search?q={q}&hl=en-GB&gl=GB&ceid=GB:en"


def parse_date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def parse_feed(raw, source_name):
    """RSS 2.0 and Atom. Returns list of dicts."""
    out = []
    root = ET.fromstring(raw)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    items = root.findall(".//item") or root.findall(".//a:entry", ns)
    for it in items:
        def t(tag):
            el = it.find(tag) if not tag.startswith("a:") else it.find(tag, ns)
            return (el.text or "").strip() if el is not None and el.text else ""
        title = t("title") or t("a:title")
        link = t("link")
        if not link:
            el = it.find("a:link", ns)
            link = el.get("href") if el is not None else ""
        date = parse_date(t("pubDate") or t("a:updated") or t("a:published"))
        src = it.find("source")
        outlet = (src.text or "").strip() if src is not None and src.text else source_name
        desc = strip_tags(t("description") or t("a:summary"))[:400]
        # Google News titles end with " - Outlet"
        if outlet and title.endswith(" - " + outlet):
            title = title[: -len(outlet) - 3]
        if title and link:
            out.append({"title": strip_tags(title), "url": link, "date": date, "outlet": outlet, "desc": desc, "feed": source_name})
    return out


def collect(cfg):
    feeds = [(f["name"], f["url"]) for f in cfg["rss_feeds"]]
    for q in cfg["google_news_queries"]:
        feeds.append((f"GN: {q['q']}", gnews_url(q["q"], q.get("lang", "en"))))
    items, failed = [], []
    for name, url in feeds:
        try:
            items += parse_feed(http_get(url), name)
        except Exception as e:
            failed.append(f"{name} ({type(e).__name__})")
    return items, failed


# ---------------------------------------------------------------- scoring
def norm(s):
    s = s.lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


STOP = set("the and for with from that this into after over will have been are was his her their zprávy podle jako jeho která který jsou bude""".split())


def similar(a, b):
    """Same story? Character similarity OR enough shared key words (names, clubs, numbers)."""
    if difflib.SequenceMatcher(None, a, b).ratio() > 0.72:
        return True
    ta = {w for w in a.split() if len(w) > 3 and w not in STOP}
    tb = {w for w in b.split() if len(w) > 3 and w not in STOP}
    if not ta or not tb:
        return False
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.6 and len(ta & tb) >= 3


def contains_any(text, words):
    tl = text.lower()
    return [w for w in words if re.search(r"(?<!\w)" + re.escape(w.lower()) + r"(?!\w)", tl)]


def rule_score(story, cfg, now):
    k = cfg["keywords"]
    text = f"{story['title']} {story.get('desc','')}"
    age = story["age_min"]
    s, why = 0, []
    if age <= 15: s += 22; why.append("čerstvé")
    elif age <= 60: s += 12
    elif age > 180: s -= 25
    hits = contains_any(text, k["here_we_go"]);   s += 35 if hits else 0; why += ["here we go"] if hits else []
    hits = contains_any(text, k["official"]);     s += 20 if hits else 0; why += ["oficiálně"] if hits else []
    hits = contains_any(text, k["drama"]);        s += 22 if hits else 0; why += [hits[0]] if hits else []
    hits = contains_any(text, k["deal"]);         s += 12 if hits else 0
    if re.search(r"[€£$]\s?\d{2,3}(\.\d)?\s?(m|mil|million|milion)", text, re.I): s += 10; why.append("velká částka")
    cz = contains_any(text, k["czech"])
    if cz: s += 25; why.append("český úhel: " + cz[0])
    big = contains_any(text, k["big_names"]);     s += min(20, 8 * len(big)); why += big[:2]
    jour = contains_any(text + " " + story.get("outlets", ""), k["journalists"])
    if jour: s += 12; why.append(jour[0])
    neg = contains_any(text, k["negative"]);      s -= 35 if neg else 0
    s += min(24, 8 * (story["sources"] - 1))
    if story["sources"] >= 3: why.append(f"{story['sources']} zdroje najednou")
    fmt = "reel" if contains_any(text, k["here_we_go"] + k["official"] + k["drama"]) or re.search(r"[€£$]\s?\d", text) else "karusel"
    if s < cfg["skip_below"]: fmt = "skip"
    return max(0, min(100, s)), fmt, bool(cz), why


def cluster(items, now, max_age_min):
    """Merge the same story from several outlets; keep freshest wording."""
    stories = []
    for it in items:
        if not it["date"]:
            continue
        age = (now - it["date"]).total_seconds() / 60
        if age < -5 or age > max_age_min:
            continue
        n = norm(it["title"])
        for st in stories:
            if similar(n, st["norm"]):
                st["sources"] += it["outlet"] not in st["outlet_set"]
                st["outlet_set"].add(it["outlet"])
                if age < st["age_min"]:
                    st.update(title=it["title"], url=it["url"], age_min=age, norm=n)
                break
        else:
            stories.append({**it, "norm": n, "age_min": age, "sources": 1, "outlet_set": {it["outlet"]}})
    for st in stories:
        st["outlets"] = ", ".join(sorted(st["outlet_set"]))[:120]
    return stories


def gemini_enrich(stories, cfg):
    key = cfg["gemini_api_key"]
    if not key or not stories:
        return
    lines = "\n".join(f"{i}. [{round(s['age_min'])} min, {s['sources']} zdr., {s['outlets'][:40]}] {s['title']}" for i, s in enumerate(stories))
    prompt = cfg["gemini_prompt"] + "\n\nZprávy:\n" + lines
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg['gemini_model']}:generateContent"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            data = json.load(r)
        txt = data["candidates"][0]["content"]["parts"][0]["text"]
        arr = json.loads(txt)
        for a in arr if isinstance(arr, list) else []:
            s = stories[int(a["i"])]
            # blend: 60 % rules, 40 % Gemini – rules keep it honest about freshness
            s["score"] = round(0.6 * s["score"] + 0.4 * max(0, min(100, float(a.get("score", s["score"])))))
            if a.get("fmt") in ("reel", "karusel", "skip"): s["fmt"] = a["fmt"]
            s["hook"] = str(a.get("hook", ""))[:60]
            s["why_ai"] = str(a.get("why", ""))[:200]
    except Exception as e:
        log("Gemini nehodnotil:", type(e).__name__, str(e)[:120])


# ---------------------------------------------------------------- notify
def ntfy(cfg, title, message, url=None, priority="high", tags="soccer"):
    topic = cfg["ntfy_topic"]
    if not topic:
        log("NTFY_TOPIC není nastavený (GitHub Secrets) – notifikaci nepošlu")
        return False
    prio = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}.get(priority, 4)
    body = {"topic": topic, "title": title, "message": message[:3800], "priority": prio, "tags": tags.split(",")}
    actions = []
    if url:
        body["click"] = url
        actions.append({"action": "view", "label": "Zdroj", "url": url})
    if cfg.get("dashboard_url"):
        actions.append({"action": "view", "label": "Radar", "url": cfg["dashboard_url"]})
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(cfg["ntfy_server"].rstrip("/"), data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    for attempt in range(3):
        try:
            urllib.request.urlopen(req, timeout=15).read()
            return True
        except urllib.error.HTTPError as e:
            log(f"ntfy odmítl ({e.code}):", e.read()[:200].decode("utf-8", "replace"))
            if e.code not in (429, 500, 502, 503):
                raise
        except Exception as e:
            log("ntfy nedostupné:", type(e).__name__, e)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("ntfy se nepodařilo zastihnout")


def brief(s):
    return (f"Udělej ifotbalove {'reel + karusel' if s['fmt']=='reel' else 'karusel + krátký reel'} k téhle zprávě, "
            f"ověř fakta, napiš mi scénář na namluvení a ulož do Bufferu jako koncept.\n"
            f"Zpráva: {s['title']}\nZdroj: {s['url']}\nHáček: {s.get('hook','')}")


# ---------------------------------------------------------------- state (JSON in DATA_DIR)
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def already(seen, n):
    return any(similar(n, old) for old in seen)


def quiet(cfg):
    a, b = cfg["quiet_hours"]
    h = datetime.now().hour  # workflow nastavuje TZ=Europe/Prague
    return (a <= h or h < b) if a > b else (a <= h < b)


# ---------------------------------------------------------------- one scan
def scan(cfg, data_dir, dry=False):
    os.makedirs(data_dir, exist_ok=True)
    seen_p, feed_p = os.path.join(data_dir, "seen.json"), os.path.join(data_dir, "feed.json")
    keep = time.time() - 2 * 86400
    seen = {k: v for k, v in load_json(seen_p, {}).items() if v > keep}
    feed = load_json(feed_p, {"items": []})

    now = datetime.now(timezone.utc)
    items, failed = collect(cfg)
    if failed:
        log("Nedostupné zdroje:", "; ".join(failed[:8]))
    stories = cluster(items, now, cfg["max_age_min"])
    new = [s for s in stories if not already(seen, s["norm"])]
    for s in new:
        s["score"], s["fmt"], s["cz"], s["why"] = rule_score(s, cfg, now)
    cands = sorted([s for s in new if s["score"] >= cfg["ai_min_score"]], key=lambda s: -s["score"])[:25]
    gemini_enrich(cands, cfg)
    new.sort(key=lambda s: -s["score"])

    sent = 0
    for s in new:
        hot = s["score"] >= cfg["notify_score"] and s["fmt"] != "skip"
        pushed = False
        if hot and not dry and not quiet(cfg) and sent < cfg["max_push_per_scan"]:
            title = f"{'🔥 ' if s['score'] >= 85 else ''}{s['score']}/100 · {'REEL' if s['fmt']=='reel' else 'KARUSEL'}{' · 🇨🇿' if s['cz'] else ''}"
            why = s.get("why_ai") or ", ".join(s["why"][:4])
            msg = f"{s['title']}\n\n{('„' + s['hook'] + '“' + chr(10)) if s.get('hook') else ''}{why}\nPřed {round(s['age_min'])} min · {s['outlets'][:60]}"
            try:
                pushed = ntfy(cfg, title, msg, s["url"], priority="urgent" if s["score"] >= 85 else "high")
                sent += pushed
            except Exception as e:
                log("ntfy chyba:", e)
        seen[s["norm"]] = time.time()
        if s["fmt"] != "skip":
            pub = s["date"].isoformat() if s.get("date") else None
            feed["items"].append({
                "title": s["title"], "url": s["url"], "outlets": s["outlets"], "sources": s["sources"],
                "score": s["score"], "fmt": s["fmt"], "cz": s["cz"], "hook": s.get("hook", ""),
                "why": s.get("why_ai") or ", ".join(s["why"][:4]), "pub": pub,
                "found": now.isoformat(), "age_found": round(s["age_min"]), "pushed": bool(pushed),
                "brief": brief(s)})

    cutoff = time.time() - cfg.get("feed_keep_hours", 48) * 3600
    feed["items"] = [i for i in feed["items"] if datetime.fromisoformat(i["found"]).timestamp() > cutoff][-300:]
    feed["updated"] = now.isoformat()
    feed["last_scan"] = {"items": len(items), "stories": len(stories), "new": len(new), "pushed": sent,
                         "failed": failed[:10], "gemini": bool(cfg["gemini_api_key"])}
    save_json(seen_p, seen)
    save_json(feed_p, feed)
    log(f"{len(items)} položek, {len(stories)} zpráv, {len(new)} nových, {sent} notifikací."
        + (" Top: " + " | ".join(f"{s['score']} {s['title'][:50]}" for s in new[:3]) if new else ""))


def selftest():
    d = datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')
    rss = f"""<?xml version="1.0"?><rss><channel>
    <item><title>Fabrizio Romano: Here we go! Schick to Real Madrid, €80m deal agreed - Sky Sports</title><link>https://example.com/a</link><pubDate>{d}</pubDate><source>Sky Sports</source></item>
    <item><title>Here we go: Schick joins Real Madrid for €80m - BBC Sport</title><link>https://example.com/b</link><pubDate>{d}</pubDate><source>BBC Sport</source></item>
    <item><title>Brentford vs Wolves prediction, odds and betting tips - Goal</title><link>https://example.com/c</link><pubDate>{d}</pubDate><source>Goal</source></item>
    </channel></rss>""".encode()
    cfg = load_config()
    now = datetime.now(timezone.utc)
    st = cluster(parse_feed(rss, "test"), now, 60)
    for s in st:
        s["score"], s["fmt"], s["cz"], s["why"] = rule_score(s, cfg, now)
        print(s["score"], s["fmt"], s["cz"], s["sources"], s["title"], s["why"])
    assert len(st) == 2 and st[0]["score"] >= 80 and st[0]["fmt"] == "reel" and st[0]["cz"] and st[1]["fmt"] == "skip"
    print("SELFTEST OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    ap.add_argument("--dry", action="store_true", help="nic neposílat")
    ap.add_argument("--test-push", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    cfg = load_config()
    if a.test_push:
        log(f"NTFY_TOPIC: {'nastavený (' + str(len(cfg['ntfy_topic'])) + ' znaků)' if cfg['ntfy_topic'] else 'CHYBÍ – zkontroluj Secrets'}; "
            f"GEMINI_KEY: {'nastavený' if cfg['gemini_api_key'] else 'chybí (nevadí)'}")
        ok = ntfy(cfg, "fotbaLOVE Radar v cloudu ✅", "Zkušební notifikace z GitHubu. Radar teď běží bez PC.", priority="default")
        log("Zkušební notifikace odeslána." if ok else "Nic neodesláno – chybí NTFY_TOPIC.")
        return 0 if ok else 1
    scan(cfg, a.data, dry=a.dry)


if __name__ == "__main__":
    sys.exit(main())
