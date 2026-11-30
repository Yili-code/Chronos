"""Deterministic time ranges for owner-requested task reflow."""
from datetime import timedelta
import re
from unicodedata import normalize

NUMBER = r"[0-9零〇一二兩两三四五六七八九十]{1,3}"
PERIOD = r"凌晨|早上|上午|中午|下午|傍晚|晚上|晚間"
DATE = r"今天|今日|今晚|明天|明日|(?:週|周|星期)[一二三四五六日天]"
CLOCK = rf"(?:(?:{DATE})?(?:{PERIOD})?(?:[0-9]{{1,2}}:[0-9]{{2}}|{NUMBER}[點点時时](?:半|{NUMBER}分)?)|現在|目前)"
RANGE = re.compile(rf"(?:從|从)?(?P<start>{CLOCK})(?:到|至|[-–—~～])(?P<end>{CLOCK})")
CLEAR = r"(?:清除|清空|移除|解除|取消|騰出|腾出|空出)"
REPLAN = r"(?:重新安排|重新排程|重新排|重排|改排)"
PREFIX = r"(?:(?:請|请|幫我|帮我|把|將|将))*"
COMPOUND = re.compile(
    rf"^{PREFIX}{CLEAR}(?P<window>.+?)的?(?:行程|活動|活动|安排|任務|任务)"
    rf"(?:[,，]?(?:並|并|然後|然后|後|后|再))?{REPLAN}(?:任務|任务)?[。！!]?$"
)
WINDOW_FIRST = re.compile(
    rf"^{PREFIX}(?P<window>.+?)的?(?:行程|活動|活动|安排|任務|任务){CLEAR}"
    rf"(?:[,，]?(?:並|并|然後|然后|後|后|再))?{REPLAN}(?:任務|任务)?[。！!]?$"
)
SORT = re.compile(
    rf"^{PREFIX}(?:(?:按|依|根據|根据)截止(?:時間|时间|期限|日期))?"
    r"(?:重新整理|整理|排序|重排)(?:我的)?(?:任務清單|任务清单|tasks?list)"
    r"(?:(?:按|依|根據|根据)截止(?:時間|时间|期限|日期)(?:排序)?)?[。！!]?$", re.I
)
BATCH = re.compile(
    rf"^{PREFIX}(?P<keep>保留(?:今天|今日)(?:的)?安排[,，]?)?"
    rf"(?:(?:按|依|根據|根据)截止(?:時間|时间|期限|日期))?"
    rf"(?P<scope>今天|今日|明天|這週|这周|本週|本周)?"
    rf"(?:的)?(?:(?:所有|全部){REPLAN}|{REPLAN})"
    rf"(?P<after>今天|今日|明天|這週|这周|本週|本周)?(?:的)?"
    r"(?:所有|全部|剩餘|剩余)?(?:已安排的?|未完成的?)?(?:任務|任务)[。！!]?$"
)
SCOPE_FIRST = re.compile(
    rf"^{PREFIX}(今天|今日|明天|這週|这周|本週|本周)的?"
    rf"(?:所有|全部)?(?:任務|任务)(?:全部|都)?{REPLAN}[。！!]?$"
)
CLEAR_BATCH = re.compile(
    rf"^{PREFIX}{CLEAR}(?:所有|全部)(?:已安排|已排程)的?(?:任務|任务)"
    rf"(?:[,，]?(?:並|并|然後|然后|再)){REPLAN}[。！!]?$"
)


