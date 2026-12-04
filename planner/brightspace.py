"""Brightspace assignments and due dates, read from the student's calendar link.

Every Brightspace calendar has a "Subscribe" button that gives a private link
(…/d2l/le/calendar/feed/user/feed.ics?token=…). It lists every assignment, quiz and
discussion due date from every course. We read it every hour, add new work to the
student's Academic Work, move due dates that changed, and send a phone notification.
No school IT setup is needed.
"""

import logging
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections
from django.utils import timezone

from . import push
from .models import AcademicTask, BrightspaceFeed
from .schedule_sync import _running_tests, _ssl_context
from .syllabus import COURSE_CODE, DEFAULT_MINUTES, classify

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(hours=1)
LOOK_BACK = timedelta(days=2)
LOOK_AHEAD = timedelta(days=200)
MAX_BYTES = 5 * 1024 * 1024
USER_AGENT = "AthleteAcademicAssistant/1.0 (calendar sync)"

# The server downloads whatever link the student pastes, so only accept Brightspace itself.
BRIGHTSPACE_HOSTS = ("mybrightspace.assumption.edu", ".brightspace.com", ".desire2learn.com", ".d2l.com")


class BrightspaceError(Exception):
    pass


def allowed_hosts():
    extra = tuple(h.strip().lower() for h in getattr(settings, "BRIGHTSPACE_HOSTS", []) if h.strip())
    return BRIGHTSPACE_HOSTS + extra


def check_url(url):
    """The cleaned-up link, or BrightspaceError saying what's wrong with it."""
    url = (url or "").strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise BrightspaceError("Paste the whole link from Brightspace. It starts with https://")
    if not any(host == h.lstrip(".") or host.endswith(h if h.startswith(".") else "." + h) for h in allowed_hosts()):
        raise BrightspaceError("That isn't a Brightspace link. Copy it from Calendar → Subscribe in Brightspace.")
    if parts.port not in (None, 443):
        raise BrightspaceError("That isn't a Brightspace link. Copy it from Calendar → Subscribe in Brightspace.")
    if "/calendar/feed/" not in parts.path.lower() and not parts.path.lower().endswith(".ics"):
        raise BrightspaceError("That's a Brightspace page, not the calendar link. Use Calendar → Subscribe and copy the link it shows.")
    return url


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(url):
    url = check_url(url)
    opener = urllib.request.build_opener(_NoRedirects, urllib.request.HTTPSHandler(context=_ssl_context()))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/calendar"})
    try:
        with opener.open(request, timeout=10) as response:
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise BrightspaceError("Brightspace didn't accept that link. It may have been reset: copy a new one from Calendar → Subscribe.") from exc
        if 300 <= exc.code < 400:
            raise BrightspaceError("Brightspace sent us to a log-in page. Copy the link from Calendar → Subscribe instead.") from exc
        raise BrightspaceError(f"Brightspace couldn't be reached (error {exc.code}). We'll try again soon.") from exc
    except Exception as exc:
        raise BrightspaceError("Brightspace couldn't be reached. We'll try again soon.") from exc
    if len(data) > MAX_BYTES:
        raise BrightspaceError("That calendar is too large to read.")
    text = data.decode("utf-8", errors="replace")
    if "BEGIN:VCALENDAR" not in text[:2000]:
        raise BrightspaceError("That link didn't return a calendar. Copy it from Calendar → Subscribe in Brightspace.")
    return text


# ---------------------------------------------------------------------------
# Reading the calendar file
# ---------------------------------------------------------------------------


def _unescape(value):
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _when(value, params):
    """A DTSTART/DTEND value as an aware datetime (all-day items count as due at 11:59 PM)."""
    value = value.strip()
    try:
        if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
            day = datetime.strptime(value[:8], "%Y%m%d").date()
            return timezone.make_aware(datetime.combine(day, time(23, 59)))
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
        naive = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    zone = None
    if params.get("TZID"):
        try:
            zone = ZoneInfo(params["TZID"].strip('"'))
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    return naive.replace(tzinfo=zone) if zone else timezone.make_aware(naive)


def parse_ics(text):
    """The calendar's events as dicts: uid, summary, location, description, start, end."""
    lines = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    events, current = [], None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
            continue
        if line == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
            continue
        if current is None or ":" not in line:
            continue
        head, value = line.split(":", 1)
        name, *raw_params = head.split(";")
        params = dict(p.split("=", 1) for p in raw_params if "=" in p)
        name = name.upper()
        if name in ("DTSTART", "DTEND"):
            current[name.lower()[2:]] = _when(value, params)
            if name == "DTSTART":
                current["all_day"] = params.get("VALUE") == "DATE" or bool(re.fullmatch(r"\d{8}", value.strip()))
        elif name in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION"):
            current[name.lower()] = _unescape(value).strip()
    return events


SUFFIX = re.compile(r"\s*[-–—:]\s*(due|availability ends|end date|ends|closes|end)\s*$", re.I)
STARTS = re.compile(r"\s*[-–—:]\s*(availability starts|start date|starts|opens|available|start)\s*$", re.I)


