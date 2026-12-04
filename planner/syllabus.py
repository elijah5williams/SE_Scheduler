"""Find homework, quizzes, exams and other due dates in a syllabus.

Reads the text of a PDF, a Word file or pasted text, then looks at each line for a date
("Sept 12", "Friday, October 4", "10/4") and the work that goes with it ("HW 3 due",
"Quiz 2", "Midterm exam"). Nothing is saved here: the student checks the list first.
"""

import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from xml.etree import ElementTree

from .models import AcademicTask

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 80
MAX_TEXT_CHARS = 300_000


class SyllabusError(Exception):
    """Something the student should see, like "That file couldn't be read"."""


# ---------------------------------------------------------------------------
# Getting the text out of the file
# ---------------------------------------------------------------------------


def text_from_upload(upload):
    name = (upload.name or "").lower()
    if upload.size and upload.size > MAX_UPLOAD_BYTES:
        raise SyllabusError("That file is over 10 MB. Try a smaller copy, or paste the schedule part instead.")
    data = upload.read(MAX_UPLOAD_BYTES + 1)
    if name.endswith(".pdf") or data[:5] == b"%PDF-":
        text = _pdf_text(data)
    elif name.endswith(".docx"):
        text = _docx_text(data)
    elif name.endswith((".txt", ".md", ".csv")):
        text = data.decode("utf-8", errors="replace")
    elif name.endswith(".doc"):
        raise SyllabusError("Old .doc files can't be read. Save it as .docx or PDF, or paste the text.")
    else:
        raise SyllabusError("Upload a PDF, a Word file (.docx) or a text file, or paste the text instead.")
    if not text.strip():
        raise SyllabusError(
            "No text could be read from that file. If it's a scanned copy, open it, copy the schedule and paste it instead."
        )
    return text[:MAX_TEXT_CHARS]