def compact(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def chinese_number(value):
    if value.isascii() and value.isdigit():
        return int(value)
    digits = dict(zip("零一二三四五六七八九", range(10))) | {"〇": 0, "兩": 2, "两": 2}
    if "十" in value:
        left, right = value.split("十")
        return 10 * (digits[left] if left else 1) + (digits[right] if right else 0)
    return digits[value]


def day_offset(label, now):
    if label in {"明天", "明日"}:
        return 1
    if label and label.startswith(("週", "周", "星期")):
        weekday = "一二三四五六日".index(label[-1].replace("天", "日"))
        return (weekday - now.weekday()) % 7
    return 0


def clock_options(value, now, default_day, default_period=""):
    if value in {"現在", "目前"}:
        return [now], False, False
    match = re.fullmatch(
        rf"(?P<day>{DATE})?(?P<period>{PERIOD})?"
        rf"(?:(?P<h>[0-9]{{1,2}}):(?P<m>[0-9]{{2}})|"
        rf"(?P<hour>{NUMBER})[點点時时](?P<minute>半|{NUMBER}分)?)", value
    )
    if not match:
        return [], False, False
    day, period, h, minute, hour, suffix = match.groups()
    try:
        h = chinese_number(h or hour)
        m = int(minute) if minute else 30 if suffix == "半" else chinese_number(suffix[:-1]) if suffix else 0
    except (KeyError, ValueError):
        return [], False, bool(day)
    base = now + timedelta(days=day_offset(day, now)) if day else default_day
    period = period or ("晚上" if day == "今晚" else default_period)
    if not 0 <= h < 24 or not 0 <= m < 60:
        return [], False, bool(day)
    inferred = not period and hour is not None and 1 <= h <= 11
    if period:
        if not 1 <= h <= 12:
            return [], False, bool(day)
        h = h % 12
        if period in {"中午", "下午", "傍晚", "晚上", "晚間"}:
            h += 12
    hours = [h, h + 12] if inferred else [h]
    return [base.replace(hour=i, minute=m, second=0, microsecond=0) for i in hours], inferred, bool(day)


def window(text, now):
    value = re.sub(r"^(?:改到|改成|移到|安排在)", "", compact(text))
    value = re.sub(r"^(?:今天|今日)(?=(?:從|从)?(?:現在|目前))", "", value)
    match = RANGE.fullmatch(value)
    if not match:
        if value in {"今天", "今日", "明天", "明日"}:
            day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_offset(value, now))
            return day, day + timedelta(days=1)
        relative = re.fullmatch(rf"(?:從|从)?(?:現在|目前)(?:到|至)({NUMBER})[個个]?小[時时]後", value)
        if relative:
            try:
                hours = chinese_number(relative[1])
            except (KeyError, ValueError):
                return None
            return (now, now + timedelta(hours=hours)) if hours > 0 else None
        if value in {"這週剩下的時間", "這週剩餘時間", "本週剩餘時間"}:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return now, midnight + timedelta(days=7 - now.weekday())
        from .learning_calendar import study_window
        period = study_window(value, now, 30)
        return period[:2] if period else None
    starts, _, _ = clock_options(match["start"], now, now)
    candidates = []
    for start in starts:
        ends, _, explicit_day = clock_options(match["end"], now, start)
        for end in ends:
            if not explicit_day and end < start:
                end += timedelta(days=1)
            duration = end - start
            if timedelta() < duration <= timedelta(days=1):
                candidates.append((duration, start, end))
    if not candidates:
        return None
    shortest = min(duration for duration, _, _ in candidates)
    plausible = [item for item in candidates if item[0] == shortest]
    future = [item for item in plausible if item[2] > now]
    _, start, end = min(future or plausible)
    return start, end


def batch_scope(text, now):
    value = compact(text)
    match = BATCH.fullmatch(value)
    scope_first = SCOPE_FIRST.fullmatch(value)
    if not match and not scope_first and not CLEAR_BATCH.fullmatch(value):
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = midnight + timedelta(days=1)
    scope = (match["scope"] or match["after"]) if match else scope_first[1] if scope_first else None
    if match and match["scope"] and match["after"] and match["scope"] != match["after"]:
        return None
    if scope in {"今天", "今日"}:
        return (tomorrow if match and match["keep"] else now), tomorrow
    if scope == "明天":
        return tomorrow, tomorrow + timedelta(days=1)
    if scope:
        return now, midnight + timedelta(days=7 - now.weekday())
    return (tomorrow if match and match["keep"] else now), now + timedelta(days=7)


def request(text, now):
    scope = batch_scope(text, now)
    if scope:
        return "batch", scope
    value = compact(text)
    compound = COMPOUND.fullmatch(value) or WINDOW_FIRST.fullmatch(value)
    if compound:
        return "exclude", window(compound["window"].removesuffix("的"), now)
    return None


def edit_time(text, now, original):
    value = re.sub(r"^(?:改到|改成|移到|安排在)", "", compact(text))
    relative = re.fullmatch(rf"({NUMBER})[個个]?小[時时]後", value)
    if relative:
        try:
            return now + timedelta(hours=chinese_number(relative[1]))
        except (KeyError, ValueError):
            return None
    if value in {"晚餐後", "晚餐后"}:
        return now.replace(hour=19, minute=0, second=0, microsecond=0)
    if value in {"明天同一時間", "明天同樣時間"}:
        tomorrow = now + timedelta(days=1)
        return tomorrow.replace(hour=original.hour, minute=original.minute, second=0, microsecond=0)
    if not re.fullmatch(CLOCK, value):
        return None
    clocks, _, _ = clock_options(value, now, now)
    future = [clock for clock in clocks if clock >= now]
    return min(future or clocks, default=None)


def booking_locked(event, booking):
    props = event.get("extendedProperties", {}).get("private", {})
    return bool(event.get("locked") or booking.get("locked") or booking.get("pinned")
                or props.get("chronosLocked", "").casefold() in {"1", "true"})