def short_course(name):
    if not name:
        return "Brightspace"
    match = COURSE_CODE.search(name)
    return f"{match.group(1)} {match.group(2)}" if match else name[:80]


def work_from_events(events, now=None):
    """Brightspace events that are deadlines, as task details keyed by Brightspace's id."""
    now = now or timezone.now()
    work = {}
    for event in events:
        summary = event.get("summary", "")
        uid = (event.get("uid") or "")[:255]
        # An all-day item ends at midnight the next day, so it belongs on its start day.
        due = event.get("start") if event.get("all_day") else (event.get("end") or event.get("start"))
        if not uid or not summary or due is None or STARTS.search(summary):
            continue
        if not (now - LOOK_BACK <= due <= now + LOOK_AHEAD):
            continue
        title = SUFFIX.sub("", summary).strip()[:140] or summary[:140]
        kind = classify(title)
        if kind == AcademicTask.OTHER:
            kind = AcademicTask.ASSIGNMENT
        work[uid] = {
            "title": title,
            "course": short_course(event.get("location", "")),
            "task_type": kind,
            "due_date": due,
        }
    return work


# ---------------------------------------------------------------------------
# Syncing
# ---------------------------------------------------------------------------


def _when_text(due):
    local = timezone.localtime(due)
    return f"{local:%a %b} {local.day}, {local.strftime('%I:%M %p').lstrip('0')}"


def sync_feed(feed, text=None, notify=True):
    """Bring the student's Academic Work up to date with Brightspace. Returns (added, moved)."""
    first_sync = feed.synced_at is None
    try:
        text = text if text is not None else download(feed.url)
    except BrightspaceError as exc:
        feed.last_error = str(exc)[:300]
        feed.save(update_fields=["last_error"])
        raise
    work = work_from_events(parse_ics(text))
    ignored = set(feed.ignored_ids or [])
    existing = {
        task.external_id: task
        for task in AcademicTask.objects.filter(user=feed.user, source=AcademicTask.BRIGHTSPACE, external_id__in=list(work))
    }
    added, moved = [], []
    for uid, item in work.items():
        if uid in ignored:
            continue
        task = existing.get(uid)
        if task is None:
            task = AcademicTask.objects.create(
                user=feed.user, source=AcademicTask.BRIGHTSPACE, external_id=uid,
                estimated_minutes=DEFAULT_MINUTES[item["task_type"]],
                priority="high" if item["task_type"] in (AcademicTask.EXAM, AcademicTask.PROJECT) else "medium",
                **item,
            )
            added.append(task)
            continue
        changes = []
        if task.due_date != item["due_date"]:
            # Items saved before all-day items were read correctly sat one day late; fix quietly.
            quiet_fix = task.due_date - item["due_date"] == timedelta(days=1)
            task.due_date = item["due_date"]
            changes.append("due_date")
            if not task.completed and item["due_date"] > timezone.now() and not quiet_fix:
                moved.append(task)
        if task.title != item["title"]:
            task.title = item["title"]
            changes.append("title")
        if changes:
            task.save(update_fields=changes)
    feed.synced_at = timezone.now()
    feed.last_error = ""
    feed.save(update_fields=["synced_at", "last_error"])
    if notify and not first_sync:
        _notify(feed.user, added, moved)
    return len(added), len(moved)


def _notify(user, added, moved):
    upcoming = [task for task in added if task.due_date > timezone.now()]
    if len(upcoming) == 1:
        task = upcoming[0]
        push.notify_users([user], f"New on Brightspace: {task.title}",
                          f"{task.course} · due {_when_text(task.due_date)}", url="/tasks/", tag=f"bs-{task.pk}")
    elif upcoming:
        courses = sorted({task.course for task in upcoming})
        push.notify_users([user], f"{len(upcoming)} new assignments from Brightspace",
                          ", ".join(courses)[:120], url="/tasks/", tag="bs-new")
    for task in moved[:3]:
        push.notify_users([user], f"Due date changed: {task.title}",
                          f"{task.course} · now due {_when_text(task.due_date)}", url="/tasks/", tag=f"bs-{task.pk}")


def _sync_quietly(feed_ids):
    try:
        for feed in BrightspaceFeed.objects.filter(pk__in=feed_ids).select_related("user"):
            try:
                sync_feed(feed)
            except BrightspaceError:
                pass
            except Exception:
                logger.warning("Brightspace sync failed for %s", feed.user, exc_info=True)
    finally:
        close_old_connections()


def sync_if_stale(user, background=None):
    """Called when the student opens the site or app. Never raises, and never makes the page wait."""
    feed = BrightspaceFeed.objects.filter(user=user).first()
    if feed is None or (feed.synced_at and feed.synced_at > timezone.now() - STALE_AFTER):
        return
    if not cache.add(f"brightspace-sync-{feed.pk}", True, timeout=600):
        return
    if background is None:
        background = not _running_tests()
    if background:
        threading.Thread(target=_sync_quietly, args=([feed.pk],), daemon=True).start()
    else:
        _sync_quietly([feed.pk])