def _pdf_text(data):
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page in reader.pages[:MAX_PDF_PAGES]:
            pages.append(page.extract_text() or "")
        return "\n".join(pages)
    except Exception as exc:
        raise SyllabusError("That PDF couldn't be read. Try pasting the text instead.") from exc


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(data):
    """Paragraphs as lines; table rows as one line with " | " between cells."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > 50 * 1024 * 1024:
                raise SyllabusError("That Word file is too large to read.")
            root = ElementTree.fromstring(archive.read(info))
    except SyllabusError:
        raise
    except Exception as exc:
        raise SyllabusError("That Word file couldn't be read. Try saving it as PDF, or paste the text.") from exc

    def para_text(p):
        return "".join(node.text or "" for node in p.iter() if node.tag in (W + "t", W + "tab"))

    lines = []
    body = root.find(W + "body")
    for block in body if body is not None else []:
        if block.tag == W + "p":
            lines.append(para_text(block))
        elif block.tag == W + "tbl":
            for row in block.iter(W + "tr"):
                cells = [" ".join(para_text(p) for p in cell.iter(W + "p")).strip() for cell in row.findall(W + "tc")]
                lines.append(" | ".join(c for c in cells if c))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Finding dates and work
# ---------------------------------------------------------------------------

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_WEEKDAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?\.?,?"
MONTH_DAY = re.compile(rf"\b{_MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(20\d\d))?", re.I)
DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b\.?(?:,?\s+(20\d\d))?", re.I)
NUMERIC = re.compile(r"(?<![\d/.])(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?(?![\d/])")
WEEKDAY = re.compile(rf"\b{_WEEKDAY}", re.I)
TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])|\b(noon|midnight)\b", re.I)
# "2:30 - 5:00pm": the start time takes the am/pm written after the end time.
TIME_RANGE = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?\s*(?:-|–|—|to)\s*(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])", re.I
)
WEEK_OF = re.compile(r"^\W*week\s+(?:of\s+)?(.+)$", re.I)
# "meets Mon/Wed/Fri 1:30 - 2:20pm": when class starts, for quizzes and homework due at the start of class.
CLASS_MEETS = re.compile(r"\b(?:meets|meeting|class(?:es)?\s+(?:is|are|will be)\s+held|lecture)\b[^\n]{0,80}", re.I)
# "Homework ... assigned each class meeting, due at the start of the next one"
HOMEWORK_EACH_CLASS = re.compile(
    r"homework[^\n]{0,120}\b(?:assigned|given)\s+(?:each|every|at each|after each)\s+(?:class|lecture|meeting)|"
    r"\bdue\s+(?:at\s+the\s+(?:start|beginning)\s+of\s+)?the\s+next\s+(?:class|one|meeting|lecture)",
    re.I,
)

EXAM_WORDS = re.compile(r"\b(exams?|midterms?|mid-terms?|tests?|quiz(?:zes)?)\b", re.I)
FINAL_WORD = re.compile(r"\bfinals?\b(?!\s+(?:review|project|paper|presentation|draft))", re.I)
# Table-style schedules: "HW1 Due", "Project 2 due", "HW3 Out" (handed out, not a deadline).
WORK_TOKEN = re.compile(
    r"\b((?:hw|homework|assignment|asg|project|lab|problem\s+set|ps|pset|essay|paper|program|quiz)\s*#?\s*\d+[a-z]?)"
    r"\s*[-–:]?\s*(due|out|assigned|released|posted)\b",
    re.I,
)
# "Assignments are due at 12:00 PM on the indicated date"
WORK_DUE_TIME = re.compile(r"\b(?:assignments?|homework|hw|problem sets?)\b[^.\n]{0,40}?\bdue\s+(?:at|by|before)\s+([^.\n]{0,24})", re.I)
PROJECT_WORDS = re.compile(r"\b(project|presentation|portfolio|proposal)\b", re.I)
ASSIGNMENT_WORDS = re.compile(
    r"\b(due|hw\s*#?\d*|homework|assignment|problem\s+set|pset|lab|essay|paper|worksheet|report|"
    r"discussion\s+(?:post|board)|journal|submit|draft|reflection|response|write-?up|case\s+study)\b",
    re.I,
)
READING_WORDS = re.compile(r"\b(read|reading|readings)\b", re.I)
SKIP_WORDS = re.compile(
    r"\b(no class|no classes|holiday|break|recess|office hours|classes (?:begin|end)|last day|"
    r"(?:last\s+)?updated|reserves the right)\b", re.I
)
COURSE_CODE = re.compile(r"\b([A-Z]{2,4})[\s-]?(\d{3}[A-Z]?)\b")

DEFAULT_MINUTES = {
    AcademicTask.EXAM: 180,
    AcademicTask.PROJECT: 240,
    AcademicTask.ASSIGNMENT: 90,
    AcademicTask.READING: 45,
    AcademicTask.OTHER: 60,
}


@dataclass
class Found:
    """One possible piece of work, shown to the student to check."""

    title: str
    task_type: str
    due: date
    due_time: time
    picked: bool
    line: str = ""
    from_schedule: bool = False
    time_sure: bool = False  # exactly one time was written next to it
    notes: list = field(default_factory=list)

    @property
    def estimated_minutes(self):
        return DEFAULT_MINUTES[self.task_type]

    @property
    def priority(self):
        return "high" if self.task_type in (AcademicTask.EXAM, AcademicTask.PROJECT) else "medium"


def guess_course(text):
    """The course code the syllabus is about: the one in its title or schedule heading, not a prerequisite."""
    scores = {}
    for line in text.splitlines()[:400]:
        for match in COURSE_CODE.finditer(line):
            code = f"{match.group(1)} {match.group(2)}"
            score = 1
            if re.search(r"\b(schedule|syllabus|course|section|welcome)\b", line, re.I):
                score += 3
            if re.search(r"\b(prerequisite|pre-requisite|continuation|follows|after|co-?requisite)\b", line[:match.start()], re.I):
                score -= 3
            scores[code] = scores.get(code, 0) + score
    return max(scores, key=scores.get) if scores and max(scores.values()) > 0 else ""


def _year_for(month, day, today):
    """Syllabi rarely give the year: use the one that puts the date closest to this term."""
    for year in (today.year, today.year + 1, today.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if today - timedelta(days=150) <= candidate <= today + timedelta(days=215):
            return candidate
    try:
        return date(today.year, month, day)
    except ValueError:
        return None


def _make_date(month, day, year, today):
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if year:
        year = int(year)
        year = year + 2000 if year < 100 else year
        try:
            return date(year, month, day)
        except ValueError:
            return None
    return _year_for(month, day, today)


def find_dates(line, today):
    """Every date in the line as (date, start, end) in the order they appear."""
    found = []
    for match in MONTH_DAY.finditer(line):
        d = _make_date(MONTHS[_month_key(match.group(1))], int(match.group(2)), match.group(3), today)
        if d:
            found.append((d, match.start(), match.end()))
    def overlaps(match):
        return any(match.start() < e and s < match.end() for _, s, e in found)

    for match in DAY_MONTH.finditer(line):
        if re.search(r"\bweek\s*$", line[:match.start()], re.I):
            continue
        d = _make_date(MONTHS[_month_key(match.group(2))], int(match.group(1)), match.group(3), today)
        if d and not overlaps(match):
            found.append((d, match.start(), match.end()))
    for match in NUMERIC.finditer(line):
        d = _make_date(int(match.group(1)), int(match.group(2)), match.group(3), today)
        if d and not overlaps(match):
            found.append((d, match.start(), match.end()))
    return sorted(found, key=lambda item: item[1])


def _month_key(word):
    word = word.lower().rstrip(".")
    return word if word in MONTHS else word[:3]


def _hour(hour, minute, meridiem):
    if not (1 <= hour <= 12 and minute < 60):
        return None
    return time(hour % 12 + (12 if meridiem.lower().startswith("p") else 0), minute)


def find_time(text):
    """The (start) time written in the text, if any."""
    found = []
    match = TIME_RANGE.search(text)
    if match:
        start_h, start_m = int(match.group(1)), int(match.group(2) or 0)
        end_h, meridiem = int(match.group(4)), (match.group(3) or match.group(6))
        if not match.group(3) and match.group(6).lower().startswith("p") and start_h > end_h and end_h != 12:
            meridiem = "am"  # 11 - 1pm
        at = _hour(start_h, start_m, meridiem)
        if at:
            found.append((match.start(), at))
    match = TIME.search(text)
    if match:
        if match.group(4):
            at = time(12, 0) if match.group(4).lower() == "noon" else time(23, 59)
        else:
            at = _hour(int(match.group(1)), int(match.group(2) or 0), match.group(3))
        if at:
            found.append((match.start(), at))
    return min(found)[1] if found else None


def class_start_time(text):
    for match in CLASS_MEETS.finditer(text[:6000]):
        at = find_time(match.group(0))
        if at:
            return at
    return None


def classify(text):
    if EXAM_WORDS.search(text):
        return AcademicTask.EXAM
    if PROJECT_WORDS.search(text):
        return AcademicTask.PROJECT
    if FINAL_WORD.search(text) and not re.search(r"\breview\b", text, re.I):
        return AcademicTask.EXAM
    if ASSIGNMENT_WORDS.search(text):
        return AcademicTask.ASSIGNMENT
    if READING_WORDS.search(text):
        return AcademicTask.READING
    return AcademicTask.OTHER


def _clean(text):
    text = WEEKDAY.sub(" ", text)
    text = TIME_RANGE.sub(" ", text)
    text = TIME.sub(" ", text)
    text = re.sub(r"\b(?:by|at|on|before|from)\s*(?=[|;,.:\-–—]|$)", " ", text, flags=re.I)
    text = re.sub(r"\bweek\s*\d+\b", " ", text, flags=re.I)
    text = re.sub(r"\b\d+(?:\.\d+)?\s*%", " ", text)  # "Midterm Exam 1: 15%"
    text = text.replace("@", " ")
    text = re.sub(r"[\s|•·▪●\t]+", " ", text)
    text = re.sub(r"^[^\w(]+", "", text)  # "! . ! EXAM 1", "-.- break"
    text = re.sub(r"^(?:(?:and|or|then|also)\b\W*)+", "", text, flags=re.I)
    return text.strip(" -–—:;,.|()[]")


def _pieces(text):
    """ "Ch. 3 reading; HW 2 due" -> ["Ch. 3 reading", "HW 2 due"] """
    parts = [part.strip() for part in re.split(r"\s*(?:;|\||•|·|▪|●|\s{3,}|\t)\s*", text) if part.strip()]
    return parts or [text]


def _title(piece):
    piece = re.sub(r"\s+", " ", piece).strip(" -–—:;,.")
    piece = re.sub(r"\s*\b(?:is\s+)?due\b\s*$", "", piece, flags=re.I).strip(" -–—:;,.")
    if not piece:
        return ""
    if piece.isupper():  # "FINAL EXAM" -> "Final Exam", but "HW1" stays
        piece = " ".join(word.capitalize() if word.isalpha() and len(word) > 3 else word for word in piece.split())
    return (piece[0].upper() + piece[1:])[:140]


def _week_dates(header, today):
    """ "Sep. 28 - 30 - Oct. 02" -> [Sep 28, Sep 30, Oct 2] """
    header = re.split(r":\s", header, maxsplit=1)[0]
    days, month, year = [], None, None
    for part in re.split(r"\s*(?:-|–|—|,|&|/|\band\b)\s*", header):
        match = re.match(rf"\s*(?:{_MONTH}\.?\s*)?(\d{{1,2}})(?:st|nd|rd|th)?\b", part, re.I)
        if not match:
            continue
        if match.group(1):
            month = MONTHS[_month_key(match.group(1))]
        if month is None:
            return []
        when = _make_date(month, int(match.group(2)), year, today)
        if when is None:
            continue
        if days and when < days[-1]:  # crossed into the next month without naming it
            continue
        year = when.year
        days.append(when)
    return days


def _week_blocks(lines, today):
    """Schedules written as "Week of Sep. 14 - 16 - 18" followed by one line per class meeting.

    Returns the class meetings as (date, text) in order, and the line numbers they used.
    """
    meetings, used = [], set()
    i = 0
    while i < len(lines):
        header = WEEK_OF.match(lines[i])
        dates = _week_dates(header.group(1), today) if header else []
        if len(dates) < 2:
            i += 1
            continue
        used.add(i)
        body = []
        j = i + 1
        while j < len(lines) and len(body) < len(dates) * 3:
            line = lines[j]
            if not line:
                j += 1
                continue
            if WEEK_OF.match(line) or find_dates(line, today):
                break
            body.append(line)
            used.add(j)
            j += 1
        # A long topic can wrap onto a second line: join lines that start with a word back on.
        if len(body) > len(dates):
            joined = []
            for line in body:
                if joined and line[:1].isalpha() and len(joined) + (len(body) - body.index(line)) > len(dates):
                    joined[-1] += " " + line
                else:
                    joined.append(line)
            body = joined
        meetings.extend(zip(dates, body))
        i = j
    return meetings, used


def _schedule_items(meetings, class_time, homework_each_class, today):
    found = []
    classes = [(day, text) for day, text in meetings if not SKIP_WORDS.search(text)]
    for index, (day, text) in enumerate(classes):
        at = find_time(text) or class_time
        pieces = [_clean(p) for p in _pieces(text)]
        work = [p for p in pieces if classify(p) != AcademicTask.OTHER]
        topics = [p for p in pieces if classify(p) == AcademicTask.OTHER and len(p) >= 3]
        for piece in work:
            kind = classify(piece)
            found.append(Found(
                title=_title(piece), task_type=kind, due=day,
                due_time=at or (time(8, 0) if kind == AcademicTask.EXAM else time(23, 59)),
                picked=day >= today, line=text[:200], from_schedule=True,
            ))
        if homework_each_class and topics and index + 1 < len(classes):
            due = classes[index + 1][0]
            topic = re.sub(r"^[\d.,\s-]+(?=[A-Za-z])", "", "; ".join(topics)).strip() or "; ".join(topics)
            found.append(Found(
                title=_title(f"Homework: {topic}"), task_type=AcademicTask.ASSIGNMENT, due=due,
                due_time=class_time or time(23, 59), picked=due >= today, line=text[:200], from_schedule=True,
            ))
    return found


def _tidy(found):
    """One exam per day (the schedule's name for it beats a list of dates), and numbered quizzes."""
    exams = {}
    for item in found:
        if item.task_type == AcademicTask.EXAM and not re.search(r"\bquiz", item.title, re.I):
            exams.setdefault(item.due, []).append(item)
    drop = set()
    for items in exams.values():
        if len(items) > 1:
            best = max(items, key=lambda it: (it.from_schedule, bool(re.search(r"\d|final|midterm", it.title, re.I)), -len(it.title)))
            for it in items:
                if it is not best:
                    drop.add(id(it))
            sure = [it for it in items if it.time_sure]
            if sure and not best.time_sure:
                best.due_time = sure[0].due_time
    found = [it for it in found if id(it) not in drop]
    found.sort(key=lambda item: (item.due, item.due_time))
    number = 0
    for item in found:
        if re.fullmatch(r"quiz(?:zes)?", item.title, re.I):
            number += 1
            item.title = f"Quiz {number}"
    return found


def work_due_time(text):
    match = WORK_DUE_TIME.search(text)
    return find_time(match.group(1)) if match else None


def _times_in(text):
    return len(TIME_RANGE.findall(text)) or len(TIME.findall(text))


def _work_items(when, words, source_line, today, class_time, work_time):
    """The work in one dated chunk of text, like "Midterm Exam 1 HW3 Out" or "Lab 2 report due by 5 pm"."""
    items = []
    due_time = find_time(words)
    sure = _times_in(words) == 1

    def add(title, kind, picked):
        if not title or len(title) < 2:
            return
        if kind == AcademicTask.EXAM:
            default = class_time or time(8, 0)
        elif kind in (AcademicTask.ASSIGNMENT, AcademicTask.PROJECT):
            default = work_time or time(23, 59)
        else:
            default = time(23, 59)
        items.append(Found(
            title=title, task_type=kind, due=when, due_time=due_time or default,
            picked=picked and when >= today, line=source_line[:200], time_sure=sure and due_time is not None,
        ))

    # "HW1 Due" / "HW1 Out" first: they name the work exactly. Only due dates are kept.
    tokens = list(WORK_TOKEN.finditer(words))
    for token in tokens:
        if token.group(2).lower() == "due":
            name = re.sub(r"\s+", " ", token.group(1)).strip()
            add(_title(name), classify(name) if classify(name) != AcademicTask.OTHER else AcademicTask.ASSIGNMENT, True)
    rest = WORK_TOKEN.sub(" ", words)
    if SKIP_WORDS.search(rest):
        return items
    cleaned = _clean(rest)
    if len(cleaned) < 3:
        return items
    pieces = [_clean(p) for p in _pieces(rest)]
    with_work = [p for p in pieces if classify(p) != AcademicTask.OTHER]
    if tokens and not with_work:
        return items  # the rest is just the class topic
    for piece in with_work or [cleaned]:
        kind = classify(piece)
        picked = kind in (AcademicTask.EXAM, AcademicTask.PROJECT, AcademicTask.ASSIGNMENT) or (
            kind == AcademicTask.READING and bool(READING_WORDS.search(piece))
        )
        add(_title(piece), kind, picked)
    return items


def parse(text, today=None):
    """Possible work found in the syllabus text, in date order."""
    today = today or date.today()
    text = unicodedata.normalize("NFKC", text)  # PDF letter pairs like "ﬁ" back to "fi"
    lines = [re.sub(r"[ \u00a0]+", " ", line).strip() for line in text.replace("\r", "\n").split("\n")]
    class_time = class_start_time(text)
    work_time = work_due_time(text)
    meetings, used = _week_blocks(lines, today)
    found = _schedule_items(meetings, class_time, bool(HOMEWORK_EACH_CLASS.search(text)), today)
    seen = {(item.due, item.title.lower()) for item in found}
    i = 0
    while i < len(lines):
        line = lines[i]
        dates = find_dates(line, today) if i not in used else []
        if not dates:
            i += 1
            continue
        # One date per chunk: the text after it, up to the next date. A row whose work is on the
        # next line ("Sept 12" then "Quiz 1") borrows that line. Words before the first date
        # ("Exam dates: Fri 10/02, Fri 11/06") go with every date in the line.
        lead = line[:dates[0][1]]
        chunks = []
        for index, (when, start, end) in enumerate(dates):
            stop = dates[index + 1][1] if index + 1 < len(dates) else len(line)
            words = line[end:stop]
            if len(_clean(words)) < 3 or index == 0:
                words = lead + " " + words
            chunks.append((when, words.strip(), line))
        when, words, _ = chunks[-1]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if len(_clean(words)) < 3 and nxt and i + 1 not in used and not find_dates(nxt, today):
            chunks[-1] = (when, words + " " + nxt, line + " " + nxt)
            i += 1
        i += 1

        for when, words, source_line in chunks:
            for item in _work_items(when, words, source_line, today, class_time, work_time):
                key = (item.due, item.title.lower())
                if key not in seen:
                    seen.add(key)
                    found.append(item)
    return _tidy(found)


def as_datetime(day, at):
    from django.utils import timezone

    return timezone.make_aware(datetime.combine(day, at))
