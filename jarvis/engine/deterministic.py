"""Deterministic intent parsing — English + Arabic.

Anything matched here runs without an LLM and without touching the GPU.
Target: < 50 ms end to end.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# Arabic normalisation: unify alef forms, strip diacritics/tatweel
_AR_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")
_AR_ALEF = re.compile(r"[\u0622\u0623\u0625\u0671]")
_AR_PUNCT = re.compile(r"[؟،؛«»]")

_PUNCT = re.compile(r"[^\w\s\u0600-\u06FF.:/@-]", re.UNICODE)


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize(text: str) -> str:
    t = text.strip().lower().translate(_AR_DIGITS)
    t = _AR_DIACRITICS.sub("", t)
    t = _AR_ALEF.sub("ا", t)
    t = _AR_PUNCT.sub(" ", t)
    t = _PUNCT.sub(" ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


@dataclass
class Intent:
    name: str
    slots: dict[str, Any] = field(default_factory=dict)
    risk: str = "low"
    raw: str = ""
    lang: str = "en"

    def __str__(self) -> str:
        return f"Intent({self.name}, {self.slots})"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
_EN_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45,
    "fifty": 50, "sixty": 60, "ninety": 90, "a": 1, "an": 1, "half": 0.5,
}
_AR_NUM = {
    "واحد": 1, "اثنين": 2, "ثلاثة": 3, "اربع": 4, "خمسة": 5, "ستة": 6,
    "سبعة": 7, "ثمانية": 8, "تسعة": 9, "عشرة": 10, "خمسة عشر": 15,
    "عشرين": 20, "ثلاثين": 30, "اربعين": 40, "خمسين": 50, "ستين": 60,
    "نصف": 0.5,
}


def _number(token: str) -> float | None:
    token = token.strip()
    if not token:
        return None
    try:
        return float(token)
    except ValueError:
        pass
    if token in _EN_NUM:
        return float(_EN_NUM[token])
    if token in _AR_NUM:
        return float(_AR_NUM[token])
    return None


def _duration_seconds(amount: str, unit: str) -> float | None:
    n = _number(amount)
    if n is None:
        return None
    unit = unit.lower()
    if unit.startswith(("second", "sec", "ثاني", "ثوان")):
        return n
    if unit.startswith(("minute", "min", "دقيق", "دقا", "دق")):
        return n * 60
    if unit.startswith(("hour", "hr", "ساع")):
        return n * 3600
    return None


def _lang(text: str) -> str:
    return "ar" if re.search(r"[\u0600-\u06FF]", text) else "en"


# --------------------------------------------------------------------------
# app-name extraction (shared with actions.apps)
# --------------------------------------------------------------------------
_OPEN_VERBS = r"(?:open|launch|start|run|show me|bring up)"
_OPEN_VERBS_AR = r"(?:افتح|شغل|ابدا|ابدأ|اطلق|اعرض)"
_OPEN_RE = re.compile(
    rf"^(?:please\s+)?{_OPEN_VERBS}\s+(?:the\s+|my\s+|app\s+|application\s+)?(?P<app>.+)$"
)
_OPEN_RE_AR = re.compile(rf"^(?:من فضلك\s+)?{_OPEN_VERBS_AR}\s+(?P<app>.+)$")
_STOPWORDS = {
    "the", "a", "an", "my", "please", "app", "application", "program", "for", "me",
}


_TRAILING_FILLER_RE = re.compile(
    r"\s+(?:right away|rows away|straight away|immediately|right now|now|please|for me|pls|بسرعة|الآن|الان|فورا|فوراً|لو سمحت|من فضلك)\s*$",
    re.IGNORECASE,
)


def _clean_app(name: str) -> str:
    s = name.strip(" .,!?؟")
    for _ in range(3):
        nxt = _TRAILING_FILLER_RE.sub("", s).strip(" .,!?؟")
        if nxt == s:
            break
        s = nxt
    words = [w for w in s.split() if w not in _STOPWORDS]
    return " ".join(words).strip(" .,!?؟")


def _split_apps(raw_target: str) -> list[str]:
    """Split multi-app targets like 'Anti-Gravity and OpenCode and Vivaldi right away'."""
    s = raw_target.strip(" .,!?؟")
    for _ in range(3):
        nxt = _TRAILING_FILLER_RE.sub("", s).strip(" .,!?؟")
        if nxt == s:
            break
        s = nxt
    parts = re.split(r"\s*(?:,|&|\band\b|\bو\b)\s*|\s+و(?=[اأإآبتثجحخدذرزسشصضطظعغفقكلمنهوي])", s, flags=re.IGNORECASE)
    cleaned = []
    for p in parts:
        c = _clean_app(p)
        if c:
            cleaned.append(c)
    return cleaned


# --------------------------------------------------------------------------
# the parser
# --------------------------------------------------------------------------
_WAKE_PREFIX = re.compile(
    r"^(?:(?:hey|ok|okay|hi|yo)\s+)?jarvis[\s,:;-]+|"
    r"^(?:يا\s+|هاي\s+|أوكي\s+|اوكي\s+)?جارفيس[\s,:؛-]+",
    re.IGNORECASE,
)


def parse(text: str) -> Intent | None:
    raw = text
    t = normalize(text)
    if not t:
        return None
    # Strip leading wake phrase so "Hey Jarvis, open Vivaldi" matches deterministically in <1ms!
    stripped = _WAKE_PREFIX.sub("", t).strip()
    if stripped:
        t = stripped
    lang = _lang(raw)

    def mk(name: str, risk: str = "low", **slots) -> Intent:
        return Intent(name=name, slots=slots, risk=risk, raw=raw, lang=lang)

    # ---- control words -------------------------------------------------
    if t in {"stop", "halt", "cancel", "shut up", "quiet", "توقف", "اسكت", "الغاء", "إلغاء"}:
        return mk("stop")
    if t in {"pause", "pause jarvis", "توقف عن الاستماع", "ايقاف مؤقت"}:
        return mk("pause")
    if t in {"resume", "resume jarvis", "استمر", "استئناف"}:
        return mk("resume")

    # ---- time / date ---------------------------------------------------
    if re.search(r"\b(what(?:'s| is)? the time|what time is it|the time|time now|current time)\b", t) \
            or t in {"time", "الوقت"} \
            or re.search(r"(?<![ا-ي])(كم الساعة|الساعة كم|كم الساعه|الساعه كم|قديش الساعة|قديش الساعه|شو الساعة|شو الساعه|الوقت الان|الوقت هلا|الوقت هلأ)(?![ا-ي])", t):
        return mk("time")
    if re.search(r"\b(what(?:'s| is)? (?:the )?date|today'?s date|what day is it)\b", t) \
            or t in {"date", "التاريخ"} \
            or re.search(r"(ما التاريخ|كم التاريخ|شو التاريخ|تاريخ اليوم|ايش اليوم)", t):
        return mk("date")

    # ---- system status -------------------------------------------------
    if re.search(r"\b(system status|status report|how is (?:the )?(?:system|machine|computer)|"
                 r"cpu|ram|memory usage|disk space|temperature|temps|gpu status|battery)\b", t) \
            or re.search(r"(حالة النظام|المعالج|الذاكرة|المساحة|درجة الحرارة)", t):
        return mk("sysinfo", topic=t)

    # ---- volume --------------------------------------------------------
    if (re.search(r"\b(mute|silence)\b", t) and "unmute" not in t) \
            or re.search(r"(اكتم الصوت|كتم الصوت|صامت)", t):
        return mk("volume_mute", mute=True)
    if re.search(r"\bunmute\b", t) or re.search(r"(شغل الصوت|الغاء الكتم|الغي الكتم)", t):
        return mk("volume_mute", mute=False)
    m = re.search(r"(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?", t)
    if m:
        return mk("volume_set", level=int(m.group(1)))
    m = re.search(r"(?:volume|sound)\s+(?:to\s+)?(\d{1,3})", t)
    if m:
        return mk("volume_set", level=int(m.group(1)))
    m = re.search(r"(?:خلي\s+|اجعل\s+|حط\s+)?الصوت\s+(?:على\s+|الى\s+)?(\d{1,3})\s*%?", t)
    if m:
        return mk("volume_set", level=int(m.group(1)))
    if re.search(r"\b(volume up|louder|turn it up|increase (?:the )?volume|raise (?:the )?volume)\b", t) \
            or re.search(r"(ارفع الصوت|علي الصوت|زود الصوت)", t):
        return mk("volume_step", delta=10)
    if re.search(r"\b(volume down|quieter|turn it down|lower (?:the )?volume|decrease (?:the )?volume)\b", t) \
            or re.search(r"(اخفض الصوت|نزل الصوت|قلل الصوت)", t):
        return mk("volume_step", delta=-10)

    # ---- media ---------------------------------------------------------
    if re.search(r"\b(what(?:'s| is) playing|what song is this|now playing)\b", t) \
            or "شو عم يشتغل" in t:
        return mk("media_status")
    if re.search(r"\b(pause|stop) (?:the )?(music|media|playback|song)\b", t) \
            or re.search(r"^(?:pause|play)$", t) \
            or re.search(r"(اوقف الموسيقى|شغل الموسيقى|وقف الموسيقى)", t):
        return mk("media_toggle")
    if re.search(r"\bnext (?:track|song)\b", t) or "التالي" in t:
        return mk("media_next")
    if re.search(r"\b(previous|last) (?:track|song)\b", t) or "السابق" in t:
        return mk("media_prev")

    # ---- lock / power --------------------------------------------------
    if re.search(r"\block (?:the )?(screen|computer|session|it)\b", t) or t in {"lock", "اقفل الشاشة", "اقفل"}:
        return mk("lock")
    if re.search(r"\b(shut ?down|power ?off|turn off)\s+(?:the\s+)?(?:pc|computer|machine|system|laptop)\b", t) \
            or t in {"shutdown", "shut down", "poweroff", "power off", "اطفي الجهاز", "اطفي الكمبيوتر", "اغلاق الجهاز", "ايقاف التشغيل"}:
        return mk("shutdown", risk="high")
    if re.search(r"\b(reboot|restart)\s+(?:the\s+)?(?:pc|computer|machine|system|laptop)\b", t) \
            or t in {"reboot", "اعد تشغيل الجهاز", "اعادة تشغيل الجهاز", "رستر الجهاز"}:
        return mk("reboot", risk="high")
    if re.search(r"\b(suspend|sleep)\s+(?:the\s+)?(?:pc|computer|machine|system|laptop)\b", t) \
            or t in {"suspend", "sleep mode", "وضع السكون"}:
        return mk("suspend", risk="high")

    # ---- visual desktop click by description ("افتح البرنامج الذي لونه أصفر" / "click the yellow icon") -
    m_vc = re.match(
        r"^(?:من فضلك\s+)?(?:اكبس|اضغط|انقر)\s+(?:على\s+)?(?P<target>.+)$",
        t,
    )
    if not m_vc:
        m_vc = re.match(
            r"^(?:افتح|شغل)\s+(?P<target>(?:البرنامج|التطبيق|الايقونة|الأيقونة|الزر)\s+(?:الذي|اللي|التي|ذو|بلون|لونه).+)$",
            t,
        )
    if not m_vc:
        m_vc = re.match(
            r"^(?:please\s+)?(?:click|tap)\s+(?:on\s+)?(?:the\s+)?(?P<target>.+?)(?:\s+on\s+(?:my\s+|the\s+)?(?:screen|desktop|dock))?$",
            t,
        )
        if m_vc and re.search(r"\bin\s+(?:the\s+)?(?:browser|vivaldi)\b", t):
            m_vc = None
    if not m_vc:
        m_vc = re.match(
            r"^(?:please\s+)?open\s+(?:the\s+)?(?P<target>(?:yellow|red|blue|green|orange|purple|white|black|pink)\s+(?:app|icon|program|button).*)$",
            t,
        )
    if m_vc and len(m_vc.group("target").strip()) >= 2:
        return mk("visual_click", target=m_vc.group("target").strip())

    # ---- screenshot & live screen vision -------------------------------
    if re.search(
        r"\b(what(?:'s|\s+s|s|\s+is) on (?:my |the )?screen|look at (?:my |the )?screen|see (?:my |the )?screen|describe (?:my |the )?screen|what am i looking at|what is this on (?:my |the )?screen)\b",
        t,
    ) or any(
        k in t
        for k in (
            "ايش هذا اللي قدامي",
            "إيش هذا اللي قدامي",
            "شو اللي قدامي",
            "شو على الشاشة",
            "ايش على الشاشة",
            "إيش على الشاشة",
            "شوف الشاشة",
            "ايش شايف",
            "إيش شايف",
            "اقرأ الشاشة",
        )
    ):
        return mk("screen_see", question=raw.strip())
    if re.search(r"\b(take |grab |capture )?(a )?screenshot\b", t) or "لقطة شاشة" in t or "سكرين شوت" in t:
        return mk("screenshot")

    # ---- call / ring user's phone OR wake-up alarm ("صحيني الساعة 7:30" / "رن علي بعد دقيقة" / "wake me up at 7 am") ----
    _is_wake_alarm = bool(
        re.search(r"\b(wake\s+me\s+up|alarm\s+call|set\s+(?:a\s+)?(?:wake.?up|call)\s+alarm)\b", t)
        or any(k in t for k in ("صحيني", "صحّيني", "فيقني", "فيّقني", "اصحيني", "منبه اتصال", "منبّه اتصال"))
    )
    _is_phone_call = bool(
        re.search(r"\b(call|ring)\s+(?:my\s+)?(?:phone|mobile|me)\b", t)
        or any(
            k in t
            for k in (
                "اتصل فيني", "اتصل بي", "اتصل علي", "اتصل بتلفوني", "اتصل على تلفوني",
                "رن على تلفوني", "رن علي", "دق علي", "اتصل بالتطبيق", "رن على التطبيق",
            )
        )
    )
    if _is_wake_alarm or _is_phone_call:
        delay_s = 0.0
        at_label = ""

        # 1) Relative delay: "بعد دقيقة" / "بعد دقيقتين" / "بعد 30 ثانية" / "in 5 minutes"
        m_ar_single = re.search(r"بعد\s+(دقيقة|دقيقه|دقيقتين|ثانية|ثانيه|ثانيتين|ساعة|ساعه|ساعتين|نص\s+دقيقة|نصف\s+دقيقة|نص\s+ساعة|نصف\s+ساعة)\b", t)
        m_ar_num = re.search(
            r"بعد\s+(\d+(?:\.\d+)?|واحد|اثنين|ثلاثة|ثلاث|تلات|اربع|اربعة|خمسة|خمس|ستة|ست|سبعة|سبع|ثمانية|ثمان|تسعة|تسع|عشرة|عشر|عشرين|ثلاثين|اربعين|خمسين|ستين)"
            r"\s*(ثانية|ثانيه|ثواني|دقيقة|دقيقه|دقائق|دقايق|ساعة|ساعه|ساعات)",
            t,
        )
        m_en = re.search(
            r"(?:in|after)\s+"
            r"(\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty|forty|fifty|sixty|half)"
            r"\s*(second|sec|minute|min|hour|hr)s?",
            t,
        )
        if m_ar_num:
            u = m_ar_num.group(2)
            unit = "second" if u.startswith("ث") else ("minute" if u.startswith("دق") else "hour")
            delay_s = float(_duration_seconds(m_ar_num.group(1), unit) or 0.0)
        elif m_ar_single:
            tok = m_ar_single.group(1)
            if "نص" in tok and "ساع" in tok:
                delay_s = 1800.0
            elif "نص" in tok:
                delay_s = 30.0
            elif tok in ("دقيقة", "دقيقه"):
                delay_s = 60.0
            elif tok == "دقيقتين":
                delay_s = 120.0
            elif tok in ("ثانية", "ثانيه"):
                delay_s = 1.0
            elif tok == "ثانيتين":
                delay_s = 2.0
            elif tok in ("ساعة", "ساعه"):
                delay_s = 3600.0
            elif tok == "ساعتين":
                delay_s = 7200.0
        elif m_en:
            delay_s = float(_duration_seconds(m_en.group(1), m_en.group(2)) or 0.0)

        # 2) Wall-clock time: "الساعة 7" / "الساعة 7:30 الصبح" / "الساعة 8 ونص بالليل" / "at 7:30 am" / "at 21:00"
        if delay_s <= 0.0:
            ar_h_words = {
                "وحده": 1, "واحدة": 1, "واحده": 1, "ثنتين": 2, "اثنين": 2, "تنتين": 2,
                "ثلاث": 3, "ثلاثة": 3, "تلات": 3, "اربع": 4, "اربعة": 4, "خمس": 5, "خمسة": 5,
                "ست": 6, "ستة": 6, "سبع": 7, "سبعة": 7, "ثمان": 8, "ثمانية": 8, "تمنية": 8,
                "تسع": 9, "تسعة": 9, "عشر": 10, "عشرة": 10, "احدعش": 11, "حداشر": 11, "اثنعش": 12, "طناشر": 12,
            }
            hour: int | None = None
            minute = 0
            meridiem = ""  # "am" | "pm" | ""

            m_clk_en = re.search(r"\b(?:at|for)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\b", t)
            m_clk_ar = re.search(
                r"(?:على\s+)?(?:الساعة|الساعه|ساعة|ساعه)?\s*"
                r"(\d{1,2}|وحده|واحدة|واحده|ثنتين|اثنين|تنتين|ثلاثة|ثلاث|تلات|اربعة|اربع|خمسة|خمس|ستة|ست|سبعة|سبع|ثمانية|ثمان|تمنية|تسعة|تسع|عشرة|عشر|احدعش|حداشر|اثنعش|طناشر)"
                r"(?:\s*:\s*(\d{1,2})|\s+و\s*(نص|نصف|ربع|ثلث|تلت|\d{1,2}))?"
                r"(?:\s*(صباحا|الصبح|صبح|الفجر|فجرا|مساء|مساءا|المسا|بالليل|الليل|ليلا|الظهر|ظهرا|العصر|عصرا|am|pm))?",
                t,
            )
            if m_clk_en:
                hour = int(m_clk_en.group(1))
                minute = int(m_clk_en.group(2) or 0)
                mer_raw = (m_clk_en.group(3) or "").replace(".", "").lower()
                if mer_raw in ("am", "pm"):
                    meridiem = mer_raw
            elif m_clk_ar and (
                "ساع" in t or _is_wake_alarm or m_clk_ar.group(2) or m_clk_ar.group(3) or m_clk_ar.group(4)
            ):
                htok = m_clk_ar.group(1)
                hour = int(htok) if htok.isdigit() else ar_h_words.get(htok)
                if m_clk_ar.group(2):
                    minute = int(m_clk_ar.group(2))
                elif m_clk_ar.group(3):
                    mtok = m_clk_ar.group(3)
                    if mtok in ("نص", "نصف"):
                        minute = 30
                    elif mtok == "ربع":
                        minute = 15
                    elif mtok in ("ثلث", "تلت"):
                        minute = 20
                    elif mtok.isdigit():
                        minute = int(mtok)
                mer_ar = (m_clk_ar.group(4) or "").lower()
                if mer_ar in ("صباحا", "الصبح", "صبح", "الفجر", "فجرا", "am"):
                    meridiem = "am"
                elif mer_ar in ("مساء", "مساءا", "المسا", "بالليل", "الليل", "ليلا", "الظهر", "ظهرا", "العصر", "عصرا", "pm"):
                    meridiem = "pm"

            if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
                now_dt = datetime.now()
                h24 = hour
                if meridiem == "pm" and 1 <= h24 <= 11:
                    h24 += 12
                elif meridiem == "am" and h24 == 12:
                    h24 = 0
                target_dt = now_dt.replace(hour=h24, minute=minute, second=0, microsecond=0)
                if not meridiem and 1 <= hour <= 12 and target_dt <= now_dt:
                    # Pick the next upcoming occurrence (e.g. at 10 AM saying "7" -> 7 PM or next 7 AM if wake alarm)
                    alt_pm = now_dt.replace(hour=(hour + 12) % 24, minute=minute, second=0, microsecond=0)
                    if not _is_wake_alarm and alt_pm > now_dt:
                        target_dt = alt_pm
                    else:
                        target_dt += timedelta(days=1)
                elif target_dt <= now_dt:
                    target_dt += timedelta(days=1)
                delay_s = max(1.0, (target_dt - now_dt).total_seconds())
                at_label = target_dt.strftime("%I:%M %p").lstrip("0")

        clean_reason = (
            f"منبّه الاستيقاظ — الساعة {at_label}" if (_is_wake_alarm and at_label)
            else ("منبّه الاستيقاظ من جارفيس" if _is_wake_alarm else raw.strip())
        )
        return mk(
            "call_phone",
            reason=clean_reason,
            delay_seconds=int(round(delay_s)),
            is_alarm=_is_wake_alarm,
            at_label=at_label,
        )

    # ---- clipboard -----------------------------------------------------
    if re.search(r"\b(what(?:'s| is) (?:in )?my clipboard|read (?:my )?clipboard)\b", t) \
            or "الحافظة" in t:
        return mk("clipboard_read")
    m = re.search(r"^(?:copy|انسخ)\s+(.+)$", t)
    if m:
        return mk("clipboard_write", text=m.group(1))

    # ---- timers / reminders -------------------------------------------
    m = re.search(
        r"(?:set (?:a )?timer|timer|remind me)\s+(?:for\s+|in\s+)?"
        r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty|forty|fifty|sixty|half)"
        r"\s*(second|sec|minute|min|hour|hr)s?"
        r"(?:\s+(?:to|that|about)\s+(?P<what>.+))?",
        t,
    )
    if m:
        secs = _duration_seconds(m.group(1), m.group(2))
        if secs:
            return mk("timer", seconds=secs, label=(m.group("what") or "timer").strip())
    m = re.search(
        r"(?:مؤقت|ذكرني)\s*(?:بعد\s*)?(\d+(?:\.\d+)?|واحد|اثنين|ثلاثة|اربع|خمسة|ستة|سبعة|ثمانية|تسعة|عشرة|عشرين|ثلاثين|اربعين|خمسين|ستين)"
        r"\s*(ثانية|ثواني|دقيقة|دقائق|دقيقتين|ساعة|ساعات)"
        r"(?:\s+(?:على|ان|أن)\s+(?P<what>.+))?",
        t,
    )
    if m:
        unit = m.group(2)
        unit = "second" if unit.startswith("ث") else ("minute" if unit.startswith("دقيق") else "hour")
        secs = _duration_seconds(m.group(1), unit)
        if secs:
            return mk("timer", seconds=secs, label=(m.group("what") or "مؤقت").strip())

    # ---- wifi / bluetooth ---------------------------------------------
    if re.search(r"\b(turn )?(off|disable) (wi-?fi|wireless)\b", t):
        return mk("wifi", on=False, risk="high")
    if re.search(r"\b(turn )?(on|enable) (wi-?fi|wireless)\b", t):
        return mk("wifi", on=True, risk="high")
    if re.search(r"\b(turn )?(off|disable) bluetooth\b", t):
        return mk("bluetooth", on=False, risk="high")
    if re.search(r"\b(turn )?(on|enable) bluetooth\b", t):
        return mk("bluetooth", on=True, risk="high")

    # ---- heartbeat (EN + AR) -------------------------------------------
    if re.search(r"\b(run|trigger|check)\s+(?:a\s+|the\s+)?heartbeat\b", t) \
            or t in {"heartbeat", "شغل النبض", "فحص النبض"}:
        return mk("heartbeat_run")
    m = re.match(
        r"^(?:please\s+)?(?:add\s+(?:a\s+)?heartbeat(?:\s+task)?|on\s+heartbeat|every\s+hour\s+(?:check|do|remind me to))\s+(?:to\s+)?(?P<task>.+)$",
        t,
    )
    if not m:
        m = re.match(r"^(?:اضف|أضف)\s+مهمة\s+(?:النبض|كل ساعة)\s+(?P<task>.+)$", t)
    if m and len(m.group("task").strip()) >= 2:
        return mk("heartbeat_add", task=m.group("task").strip())

    # ---- full desktop control (Skydive-style agent, EN + AR) -----------
    m = re.match(
        r"^(?:please\s+)?(?:on|using|with)\s+(?:my\s+|the\s+)?(?:desktop|pc|computer|laptop)\s*,?\s*(?P<goal>.+)$",
        t,
    )
    if not m:
        m = re.match(
            r"^(?:please\s+)?(?:control|take over|drive|operate)\s+(?:my\s+|the\s+)?(?:desktop|pc|computer|laptop)\s*(?:,|and|then|to)?\s*(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:please\s+)?(?P<goal>.+?)\s+(?:on|using)\s+(?:my\s+|the\s+)?(?:desktop|pc|computer|laptop)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+|لو سمحت\s+)?(?:على|ع)\s*(?:جهازي|الجهاز|الكمبيوتر|اللابتوب|الديسكتوب)\s+(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+|لو سمحت\s+)?(?:تحكم|سيطر|تصرف|دبر)\s*(?:ب|في|على)?\s*(?:جهازي|الجهاز|الكمبيوتر|اللابتوب|الديسكتوب)\s*(?:و|ثم)?\s*(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+|لو سمحت\s+)?(?:سوي|اعمل|نفذ|نفّذ|انتقل|روح)\s+(?P<goal>.+?)\s+(?:على|ع)\s*(?:جهازي|الجهاز|الكمبيوتر|الديسكتوب)\s*$",
            t,
        )
    if m:
        goal = m.group("goal").strip()
        if len(goal) >= 2:
            return mk("desktop_task", goal=m.group("goal").strip())

    # ---- browser DevTools control & autonomous web agent (EN + AR) -----
    if re.search(r"\b(list|show|what(?:'s| are)) (?:my )?(?:open )?(?:browser )?tabs\b", t) \
            or re.search(r"(التبويبات المفتوحة|شوف التبويبات|قائمة التبويبات)", t):
        return mk("browser_tabs")
    if re.search(r"\b(read (?:this|the|current) (?:page|tab|webpage)|what(?:'s| is) on (?:this|the) (?:page|tab))\b", t) \
            or re.search(r"(اقرا الصفحة|اقرأ الصفحة|شو بالصفحة|شو على المتصفح)", t):
        return mk("browser_read")
    m = re.match(r"^(?:please\s+)?click\s+(?:on\s+)?(?:the\s+)?(?P<target>.+?)\s+in\s+(?:the\s+)?(?:browser|vivaldi)$", t)
    if m:
        return mk("browser_click", target=m.group("target").strip())
    m = re.match(
        r"^(?:please\s+)?(?:browse|web agent|in (?:the )?(?:browser|vivaldi))\s+(?:to\s+)?(?P<goal>.+)$",
        t,
    )
    if not m:
        m = re.match(
            r"^(?:please\s+)?(?:search|google|look up)\s+(?P<goal>.+?)\s+(?:in|on)\s+(?:the\s+)?(?:browser|vivaldi|web|wikipedia|youtube)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+)?(?:بالمتصفح|في المتصفح|على المتصفح|على فيفالدي)\s+(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+|لو سمحت\s+)?(?:ابحث|دور|دورلي|دور لي)\s+(?:لي\s+)?(?:في المتصفح\s+|بالمتصفح\s+|على المتصفح\s+|على فيفالدي\s+|على جوجل\s+|في يوتيوب\s+|على يوتيوب\s+)?(?:عن\s+|على\s+)?(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:please\s+)?(?:open\s+(?:the\s+)?(?:browser|vivaldi|youtube|google)\s+(?:and|then)\s+(?:search|find|look up|watch|play)\s+|(?:search|google|look up)\s+(?:for\s+)?)(?P<goal>.+)$",
            t,
        )
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+)?(?:افتح|شغل)\s+(?:المتصفح|متصفح|فيفالدي|يوتيوب|جوجل)\s+(?:و|ثم)\s*(?:ابحث|دور|شغل|تصفح|افتح)\s*(?:لي\s+)?(?:عن\s+)?(?P<goal>.+)$",
            t,
        )
    if m:
        goal = m.group("goal").strip()
        if len(goal) >= 2:
            return mk("browser_task", goal=raw.strip())

    # ---- image generation (EN + AR) ------------------------------------
    prefer_local_img = bool(re.search(r"\b(local|locally|offline)\b", t) or re.search(r"(محلي|محليا|لوكل|بدون انترنت)", t))
    m = re.match(
        r"^(?:please\s+)?(?:generate|create|make|draw|paint|design)\s+"
        r"(?:me\s+)?(?:an?\s+)?(?:(?:local|offline)\s+)?(?:image|picture|photo|illustration|wallpaper|icon|art)\s+"
        r"(?:locally\s+|offline\s+)?(?:of\s+|for\s+|showing\s+|about\s+)?(?P<prompt>.+)$",
        t,
    )
    if not m:
        m = re.match(r"^(?:please\s+)?draw\s+(?:me\s+)?(?P<prompt>.+)$", t)
    if not m:
        m = re.match(
            r"^(?:من فضلك\s+|لو سمحت\s+)?(?:ارسم|اصنع|اعمل|سوي|ولد|صمم)\s+"
            r"(?:لي\s+)?(?:صورة|صوره|رسمة|رسمه|خلفية|أيقونة|ايقونة)\s*"
            r"(?:محلية\s+|محليا\s+|لوكل\s+)?(?:ل|عن|من|تظهر|فيها)?\s*(?P<prompt>.+)$",
            t,
        )
    if not m:
        m = re.match(r"^(?:من فضلك\s+)?ارسم\s+(?:لي\s+)?(?P<prompt>.+)$", t)
    if m:
        prompt = re.sub(r"\b(locally|offline)\b", "", m.group("prompt")).strip()
        if len(prompt) >= 2:
            return mk("generate_image", prompt=prompt, local=prefer_local_img)

    # ---- open app(s) / url ---------------------------------------------
    m = _OPEN_RE.match(t) or _OPEN_RE_AR.match(t)
    if m:
        raw_target = m.group("app")
        app_list = _split_apps(raw_target)
        if not app_list:
            return None
        if len(app_list) == 1:
            target = app_list[0]
            if re.match(r"^(https?://|www\.)", target) or re.match(r"^[\w-]+\.(com|org|net|io|dev|ai|co|me)(/.*)?$", target):
                url = target if target.startswith("http") else f"https://{target}"
                return mk("open_url", url=url)
            return mk("open_app", app=target)
        return mk("open_apps", apps=app_list)

    return None


def is_command(text: str) -> bool:
    return parse(text) is not None
