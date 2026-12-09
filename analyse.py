#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
مرصد — طبقة التحليل.

بتقرا اللي اتجمع في المخزن وبتجاوب سؤالين: إيه اللي بيتحرك في السوق دلوقتي،
وإيه البوست اللي المفروض يتعمل عنه الأسبوع ده.

كل رقم هنا بيتحسب من صفوف موجودة في قاعدة البيانات، وكل سطر بيرجع للأساس بتاعه.
لو عنصر واحد مش كفاية نقول حاجة، بنقول "مش كفاية بيانات" بدل ما نطلع رقم.

مفيش نت، مفيش مكتبات برة بايثون، ومفيش أي تعديل على العناصر — بس قراية وعدّ،
وتسجيل لقطة يومية في جدولين جداد (append-only) عشان يقدر يسأل عن الشهر اللي فات بعدين.
"""

import math
import re
from datetime import datetime, timedelta

# ---------------------------------------------------------------- نصوص عربية

_DIACRITICS = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")
_PUNCT = re.compile(r"[^\w\u0600-\u06ff]+", re.UNICODE)
_DIGITS = re.compile(r"[0-9\u0660-\u0669]+")

_AR_MAP = {
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ى": "ي", "ئ": "ي", "ؤ": "و", "ة": "ه",
}

STOP = set("""
في من علي عن الي الى مع هذا هذه هذة ذلك تلك التي الذي اللي اللذين كان كانت يكون تكون
ان لا ما هو هي هم هن كل بعض بعد قبل بين عند قد لو ثم او و لكن كما حتي منذ خلال بسبب
نحو اكثر اكثر افضل اقل جديد جديده عام العام اليوم امس غدا الان حاليا ايضا فقط جدا
عبر ضد حول دون بدون ضمن حسب اي انه انها وقال قالت قال ذكرت نشر موقع صفحه تقرير
the a an and or of to in for on with at by from is are was were be been this that
these those it its as not no new news how what why who when where will can could
""".split())


def norm(text):
    if not text:
        return ""
    s = str(text).lower()
    s = _DIACRITICS.sub("", s)
    for a, b in _AR_MAP.items():
        s = s.replace(a, b)
    s = _PUNCT.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def tokens(text):
    out = []
    for t in norm(text).split():
        if len(t) < 3 or t in STOP:
            continue
        if t.isdigit():
            continue
        out.append(t)
    return out


_EMOJI = re.compile("["
                     "\U0001F300-\U0001FAFF"
                     "\U00002600-\U000027BF"
                     "\U0001F1E6-\U0001F1FF"
                     "\U00002190-\U000021FF"
                     "\U0000FE0F\U0000200D\U00002B00-\U00002BFF"
                     "]+", re.UNICODE)


def clean_title(text, limit=120):
    """عنوان من غير إيموجي ولا مسافات زيادة، مقطوع عند حد."""
    s = _EMOJI.sub(" ", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip(" -–—:،,")
    return s[:limit].strip()


def md_link(label, url):
    """اسم بدل اللينك الطويل في النص الخام."""
    if not url:
        return label
    return "[%s](%s)" % (label, url)


def _li(text):
    """«لـ» صح: للفريلانسر مش لـالفريلانسر."""
    t = (text or "").strip()
    if t.startswith("ال") and len(t) > 3:
        return "لل" + t[2:]
    return "لـ" + t


def fmt_num(n):
    try:
        return "{:,}".format(int(n))
    except Exception:
        return str(n)


def fmt_day(iso_day):
    return iso_day or "—"


def local_today():
    return datetime.now().astimezone().date()


# ---------------------------------------------------------------- الجداول

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_daily (
    day TEXT NOT NULL,
    tag TEXT NOT NULL,
    items INTEGER,
    stories INTEGER,
    sources INTEGER,
    engagement REAL,
    computed_at TEXT,
    PRIMARY KEY (day, tag)
);
CREATE TABLE IF NOT EXISTS story_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    tag TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title TEXT,
    sources INTEGER,
    engagement REAL,
    first_seen TEXT,
    UNIQUE (day, tag, fingerprint)
);
CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    window_start TEXT,
    window_end TEXT,
    items INTEGER,
    stories INTEGER,
    movers INTEGER,
    computed_at TEXT
);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


# ---------------------------------------------------------------- التجميع

def _cluster(rows, threshold=0.5, max_candidates=400):
    """بيدمج نفس الخبر اللي جاي من أكتر من مصدر في قصة واحدة.

    بيرجع [(tokens, [rows], sources)] — المقارنة على تقاطع الكلمات مع حد أدنى.
    """
    clusters = []
    index = {}
    for row in rows:
        toks = set(row["tokens"])
        if not toks:
            clusters.append({"tokens": set(), "items": [row], "sources": {row["source_key"]}})
            continue
        candidates = set()
        for t in toks:
            for cid in index.get(t, ()):
                candidates.add(cid)
        best_id, best_sim = None, 0.0
        for cid in list(candidates)[:max_candidates]:
            cl = clusters[cid]
            inter = len(toks & cl["tokens"])
            if inter < 3:
                continue
            # معامل التغطية: بيمسك نفس الخبر حتى لو عنوان مصدر أطول من التاني
            sim = inter / float(min(len(toks), len(cl["tokens"])))
            if sim > best_sim:
                best_sim, best_id = sim, cid
        if best_id is not None and best_sim >= threshold:
            cl = clusters[best_id]
            cl["items"].append(row)
            cl["tokens"] |= toks
            cl["sources"].add(row["source_key"])
        else:
            clusters.append({"tokens": toks, "items": [row], "sources": {row["source_key"]}})
            cid = len(clusters) - 1
            for t in toks:
                index.setdefault(t, []).append(cid)
    return clusters


def _fingerprint(cluster):
    toks = sorted(cluster["tokens"])
    return "|".join(toks[:12])


def _engagement(row):
    vals = [row.get(k) for k in ("views", "score", "likes", "comments")]
    vals = [v for v in vals if isinstance(v, (int, float)) and v > 0]
    return max(vals) if vals else 0.0


def _load_items(conn, start_day, end_day):
    rows = conn.execute(
        "SELECT i.id, i.source_key, i.kind, i.url, i.title, i.text, i.lang, i.day_local, "
        "       i.published_at, "
        "       MAX(CASE WHEN m.name='views' THEN m.value END) AS views, "
        "       MAX(CASE WHEN m.name='score' THEN m.value END) AS score, "
        "       MAX(CASE WHEN m.name='likes' THEN m.value END) AS likes, "
        "       MAX(CASE WHEN m.name='comments' THEN m.value END) AS comments "
        "FROM items i LEFT JOIN metrics m ON m.item_id=i.id "
        "WHERE i.day_local>=? AND i.day_local<=? "
        "GROUP BY i.id ORDER BY i.day_local DESC",
        (start_day, end_day)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tokens"] = tokens((d.get("title") or "") + " " + (d.get("text") or "")[:400])
        d["title_tokens"] = tokens(d.get("title") or "")
        d["eng"] = _engagement(d)
        out.append(d)
    return out


def _match_tags(cfg, title, body=""):
    """{tag: strength} — 2 لو الكلمة في العنوان، 1 لو في النص بس."""
    hay_title = norm(title)
    hay_all = hay_title + " " + norm(body)
    out = {}
    for tag in cfg.get("tags", []):
        skip = False
        for bad in tag.get("exclude", []):
            b = norm(bad)
            if b and b in hay_all:
                skip = True
                break
        if skip:
            continue
        for term in tag.get("terms", []):
            t = norm(term)
            if not t:
                continue
            word = len(t) <= 4 and re.match(r"^[a-z]+$", t)
            pat = ("\\b" + re.escape(t) + "\\b") if word else re.escape(t)
            if re.search(pat, hay_title):
                out[tag["tag"]] = 2
                break
            if re.search(pat, hay_all):
                out.setdefault(tag["tag"], 1)
    return out


def _is_product_launch(title):
    """إعلان منتج على هاكر نيوز مش خبر سوق — مبيتحسبش في الموضوعات."""
    t = (title or "").strip().lower()
    return t.startswith("show hn:") or t.startswith("launch hn:")


def _source_labels(cfg):
    out = {}
    for s in cfg.get("sources", []):
        out[s.get("key")] = s.get("label_ar") or s.get("key")
    out.setdefault("google_news_ar", "جوجل نيوز عربي")
    out.setdefault("google_news_en", "جوجل نيوز إنجليزي")
    out.setdefault("youtube", "يوتيوب")
    out.setdefault("hn", "هاكر نيوز")
    out.setdefault("rss", "مواقع ومدونات")
    out.setdefault("telegram", "تليجرام")
    return out


# ---------------------------------------------------------------- الزوايا

def _audience(tag, cfg):
    seg = tag.get("segment")
    if seg == "freelancers":
        return "الفريلانسر المصري"
    if seg == "companies":
        return "مدير HR في شركة من 50 لـ200"
    return "الجمهور اللي بيتابع المجال ده"


def _angle(tag, stat, cfg):
    """زاوية واحدة محددة، مبنية على اللي اتجمع فعلًا — من غير كلام عام."""
    label = tag.get("label_ar") or tag["tag"]
    audience = _audience(tag, cfg)
    top = stat.get("top_story")
    kw = stat.get("top_term") if stat.get("top_term_on_topic") else None
    n = stat.get("n") or 0
    change = stat.get("change_pct")
    yt = stat.get("top_youtube")

    if top and top.get("sources", 0) >= 2:
        return ("فيديو 3 دقايق على الخبر اللي اتكرر في %d مصادر: «%s». "
                "قول يعني إيه %s، و3 خطوات يعملها الأسبوع ده، واقفل بسؤال عن %s."
                % (top["sources"], clean_title(top["title"], 110), _li(audience), kw or label))
    if yt and yt.get("views"):
        return ("فيديو رد على «%s» (%s مشاهدة): خد الوعد اللي في العنوان وقايسه بالواقع عند %s، "
                "واقفل بمراجعة 15 دقيقة."
                % (clean_title(yt["title"], 100), fmt_num(yt["views"]), audience))
    if change is not None and change >= 40:
        hook = (" منها «%s»" % clean_title(top["title"], 90)) if top and top.get("title") else ""
        return ("كاروسيل 6 سلايد من %s عنصر اتجمعوا في %s%s: كل سلايد جملة من اللي اتكتب فعلًا، "
                "والسلايد الأخير رأيك في %s وإزاي يتحول لفلوس عند %s."
                % (fmt_num(n), label, hook, kw or label, audience))
    if tag.get("segment") == "companies":
        story = top["title"] if top and top.get("title") else None
        if story:
            return ("بوست لمدير HR: خد الخبر «%s» وقول إيه اللي بيفرق فعلًا في تدريب فريق 50–200 واحد، "
                    "واهدي البوست لعرض تدريب داخلي 3 ساعات." % clean_title(story, 100))
        return ("بوست لمدير HR: «%s مش مشكلة تدريب، مشكلة مين المسؤول» — هات 3 أمثلة من اللي اتجمع "
                "وقول المهارة اللي بتتكرر في الإعلانات." % (kw or label))
    if top and top.get("title"):
        return ("بوست تحليلي على «%s»: إيه اللي يعني %s، ومثال واحد من شغلك، وآخر سطر سؤال يفتح كلام."
                % (clean_title(top["title"], 100), _li(audience)))
    return ("3 بوستات قصيرة، كل واحد يشرح %s بمثال من %s عنصر اتجمعوا الأسبوع ده، "
            "وآخر بوست فيه عرض واضح %s." % (kw or label, fmt_num(n), _li(audience)))


# ---------------------------------------------------------------- الحساب

def _window(days, today=None):
    today = today or local_today()
    start = today - timedelta(days=days - 1)
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    return start, today, prev_start, prev_end


def analyse(conn, cfg, days=7, top_n=None, threshold=None, today=None):
    """بيرجع dict كامل: الأرقام، الموضوعات اللي بتتحرك، واللي مش كفاية فيه بيانات."""
    ensure_schema(conn)
    th = cfg.get("thresholds", {})
    min_n = int(th.get("min_items_for_number", 5))
    an = cfg.get("analysis", {}) or {}
    days = int(an.get("window_days", days) or days)
    top_n = int(top_n or an.get("top_n", 4) or 4)
    threshold = float(threshold if threshold is not None else an.get("dedupe_threshold", 0.5))
    start, today, prev_start, prev_end = _window(days, today)
    start_s, today_s = start.isoformat(), today.isoformat()
    prev_start_s, prev_end_s = prev_start.isoformat(), prev_end.isoformat()

    now_items = _load_items(conn, start_s, today_s)
    prev_items = _load_items(conn, prev_start_s, prev_end_s)
    labels = _source_labels(cfg)

    # القصص بعد دمج المكرر — على مستوى كل المخزن
    all_clusters = _cluster(now_items, threshold)
    prev_clusters = _cluster(prev_items, threshold)
    stories_now = len(all_clusters)
    stories_prev = len(prev_clusters)

    global_phrases = {}
    for it in now_items:
        toks = it.get("title_tokens") or []
        for a, b in zip(toks, toks[1:]):
            k = a + " " + b
            global_phrases[k] = global_phrases.get(k, 0) + 1

    tags = cfg.get("tags", [])
    tag_map = {t["tag"]: t for t in tags}
    per_tag_now = {t["tag"]: [] for t in tags}
    per_tag_prev = {t["tag"]: [] for t in tags}
    for it in now_items:
        if _is_product_launch(it.get("title")):
            it["strength"] = {}
            continue
        it["strength"] = _match_tags(cfg, it.get("title") or "", (it.get("text") or "")[:800])
        # العضوية في موضوع بتيجي من العنوان بس — النص الكامل بيجيب أخبار ملهاش علاقة
        for tag_key, strength in it["strength"].items():
            if strength >= 2:
                per_tag_now.setdefault(tag_key, []).append(it)
    for it in prev_items:
        if _is_product_launch(it.get("title")):
            it["strength"] = {}
            continue
        it["strength"] = _match_tags(cfg, it.get("title") or "", (it.get("text") or "")[:800])
        for tag_key, strength in it["strength"].items():
            if strength >= 2:
                per_tag_prev.setdefault(tag_key, []).append(it)

    stats = []
    for tag in tags:
        key = tag["tag"]
        now_rows = per_tag_now.get(key, [])
        prev_rows = per_tag_prev.get(key, [])
        clusters = _cluster(now_rows, threshold) if now_rows else []
        sources = sorted({r["source_key"] for r in now_rows})
        eng_rows = [r for r in now_rows if r["eng"] > 0]
        eng = max((r["eng"] for r in eng_rows), default=0)
        n_now, n_prev = len(now_rows), len(prev_rows)
        change = None
        if n_prev >= min_n and n_now >= 1:
            change = round((n_now - n_prev) * 100.0 / n_prev)

        top_cluster = None
        if clusters:
            best = max(clusters, key=lambda c: (len(c["sources"]),
                                                max((i["eng"] for i in c["items"]), default=0),
                                                len(c["items"])))
            main = max(best["items"], key=lambda i: (i["eng"], i.get("day_local") or ""))
            top_cluster = {"title": clean_title(main.get("title") or ""), "url": main.get("url") or "",
                           "sources": len(best["sources"]), "items": len(best["items"]),
                           "source_keys": sorted(best["sources"])}

        counter = {}
        for r in now_rows:
            for t in r["tokens"]:
                counter[t] = counter.get(t, 0) + 1
        label_tokens = set(tokens(tag.get("label_ar") or "")) | set(tokens(key))
        label_bare = {t[2:] if t.startswith("ال") and len(t) > 4 else t for t in label_tokens}

        def generic(word):
            w = word[2:] if word.startswith("ال") and len(word) > 4 else word
            return w in label_bare

        phrases = {}
        for r in now_rows:
            toks = r.get("title_tokens") or r["tokens"]
            for a, b in zip(toks, toks[1:]):
                if generic(a) and generic(b):
                    continue
                k = a + " " + b
                phrases[k] = phrases.get(k, 0) + 1
        top_term = None
        # التعبير المميز للموضوع: بيتكرر فيه أكتر بكتير من باقي المخزن (lift)
        scored = []
        for k, cnt in phrases.items():
            if cnt < 3:
                continue
            g = global_phrases.get(k, cnt)
            scored.append((cnt * cnt / float(g), cnt, k))
        scored.sort(reverse=True)
        if scored:
            top_term = scored[0][2]
        if not top_term:
            best = (0, None)
            for term, cnt in counter.items():
                if generic(term) or len(term) < 4:
                    continue
                if cnt > best[0]:
                    best = (cnt, term)
            if best[1] and best[0] >= 3:
                top_term = best[1]

        yt_rows = [r for r in now_rows if (r.get("views") or 0) > 0]
        top_youtube = None
        if yt_rows:
            best_yt = max(yt_rows, key=lambda r: r["views"])
            top_youtube = {"title": best_yt.get("title") or "", "url": best_yt.get("url") or "",
                           "views": int(best_yt["views"])}

        momentum = 1.0 + min(max(change or 0, -50), 200) / 200.0
        breadth = 1.0 + 0.15 * min(len(sources), 5)
        score = len(clusters) * momentum * breadth + 0.5 * math.log1p(eng)

        on_topic = False
        if top_term:
            for term in (tag.get("terms") or []):
                nt = norm(term)
                if nt and nt in norm(top_term):
                    on_topic = True
                    break
        stat = {
            "tag": key, "top_term_on_topic": on_topic, "label": tag.get("label_ar") or key, "segment": tag.get("segment"),
            "n": n_now, "n_prev": n_prev, "change_pct": change, "stories": len(clusters),
            "sources": len(sources), "source_keys": sources, "engagement": eng,
            "engagement_items": len(eng_rows),
            "top_story": top_cluster, "top_term": top_term, "top_youtube": top_youtube,
            "score": round(score, 2), "sufficient": n_now >= min_n,
            "comparable": change is not None,
            "evidence": [{"title": clean_title(c["items"][0].get("title") or ""),
                          "url": c["items"][0].get("url") or "",
                          "source": labels.get(c["items"][0]["source_key"], c["items"][0]["source_key"]),
                          "sources": len(c["sources"]),
                          "title_hit": max((i.get("strength", {}).get(key, 0) for i in c["items"]), default=0)}
                         for c in sorted(clusters, key=lambda c: (-max((i.get("strength", {}).get(key, 0)
                                                                        for i in c["items"]), default=0),
                                                                  -len(c["sources"]),
                                                                  -max((i["eng"] for i in c["items"]), default=0)))[:3]],
        }
        stat["angle"] = _angle(tag_map.get(key, tag), stat, cfg)
        stats.append(stat)

    ranked = [s for s in stats if s["sufficient"] and s["stories"] > 0]
    ranked.sort(key=lambda s: -s["score"])
    movers = ranked[:top_n]
    thin = [s for s in stats if not s["sufficient"]]

    result = {
        "window": {"start": start_s, "end": today_s, "days": days,
                   "prev_start": prev_start_s, "prev_end": prev_end_s},
        "items_now": len(now_items), "items_prev": len(prev_items),
        "stories_now": stories_now, "stories_prev": stories_prev,
        "sources_now": len({r["source_key"] for r in now_items}),
        "labels": labels, "min_n": min_n, "threshold": threshold,
        "movers": movers, "thin": thin, "all_stats": stats,
        "computed_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"),
    }
    _store(conn, result, movers)
    return result


def _store(conn, res, movers):
    """تسجيل لقطة يومية — إضافة بس، من غير أي حذف."""
    w = res["window"]
    now_s = res["computed_at"]
    for s in res["all_stats"]:
        conn.execute(
            "INSERT OR REPLACE INTO topic_daily(day,tag,items,stories,sources,engagement,computed_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (w["end"], s["tag"], s["n"], s["stories"], s["sources"], s["engagement"], now_s))
        if s.get("top_story"):
            conn.execute(
                "INSERT OR IGNORE INTO story_log(day,tag,fingerprint,title,sources,engagement,first_seen) "
                "VALUES(?,?,?,?,?,?,?)",
                (w["end"], s["tag"], (s["top_story"]["title"] or "")[:60],
                 (s["top_story"]["title"] or "")[:300], s["top_story"]["sources"],
                 s["engagement"], now_s))
    conn.execute(
        "INSERT INTO analysis_runs(day,window_start,window_end,items,stories,movers,computed_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (w["end"], w["start"], w["end"], res["items_now"], res["stories_now"], len(movers), now_s))
    conn.commit()


# ---------------------------------------------------------------- النص

def _change_text(s, min_n):
    if s["change_pct"] is not None:
        sign = "+" if s["change_pct"] >= 0 else ""
        return "%s%d%% عن الأسبوع اللي فات" % (sign, s["change_pct"])
    if s["n_prev"] == 0:
        return "مفيش بيانات للأسبوع اللي فات"
    return "المقارنة مش ممكنة (%d عنصر الأسبوع اللي فات والحد الأدنى %d)" % (s["n_prev"], min_n)


def _mover_block(idx, s, labels, min_n):
    out = []
    out.append("### %d) %s — %s عنصر، %s قصة، %d مصادر، %s"
               % (idx, s["label"], fmt_num(s["n"]), fmt_num(s["stories"]),
                  s["sources"], _change_text(s, min_n)))
    out.append("")
    move = []
    if s.get("top_story") and s["top_story"]["sources"] >= 2:
        move.append("الخبر اللي اتكرر في %d مصادر: «%s»." % (
            s["top_story"]["sources"], clean_title(s["top_story"]["title"], 120)))
    if s.get("top_term") and s.get("top_term_on_topic"):
        kind = "تعبير" if " " in s["top_term"] else "كلمة"
        move.append("أكتر %s بيتكرر في عناصره: «%s»." % (kind, s["top_term"]))
    if s["engagement"]:
        move.append("أعلى تفاعل على عنصر واحد: %s، و%s عنصر عندهم أرقام تفاعل متاحة."
                    % (fmt_num(s["engagement"]), fmt_num(s.get("engagement_items", 0))))
    if not move:
        move.append("عناصره مبعثرة على %s قصة من غير خبر واحد مسيطر." % fmt_num(s["stories"]))
    out.append("**اللي بيتحرك:** " + " ".join(move))
    out.append("")
    if s["evidence"]:
        ev = []
        for e in s["evidence"][:2]:
            line = "«%s» — %s" % (clean_title(e["title"], 110), md_link(e["source"], e["url"]))
            ev.append(line)
        out.append("**الدليل:** " + "؛ ".join(ev))
        out.append("")
    out.append("**زاوية تنفذها:** " + s["angle"])
    out.append("")
    return out


def report_section(conn, cfg, days=7, top_n=None, today=None):
    """نص عربي جاهز يتحط في أول التقرير قبل أي جدول."""
    res = analyse(conn, cfg, days=days, top_n=top_n, today=today)
    w = res["window"]
    L = []
    add = L.append
    add("## اللي بيتحرك في السوق دلوقتي")
    add("")
    add("**الأساس:** %s عنصر من %d مصادر، من %s لـ%s (%d أيام). المقارنة مع %s إلى %s. "
        "بعد دمج الخبر اللي جاي من أكتر من مصدر: **%s قصة مختلفة** الأسبوع ده مقابل %s الأسبوع اللي فات."
        % (fmt_num(res["items_now"]), res["sources_now"], w["start"], w["end"], w["days"],
           w["prev_start"], w["prev_end"], fmt_num(res["stories_now"]), fmt_num(res["stories_prev"])))
    add("")
    if res["items_prev"] == 0:
        add("> المقارنة الأسبوعية مش ممكنة لسه: مفيش عناصر متجمعة من الأسبوع اللي فات في المخزن. "
            "الترتيب تحت مبني على عدد العناصر وعدد القصص وعدد المصادر والتفاعل، مش على التغيير.")
        add("")
    if not res["movers"]:
        add("مفيش موضوع واحد فيه عناصر كفاية (%d على الأقل) عشان أقول عليه بيتحرك. "
            "ده مش رأي، ده اللي المخزن فيه." % res["min_n"])
        add("")
    for i, s in enumerate(res["movers"], 1):
        for line in _mover_block(i, s, res["labels"], res["min_n"]):
            add(line)

    thin_some = [s for s in res["thin"] if s["n"] > 0]
    thin_zero = [s for s in res["thin"] if s["n"] == 0]
    if thin_some or thin_zero:
        add("### اللي مش كفاية فيه بيانات")
        add("")
        for s in sorted(thin_some, key=lambda x: -x["n"])[:6]:
            add("- %s: %s عنصر في %d أيام (الحد الأدنى للرقم %d) — مبقولش عليه بيتحرك ولا بيقل."
                % (s["label"], fmt_num(s["n"]), w["days"], res["min_n"]))
        if thin_zero:
            names = "، ".join(s["label"] for s in thin_zero[:6])
            add("- %s: صفر عناصر في الفترة دي، فمفيش أي حكم." % names)
        add("")

    add("### اللي البيانات دي مش بتقوله")
    add("")
    add("- دي كمية الكلام المنشور عن الموضوع، مش حجم الطلب عليه. مفيش أرقام بحث ولا مبيعات هنا.")
    add("- المقارنة أسبوع بأسبوع بالعدد. عنصر واحد كبير (خبر عاجل) ممكن يرفع موضوع لوحده.")
    add("- الأخبار المتكررة بتتدمج بالكلمات، فالخبر اللي اتعاد صياغته بكلمات مختلفة تمامًا بيتحسب قصة تانية.")
    add("- التفاعل متاح من يوتيوب وهاكر نيوز بس؛ المصادر التانية بتدخل بالعدد مش بالتفاعل.")
    add("")
    return "\n".join(L), res


def history(conn, days=30, today=None):
    """آخر N يوم من اللقطات اليومية — عشان يسأل عن الشهر اللي فات."""
    ensure_schema(conn)
    today = today or local_today()
    start = (today - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT day, tag, items, stories, sources FROM topic_daily WHERE day>=? "
        "ORDER BY day DESC, items DESC", (start,)).fetchall()
    return [dict(r) for r in rows]


def self_test():
    """اختبار المنطق على بيانات مصطنعة — مش بيلمس مخزن حقيقي."""
    import sqlite3 as _sq
    fails = []

    def check(name, cond, extra=""):
        print(("OK   " if cond else "FAIL ") + name + ((" - " + extra) if extra and not cond else ""))
        if not cond:
            fails.append(name)

    # دمج المكرر
    a = {"tokens": tokens("مصر تطلق برنامج تدريب رقمي لاكثر من 300 الف شاب"), "source_key": "s1"}
    b = {"tokens": tokens("مصر تطلق برنامج تدريب رقمي لـ 300 ألف شاب لسد احتياجات السوق"), "source_key": "s2"}
    c = {"tokens": tokens("فيزا العمل الحر في فرنسا الانواع والشروط"), "source_key": "s3"}
    cl = _cluster([dict(a), dict(b), dict(c)])
    check("same story from two sources becomes one cluster", len(cl) == 2, str(len(cl)))
    check("different stories stay separate",
          any(len(x["items"]) == 1 for x in cl) and any(len(x["sources"]) == 2 for x in cl))

    # عنوان من غير إيموجي
    check("titles drop emoji", "\U0001F4B5" not in clean_title("تعلم العمل الحر 💵😃 من الصفر"))

    # قاعدة البيانات الفاضية ما بتكسرش
    conn = _sq.connect(":memory:")
    conn.row_factory = _sq.Row
    cfg = {"tags": [{"tag": "t1", "label_ar": "موضوع", "terms": ["تدريب"], "segment": None}],
           "thresholds": {"min_items_for_number": 5}, "analysis": {"top_n": 3}}
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, source_key TEXT, kind TEXT, url TEXT,"
        " title TEXT, text TEXT, lang TEXT, day_local TEXT, published_at TEXT);"
        "CREATE TABLE IF NOT EXISTS metrics(item_id INTEGER, name TEXT, value REAL);")
    ensure_schema(conn)
    text, res = report_section(conn, cfg)
    check("empty store gives a text, not a crash",
          isinstance(text, str) and ("مش كفاية" in text or "مفيش" in text), text[:80])
    check("empty store has no movers", res["movers"] == [])
    check("snapshot tables are written", conn.execute("SELECT COUNT(*) n FROM analysis_runs").fetchone()["n"] == 1)

    # زاوية دايمًا موجودة
    stat = {"n": 12, "change_pct": 60, "top_story": None, "top_youtube": None, "top_term": None,
            "top_term_on_topic": False}
    ang = _angle({"tag": "t1", "label_ar": "موضوع", "segment": "freelancers"}, stat, cfg)
    check("angle is always a non-empty sentence", isinstance(ang, str) and len(ang) > 20)

    print("")
    if fails:
        print("RESULT %d checks failed: %s" % (len(fails), ", ".join(fails)))
        return 1
    print("RESULT all checks passed")
    return 0


if __name__ == "__main__":
    import json
    import sqlite3
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent
    db = root / "data" / "marsad.db"
    cfg_path = root / "config.json"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "report":
        text, res = report_section(conn, cfg)
        print(text)
    elif cmd == "self-test":
        sys.exit(self_test())
    elif cmd == "history":
        for r in history(conn):
            print(r["day"], r["tag"], r["items"], r["stories"], r["sources"])
    else:
        print("usage: analyse.py [report|history]")
