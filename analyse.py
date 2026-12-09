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

import collections
import math
import re
from datetime import date, datetime, timedelta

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
    """عنوان من غير إيموجي ولا مسافات زيادة، ومقطوع عند آخر كلمة كاملة."""
    s = _EMOJI.sub(" ", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip(" -–—:،,")
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sp = cut.rfind(" ")
    if sp >= int(limit * 0.5):
        cut = cut[:sp]
    return cut.rstrip(" -–—:،,") + "…"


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


def _nw(n, one, two, few, many):
    """عدد مع الكلمة الصح: «عنصر واحد»، «عنصرين»، «8 عناصر»، «59 عنصر»."""
    n = int(n or 0)
    if n == 1:
        return one
    if n == 2:
        return two
    if 3 <= n <= 10:
        return "%d %s" % (n, few)
    return "%d %s" % (n, many)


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


def _is_fresh(item, start_day, today_day):
    """عنصر جديد فعلًا ولا حاجة قديمة رجعت تظهر تاني؟ (فيديو من 2019 مش حركة السوق النهاردة)"""
    pub = (item.get("published_at") or "")[:10]
    if not pub or len(pub) != 10:
        return True
    try:
        d = date.fromisoformat(pub)
    except Exception:
        return True
    t = date.fromisoformat(today_day)
    return (t - d).days <= 90


_JOB_WORDS = ("مطلوب", "وظيفة", "وظائف", "فرصة عمل", "فرص عمل", "تعلن", "توظيف",
              "hiring", "job", "vacancy", "recruit", "we are hiring")
_JOB_STRONG = ("مطلوب", "hiring", "vacancy", "we are hiring", "recruit", "تعلن", "توظيف")

def _is_fresh(item, start_day, today_day):
    """عنصر جديد فعلًا ولا حاجة قديمة رجعت تظهر تاني؟ (فيديو من 2019 مش حركة السوق النهاردة)"""
    pub = (item.get("published_at") or "")[:10]
    if not pub or len(pub) != 10:
        return True
    try:
        d = date.fromisoformat(pub)
    except Exception:
        return True
    t = date.fromisoformat(today_day)
    return (t - d).days <= 90


_JOB_WORDS = ("مطلوب", "وظيفة", "وظائف", "فرصة عمل", "فرص عمل", "تعلن", "توظيف",
              "hiring", "job", "vacancy", "recruit", "we are hiring")
_JOB_STRONG = ("مطلوب", "hiring", "vacancy", "we are hiring", "recruit", "تعلن", "توظيف")


def _looks_like_job(title):
    t = (title or "").lower()
    return any(w in t for w in _JOB_WORDS)


def _job_score(title):
    t = (title or "").lower()
    return sum(2 for w in _JOB_STRONG if w in t) + sum(1 for w in _JOB_WORDS if w in t)


# كل زاوية ليها قفلتها الخاصة — ممنوع نفس الجملة الأخيرة في تقرير واحد
_CLOSE = {
    "repeated_story": (
        "واقفل بسؤال مفتوح واحد: مين فيكم شاف الخبر ده؟",
        "واقفل بطلب واحد: «ابعتلي اسم الشركة وأنا أقولك إيه اللي محتاج تدريب فعلًا» — مش بعرض ورشة في البوست."),
    "repeated_story_flip": (
        "وأول 5 ردود جدية تاخد تشخيص مجاني 20 دقيقة، مفيش حاجة تتباع في البوست نفسه.",
        "وأول 5 ردود من مديري HR تاخد مراجعة مجانية لخطة التدريب بتاعتهم."),
    "repeated_story_company": (
        "واقفل بعرض ورشة 3 ساعات بتتقاس قبل وبعد، على الخبر نفسه مش على شركة.",
        "واقفل بعرض ورشة 3 ساعات بتتقاس قبل وبعد، مش بدعوة عامة للتواصل."),
    "hiring_signal": (
        "واقفل بـ«ابعتلي الـCV وأنا أقولك ناقصك إيه» — ده اللي بيخلي الناس ترد.",
        "واقفل بـ«ابعتلي إعلانات الشغل اللي بتوظفها وأنا أقولك المهارة اللي بتدفع فيها أكتر»."),
    "volume_no_repeat": (
        "واقفل بـ«ابعتلي كلمة (ليستة) وأنا أبعتهالك» بدل أي دعوة بيع.",
        "واقفل بـ«ابعتلي (ليستة) وأنا أبعتهالك» — ورق مش عرض."),
    "breadth": (
        "واقفل بدعوة لتشخيص مجاني 20 دقيقة، مش بدعوة للشراء.",
        "واقفل بعرض الورشة على مدير HR، وسيب التشخيص للفريلانسر."),
    "hiring_signal_soft": (
        "واقفل بسؤال: المهارة دي عندك ولا لأ؟ الردود هتقولك مين محتاج إيه.",
        "واقفل بسؤال: الشركة بتوظف على المهارة دي ولا بتدرب عليها؟"),
    "decline": (
        "واقفل بسؤال: إيه اللي اتغير في شغلك انت؟ الردود هي اللي هتقولك تعمل إيه.",
        "واقفل بسؤال: الشركة بتدفع في الحاجة دي أكتر ولا أقل من السنة اللي فاتت؟"),
    "growth": (
        "واقفل بـ«لو ده اللي بتشتغل فيه، ابعتلي وأنا أقولك تبدأ منين».",
        "واقفل بـ«لو الشركة بتشتري الحاجة دي، ابعتلي وأنا أقولك تقيسها إزاي»."),
    "fresh_video": (
        "واقفل بسؤال للجمهور اللي شاف الفيديو، واللي يرد أبعتله موعد 20 دقيقة.",
        "واقفل بسؤال لمدير HR اللي شاف الفيديو، واللي يرد أبعتله أجندة الورشة."),
    "story_react": (
        "واقفل بسؤال واحد صريح، واللي يرد ابعتله الليستة.",
        "واقفل بسؤال واحد صريح لمدير HR، واللي يرد ابعتله أجندة الورشة."),
    "companies_default": (
        "واقفل بعرض ورشة 3 ساعات بتتقاس قبل وبعد.",
        "واقفل بعرض ورشة 3 ساعات بتتقاس قبل وبعد."),
    "default_freelancer": (
        "وآخر بوست فيه دعوة واضحة: تشخيص مجاني 20 دقيقة.",
        "وآخر بوست فيه دعوة واضحة: مراجعة مجانية لخطة التدريب."),
}


def _close(shape, seg):
    pair = _CLOSE.get(shape) or _CLOSE["default_freelancer"]
    return pair[1] if seg == "companies" else pair[0]


def _angle(tag, stat, cfg, used=None):
    """(شكل الزاوية، نصها) — كل شكل بيتستخدم مرة واحدة في التقرير، والزاوية مبنية على دليل مش على قالب."""
    used = used or set()
    label = tag.get("label_ar") or tag["tag"]
    audience = _audience(tag, cfg)
    seg = tag.get("segment")
    top = stat.get("top_story") or {}
    n = stat.get("n") or 0
    stories = stat.get("stories") or 0
    srcs = stat.get("sources") or 0
    change = stat.get("change_pct")
    src_names = [stat.get("label_sources", {}).get(k, k) for k in (top.get("source_keys") or [])][:3]
    src_txt = "، ".join(src_names) if src_names else "أكتر من مصدر"
    story = clean_title(top.get("title") or "", 110)
    job_ads = stat.get("job_ads") or 0
    job_ratio = (job_ads / float(n)) if n else 0.0
    ads_sample = (stat.get("job_ad_titles") or [label])[0]
    cands = []

    def add(pri, shape, body):
        cands.append((pri, shape, body.strip() + " " + _close(shape, seg)))

    if top and top.get("sources", 0) >= 2 and story:
        add(10, "repeated_story", (
            "ريل 60 ثانية على «{story}» — الخبر ده جه من {nsrc} مصادر ({srcs})، يعني {label} بقت على "
            "طاولة ناس كتير. قول {aud} إيه اللي يتغير في شغله الأسبوع ده بسببه."
        ).format(story=story, nsrc=top["sources"], srcs=src_txt, label=label, aud=_li(audience)))
        add(9.5, "repeated_story_flip", (
            "بوست سؤال: «{story}» اتكرر في {nsrc} مصادر ({srcs}). اقلبه لسؤال {aud}: مين فيهم هيتأثر "
            "فعلًا النهاردة، واستنى الردود قبل ما تبيع أي حاجة."
        ).format(story=story, nsrc=top["sources"], srcs=src_txt, aud=_li(audience)))
        if seg == "companies":
            add(9.6, "repeated_story_company", (
                "بوست لمدير HR في شركة 50–200: «{story}» (اتكرر في {nsrc} مصادر). اطلب منه يقيس حاجة "
                "واحدة قبل أي تدريب — لأن اللي بيوافق على ميزانية تدريب محتاج رقم مش كلام."
            ).format(story=story, nsrc=top["sources"]))

    if job_ads >= 3 and job_ratio >= 0.6:
        add(8.5, "hiring_signal", (
            "بوست للفريلانسر اللي بيدور على شغل: {ads} في {label} الأسبوع ده (منهم «{sample}»)، والمهارة "
            "اللي بتتكرر فيهم هي اللي بتتدفع. اعمل ليستة المهارات من الإعلانات نفسها، وقول ناقص مين إيه."
        ).format(ads=_nw(job_ads, "إعلان شغل واحد", "إعلانين شغل", "إعلانات شغل", "إعلان شغل"),
                 label=label, sample=ads_sample))

    if change is not None and change <= -25:
        add(8.4 if change <= -40 else 6.5, "decline", (
            "الموضوع نزل {p}% الأسبوع ده ({n} مقابل {prev}). بوست «اللي كان بيمشي قبل 6 شهور مش بيمشي "
            "دلوقتي»: 3 أسباب من العناصر اللي اتجمعت."
        ).format(p=abs(change), n=fmt_num(n), prev=fmt_num(stat.get("n_prev") or 0)))

    if change is not None and change >= 40:
        add(8.3, "growth", (
            "الموضوع زاد {p}% الأسبوع ده ({n} عنصر من {srcs} مصادر). بوست «الناس بدأت تسأل عن {label}»: "
            "مثال واحد من شغل {aud}، وسبب واحد إن الموضوع ده بقى مهم دلوقتي."
        ).format(p=change, n=fmt_num(n), srcs=srcs, label=label, aud=_li(audience)))

    if srcs >= 3 and stories >= 40 and top.get("sources", 0) < 2:
        add(8, "volume_no_repeat", (
            "{stories} قصة مختلفة في {label} الأسبوع ده من {srcs} مصادر، ومفيش خبر واحد اتكرر فيهم: يعني "
            "السوق بيتكلم في الموضوع ده من كل ناحية، والجمهور مش قاعد يقرا خبر واحد. بوست: «أكتر 3 أسئلة "
            "بتتكرر في {stories} قصة عن {label}» — هات الأسئلة من العناصر نفسها، وجاوب واحد بس."
        ).format(stories=fmt_num(stories), label=label, srcs=srcs))

    if srcs >= 3 and stories >= 4:
        add(7.5, "breadth", (
            "كاروسيل 6 سلايد من {n} عنصر و{stories} قصة من {srcs} مصادر: كل سلايد جملة واحدة من اللي "
            "اتكتب فعلًا في {label}، والسلايد الأخير: {aud} يجيب منها إيه — لأن اللي بيتابع {label} "
            "بيدور على ترتيب مش على خبر."
        ).format(n=fmt_num(n), stories=fmt_num(stories), srcs=srcs, label=label, aud=_li(audience)))

    if job_ads >= 3:
        add(7, "hiring_signal_soft", (
            "بوست للفريلانسر اللي بيدور على شغل: من {n} عنصر اتجمعوا في {label}، {ads} ({sample}). هات "
            "المهارات اللي بتتكرر فيهم، وقارنها بالمهارات اللي هو بيقول إنه بيدور عليها."
        ).format(n=fmt_num(n), label=label, sample=ads_sample,
                 ads=_nw(job_ads, "واحد منهم إعلان شغل", "اتنين منهم إعلانات شغل",
                         "منهم إعلانات شغل", "منهم إعلان شغل")))

    yt = stat.get("top_youtube")
    if yt and yt.get("views") and yt.get("fresh"):
        add(6, "fresh_video", (
            "فيديو رد على «{title}» ({views} مشاهدة): قول اللي الفيديو سايبه، وجاوب السؤال اللي {aud} "
            "بيسأله بعد ما يتفرج عليه."
        ).format(title=clean_title(yt["title"], 100), views=fmt_num(yt["views"]), aud=_li(audience)))

    if story:
        add(5, "story_react", (
            "بوست على «{story}» في {label}: اشرح الخبر في سطرين، وقول {aud} رأيك في حاجة واحدة فيه "
            "بالظبط، واقفل بسؤال يفتح كلام."
        ).format(story=story, label=label, aud=_li(audience)))

    if seg == "companies":
        add(1, "companies_default", (
            "بوست لمدير HR: «{label} مش مشكلة تدريب، مشكلة مين المسؤول» — هات 3 أمثلة من اللي اتجمع عن "
            "{label}، وقيس كل واحدة بمهارة مطلوبة في إعلانات الشغل."
        ).format(label=label))
    else:
        add(1, "default_freelancer", (
            "3 بوستات قصيرة، كل واحد يشرح {label} بمثال من {n} عنصر اتجمعوا الأسبوع ده."
        ).format(label=label, n=fmt_num(n)))

    cands.sort(key=lambda c: -c[0])
    for _pri, shape, text in cands:
        if shape not in used:
            return shape, text
    _pri, shape, text = cands[0]
    return shape + "_alt", text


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
        src_counts = collections.Counter(r["source_key"] for r in now_rows)
        eng_rows = [r for r in now_rows if r["eng"] > 0]
        eng = max((r["eng"] for r in eng_rows), default=0)
        eng_basis = None
        if eng_rows:
            top_eng = max(eng_rows, key=lambda r: r["eng"])
            metric = "views" if (top_eng.get("views") or 0) == top_eng["eng"] else (
                "score" if (top_eng.get("score") or 0) == top_eng["eng"] else (
                    "likes" if (top_eng.get("likes") or 0) == top_eng["eng"] else "comments"))
            eng_basis = {"metric": metric,
                         "source": labels.get(top_eng["source_key"], top_eng["source_key"]),
                         "title": clean_title(top_eng.get("title") or "", 90),
                         "value": int(eng),
                         "fresh": _is_fresh(top_eng, start_s, today_s)}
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
            best_yt = max(yt_rows, key=lambda r: (r["views"], _is_fresh(r, start_s, today_s)))
            top_youtube = {"title": best_yt.get("title") or "", "url": best_yt.get("url") or "",
                           "views": int(best_yt["views"]),
                           "fresh": _is_fresh(best_yt, start_s, today_s)}

        fresh_rows = [r for r in now_rows if _is_fresh(r, start_s, today_s)]
        job_ad_items = [r for r in now_rows if _looks_like_job(r.get("title"))]
        multi = [c for c in clusters if len(c["sources"]) >= 2]
        eng_fresh = max((r["eng"] for r in fresh_rows if r["eng"] > 0), default=0)
        weight = float(tag.get("weight", 1.0) or 1.0)
        change_term = math.log2(1 + abs(change) / 20.0) if change is not None else 0.0
        eng_term = min(0.8 * math.log2(1 + eng_fresh) / 12.0, 0.8)
        score = weight * (2.5 * math.log2(1 + len(multi))
                          + 1.0 * math.log2(1 + len(clusters))
                          + 0.4 * math.log2(1 + len(fresh_rows))
                          + change_term) + eng_term
        # شرط الحركة: عناصر كفاية، وقصص متعددة، ودليل جديد مش فيديو قديم واحد
        eligible = (n_now >= min_n and len(clusters) >= 3
                    and len(fresh_rows) >= max(3, min_n - 2)
                    and (len(multi) >= 1 or len(clusters) >= 5))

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
            "source_counts": dict(src_counts),
            "engagement_items": len(eng_rows), "engagement_basis": eng_basis,
            "top_story": top_cluster, "top_term": top_term, "top_youtube": top_youtube,
            "multi_story": len(multi), "fresh": len(fresh_rows), "stale": n_now - len(fresh_rows),
            "job_ads": len(job_ad_items),
            "job_ad_titles": [clean_title(r.get("title") or "", 100)
                              for r in sorted(job_ad_items, key=lambda r: -_job_score(r.get("title")))[:3]],
            "score": round(score, 2), "sufficient": n_now >= min_n,
            "eligible": bool(eligible), "comparable": change is not None,
            "label_sources": {k: labels.get(k, k) for k in sources},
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
        stats.append(stat)

    ranked = [s for s in stats if s["eligible"]]
    ranked.sort(key=lambda s: -s["score"])
    movers = ranked[:top_n]
    used_shapes = set()
    mover_ids = {id(x) for x in movers}
    for st in movers:                      # بالترتيب اللي هيظهر في التقرير
        shape, text = _angle(tag_map.get(st["tag"], {"tag": st["tag"]}), st, cfg, used_shapes)
        used_shapes.add(shape)
        st["angle_shape"] = shape
        st["angle"] = text
    used_open = set()
    for st in movers:
        oshape, otext = _opening(st, labels, used_open)
        used_open.add(oshape)
        st["opening_shape"] = oshape
        st["opening"] = otext
    for st in stats:
        if id(st) not in mover_ids:
            shape, text = _angle(tag_map.get(st["tag"], {"tag": st["tag"]}), st, cfg, set())
            st["angle_shape"] = shape
            st["angle"] = text
            st["opening_shape"], st["opening"] = _opening(st, labels, set())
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
        return "مفيش أسبوع سابق في المخزن لسه"
    return "المقارنة مش ممكنة (%s الأسبوع اللي فات والحد الأدنى %d)" % (
        _nw(s["n_prev"], "عنصر واحد", "عنصرين", "عناصر", "عنصر"), min_n)


_METRIC_AR = {"views": "مشاهدة", "score": "نقطة", "likes": "لايك", "comments": "كومنت"}


_OPENING_ORDER = ("repeated_story", "sources_spread", "job_ads", "breadth", "engagement", "top_source", "plain")


def _opening(s, labels_src, used=None):
    """(شكل الجملة الافتتاحية، نصها) — مفيش شكل بيتكرر مرتين في تقرير واحد."""
    used = used or set()
    top = s.get("top_story") or {}
    n, stories, srcs = s.get("n") or 0, s.get("stories") or 0, s.get("sources") or 0
    job_ads = s.get("job_ads") or 0
    src_names = [labels_src.get(k, k) for k in (s.get("source_keys") or [])]
    src_txt = "، ".join(src_names[:3]) + (" وغيرها" if len(src_names) > 3 else "")
    sc = s.get("source_counts") or {}
    cands = []

    if top.get("sources", 0) >= 2:
        cands.append(("repeated_story",
                      "فيه خبر واحد اتكرر فعلًا: «%s»، جه من %d مصادر (%s) في %d عنصر."
                      % (clean_title(top.get("title") or "", 110), top["sources"],
                         "، ".join(labels_src.get(k, k) for k in (top.get("source_keys") or [])[:3]),
                         top.get("items", 0))))
    if srcs >= 4:
        cands.append(("sources_spread",
                      "الموضوع ده جه من %d مصادر مختلفة (%s)." % (srcs, src_txt)))
    if job_ads >= 3:
        cands.append(("job_ads",
                      "أغلب اللي اتجمع في الموضوع ده طلب توظيف: %s من %s."
                      % (_nw(job_ads, "إعلان واحد", "إعلانين", "إعلانات", "إعلان"), fmt_num(n))))
    if stories >= 20:
        cands.append(("breadth",
                      "%s قصة في أسبوع واحد ومفيش خبر واحد مسيطر — الموضوع بيتكلم من كل ناحية."
                      % fmt_num(stories)))
    b = s.get("engagement_basis") or {}
    if b.get("value") and b.get("fresh"):
        cands.append(("engagement",
                      "أكتر حاجة اتشافت فيه: %s %s على «%s»."
                      % (fmt_num(b["value"]), _METRIC_AR.get(b.get("metric"), "تفاعل"),
                         clean_title(b.get("title") or "", 90))))
    if sc:
        k, v = max(sc.items(), key=lambda kv: kv[1])
        cands.append(("top_source",
                      "أكبر مصدر فيه: %s بـ%s." % (labels_src.get(k, k),
                                                   _nw(v, "عنصر واحد", "عنصرين", "عناصر", "عنصر"))))
    cands.append(("plain", "%s عنصر من %d مصادر (%s)." % (fmt_num(n), srcs, src_txt)))

    for shape, text in cands:
        if shape not in used:
            return shape, text
    return cands[0][0] + "_alt", cands[0][1]


def _eng_text(s):
    b = s.get("engagement_basis") or {}
    if not b.get("value"):
        return None
    unit = _METRIC_AR.get(b.get("metric"), "رقم تفاعل")
    where = "مشاهدة يوتيوب" if b.get("metric") == "views" and "يوتيوب" in (b.get("source") or "") else (
        "%s على %s" % (unit, b.get("source") or ""))
    tail = "" if b.get("fresh") else " (منشور قديم، مش داخل حساب الترتيب)"
    return "أعلى رقم تفاعل: %s %s على «%s»%s" % (fmt_num(b["value"]), where, b.get("title") or "", tail)


def _mover_block(idx, s, labels, min_n, show_change=True):
    out = []
    head = "### %d) %s — %s عنصر، %s قصة، %d مصادر" % (
        idx, s["label"], fmt_num(s["n"]), fmt_num(s["stories"]), s["sources"])
    if show_change:
        head += "، " + _change_text(s, min_n)
    out.append(head)
    out.append("")
    move = []
    labels_src = s.get("label_sources") or {}
    top = s.get("top_story") or {}
    src_names = [labels_src.get(k, k) for k in (s.get("source_keys") or [])]
    src_txt = "، ".join(src_names[:3]) + (" وغيرها" if len(src_names) > 3 else "")
    job_ads = s.get("job_ads") or 0
    n, stories, srcs = s.get("n") or 0, s.get("stories") or 0, s.get("sources") or 0

    if s.get("opening"):
        move.append(s["opening"])
    if s.get("multi_story") and (s.get("top_story") or {}).get("sources", 0) < 2 \
            and s.get("opening_shape") != "top_source":
        move.append("%d قصة منهم اتكررت في أكتر من مصدر." % s["multi_story"])
    eng = _eng_text(s)
    if eng:
        move.append(eng + ".")
    if not eng and s.get("change_pct") is None:
        sc = s.get("source_counts") or {}
        if sc:
            k, v = max(sc.items(), key=lambda kv: kv[1])
            move.append("أكبر مصدر فيه: %s بـ%s." % (labels_src.get(k, k),
                                                     _nw(v, "عنصر واحد", "عنصرين", "عناصر", "عنصر")))
    if s.get("change_pct") is not None:
        d = s["change_pct"]
        move.append("عن الأسبوع اللي فات: %s%d%%." % ("+" if d >= 0 else "", d))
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
    if res["items_prev"] == 0:
        add("**الأساس:** %s عنصر من %d مصادر، من %s لـ%s (%d أيام). بعد دمج الخبر اللي جاي من أكتر من مصدر: "
            "**%s قصة مختلفة**." % (fmt_num(res["items_now"]), res["sources_now"], w["start"], w["end"],
                                    w["days"], fmt_num(res["stories_now"])))
        add("")
        add("> **مفيش أسبوع سابق في المخزن لسه، فمفيش مقارنة أسبوعية.** الأرقام اللي تحت هي حجم الكلام "
            "الأسبوع ده: عدد العناصر، عدد القصص، عدد المصادر، والتفاعل. أول مقارنة حقيقية تبقى متاحة بعد "
            "ما يعدّي أسبوع كامل من الجمع — ومش هحسبها قبل كده. وأي عنصر منشور قبل 90 يوم بيتشال من "
            "حساب التفاعل، فالترتيب مبني على الجديد بس.")
        add("")
    else:
        add("**الأساس:** %s عنصر من %d مصادر، من %s لـ%s (%d أيام). المقارنة مع %s إلى %s. "
            "بعد دمج الخبر اللي جاي من أكتر من مصدر: **%s قصة مختلفة** الأسبوع ده مقابل %s الأسبوع اللي فات."
            % (fmt_num(res["items_now"]), res["sources_now"], w["start"], w["end"], w["days"],
               w["prev_start"], w["prev_end"], fmt_num(res["stories_now"]), fmt_num(res["stories_prev"])))
        add("")
    if not res["movers"]:
        add("مفيش موضوع واحد فيه عناصر كفاية (%d على الأقل) عشان أقول عليه بيتحرك. "
            "ده مش رأي، ده اللي المخزن فيه." % res["min_n"])
        add("")
    for i, s in enumerate(res["movers"], 1):
        for line in _mover_block(i, s, res["labels"], res["min_n"],
                                 show_change=res["items_prev"] > 0):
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

    # عنوان قديم واحد مش حركة سوق
    conn2 = _sq.connect(":memory:")
    conn2.row_factory = _sq.Row
    conn2.executescript(
        "CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, source_key TEXT, kind TEXT, url TEXT,"
        " title TEXT, text TEXT, lang TEXT, day_local TEXT, published_at TEXT);"
        "CREATE TABLE IF NOT EXISTS metrics(item_id INTEGER, name TEXT, value REAL);")
    ensure_schema(conn2)
    cfg2 = {"tags": [{"tag": "t1", "label_ar": "موضوع", "terms": ["تدريب"], "segment": "freelancers"}],
            "thresholds": {"min_items_for_number": 5},
            "analysis": {"top_n": 3, "min_items": 5, "evergreen_days": 90}}
    for i in range(6):
        conn2.execute("INSERT INTO items(source_key,kind,url,title,text,lang,day_local,published_at) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      ("youtube", "video", "https://x/%d" % i, "تدريب التسويق للمبتدئين %d" % i, "", "ar",
                       "2026-12-09", "2019-03-01T00:00:00+00:00"))
        conn2.execute("INSERT INTO metrics(item_id,name,value) VALUES(?,?,?)",
                      (conn2.execute("SELECT last_insert_rowid() AS i").fetchone()["i"], "views", 5000000))
    _t2, r2 = report_section(conn2, cfg2, today=date(2026, 12, 9))
    check("one old evergreen video is not a mover", r2["movers"] == [], str([m["tag"] for m in r2["movers"]]))
    check("no previous week never prints 'مقابل 0'", "مقابل 0" not in _t2, _t2[:120])

    # زاوية دايمًا موجودة
    stat = {"n": 12, "stories": 6, "sources": 2, "change_pct": 60, "job_ads": 0, "top_story": None,
            "top_youtube": None, "top_term": None, "top_term_on_topic": False, "label_sources": {}}
    ang = _angle({"tag": "t1", "label_ar": "موضوع", "segment": "freelancers"}, stat, cfg)[1]
    check("angle is always a non-empty sentence", isinstance(ang, str) and len(ang) > 20)
    tag_demo = {"tag": "t1", "label_ar": "موضوع", "terms": ["تدريب"], "segment": "freelancers"}
    stat_demo = {"n": 12, "stories": 9, "sources": 3, "change_pct": None, "job_ads": 0,
                 "top_story": {"title": "خبر اتكرر في مصدرين", "sources": 2, "source_keys": ["rss", "hn"]},
                 "top_youtube": None, "label_sources": {"rss": "مواقع", "hn": "هاكر نيوز"}}
    sh1 = _angle(tag_demo, stat_demo, cfg, set())[0]
    sh2 = _angle(tag_demo, stat_demo, cfg, {sh1})[0]
    check("two movers never reuse the same angle shape", sh1 != sh2, "%s / %s" % (sh1, sh2))
    fl = [v[0] for v in _CLOSE.values()]
    co = [v[1] for v in _CLOSE.values()]
    st_o = dict(stat_demo)
    st_o["stories"] = 60
    st_o["sources"] = 6
    o1 = _opening(st_o, {}, set())[0]
    o2 = _opening(st_o, {}, {o1})[0]
    check("no two movers share an opening shape", o1 != o2, "%s / %s" % (o1, o2))
    long_t = " ".join(["كلمة"] * 40)
    cut = clean_title(long_t, 30)
    toks = cut.rstrip("…").split(" ")
    check("quoted titles cut at a word boundary",
          cut.endswith("…") and all(t == "كلمة" for t in toks) and len(cut) <= 31, cut)
    check("no two angle shapes share a closing sentence",
          len(fl) == len(set(fl)) and len(co) == len(set(co)), "%d/%d" % (len(set(fl)), len(set(co))))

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
