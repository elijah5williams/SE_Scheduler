"""Bringing in academic work automatically: from a syllabus, or from Brightspace.

- /tasks/import/                     choose: upload a syllabus, or connect Brightspace
- /tasks/import/syllabus/            read the syllabus and show what was found to check
- /tasks/import/syllabus/save/       add the work the student kept
- /tasks/import/brightspace/...      connect, sync now, disconnect
"""

from datetime import date, datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import brightspace, syllabus
from .models import AcademicTask, BrightspaceFeed

MAX_ROWS = 300


def _hub_context(request, **extra):
    feed = BrightspaceFeed.objects.filter(user=request.user).first()
    return {
        "feed": feed,
        "brightspace_count": AcademicTask.objects.filter(user=request.user, source=AcademicTask.BRIGHTSPACE).count(),
        "courses": sorted(set(AcademicTask.objects.filter(user=request.user).values_list("course", flat=True))),
        **extra,
    }


@login_required
def import_hub(request):
    return render(request, "planner/import.html", _hub_context(request))


@login_required
def syllabus_upload(request):
    if request.method != "POST":
        return redirect("planner:import_hub")
    pasted = request.POST.get("text", "").strip()
    upload = request.FILES.get("file")
    course = request.POST.get("course", "").strip()[:80]
    try:
        if upload:
            text = syllabus.text_from_upload(upload)
        elif pasted:
            text = pasted[: syllabus.MAX_TEXT_CHARS]
        else:
            raise syllabus.SyllabusError("Choose your syllabus file, or paste its text.")
    except syllabus.SyllabusError as exc:
        return render(request, "planner/import.html", _hub_context(request, syllabus_error=str(exc), course=course, text=pasted), status=400)

    found = syllabus.parse(text)[:MAX_ROWS]
    course = course or syllabus.guess_course(text)
    if not found:
        return render(request, "planner/import.html", _hub_context(
            request, course=course, text=pasted,
            syllabus_error="No dates were found in that syllabus. If the schedule is a picture, type or paste the dates instead.",
        ), status=400)
    return render(request, "planner/import_review.html", {
        "found": found,
        "course": course,
        "picked_count": sum(1 for item in found if item.picked),
        "past_count": sum(1 for item in found if item.task_type != AcademicTask.OTHER and item.due < date.today()),
        "task_types": AcademicTask.TASK_TYPES,
        "file_name": upload.name if upload else "",
    })


@login_required
@require_POST
def syllabus_save(request):
    course = request.POST.get("course", "").strip()[:80]
    if not course:
        messages.error(request, "Add the course name so you can tell these apart, like CSC 305.")
        return redirect("planner:import_hub")
    valid_types = dict(AcademicTask.TASK_TYPES)
    try:
        count = min(int(request.POST.get("rows", 0)), MAX_ROWS)
    except ValueError:
        count = 0
    added = skipped = 0
    for i in range(count):
        if not request.POST.get(f"pick-{i}"):
            continue
        title = request.POST.get(f"title-{i}", "").strip()[:140]
        kind = request.POST.get(f"type-{i}", AcademicTask.ASSIGNMENT)
        try:
            day = datetime.strptime(request.POST.get(f"date-{i}", ""), "%Y-%m-%d").date()
            at = datetime.strptime(request.POST.get(f"time-{i}", "") or "23:59", "%H:%M").time()
        except ValueError:
            skipped += 1
            continue
        if not title or kind not in valid_types:
            skipped += 1
            continue
        due = syllabus.as_datetime(day, at)
        if AcademicTask.objects.filter(user=request.user, course=course, title=title, due_date=due).exists():
            skipped += 1
            continue
        AcademicTask.objects.create(
            user=request.user, source=AcademicTask.SYLLABUS, course=course, title=title, task_type=kind,
            due_date=due, estimated_minutes=syllabus.DEFAULT_MINUTES[kind],
            priority="high" if kind in (AcademicTask.EXAM, AcademicTask.PROJECT) else "medium",
        )
        added += 1
    if added:
        messages.success(request, f"Added {added} item{'s' if added != 1 else ''} from your {course} syllabus."
                         + (f" {skipped} were already on your list or missing a date." if skipped else ""))
    else:
        messages.warning(request, "Nothing was added. Tick the work you want to keep, then add it.")
    return redirect("planner:tasks")


@login_required
@require_POST
def brightspace_connect(request):
    try:
        url = brightspace.check_url(request.POST.get("url", ""))
    except brightspace.BrightspaceError as exc:
        return render(request, "planner/import.html", _hub_context(request, brightspace_error=str(exc), url=request.POST.get("url", "")[:1000]), status=400)
    feed, _ = BrightspaceFeed.objects.get_or_create(user=request.user, defaults={"url": url})
    feed.url, feed.synced_at = url, None
    feed.save(update_fields=["url", "synced_at"])
    try:
        added, _ = brightspace.sync_feed(feed)
    except brightspace.BrightspaceError as exc:
        feed.delete()
        return render(request, "planner/import.html", _hub_context(request, brightspace_error=str(exc), url=url), status=400)
    messages.success(request, f"Brightspace is connected. {added} upcoming item{'s' if added != 1 else ''} added. "
                     "New assignments and due date changes will show up on their own.")
    return redirect("planner:tasks")


@login_required
@require_POST
def brightspace_sync(request):
    feed = BrightspaceFeed.objects.filter(user=request.user).first()
    if feed is None:
        return redirect("planner:import_hub")
    try:
        added, moved = brightspace.sync_feed(feed, notify=False)
    except brightspace.BrightspaceError as exc:
        messages.warning(request, str(exc))
        return redirect("planner:import_hub")
    if added or moved:
        parts = []
        if added:
            parts.append(f"{added} new item{'s' if added != 1 else ''}")
        if moved:
            parts.append(f"{moved} due date{'s' if moved != 1 else ''} changed")
        messages.success(request, "Brightspace: " + " and ".join(parts) + ".")
    else:
        messages.success(request, "Brightspace is up to date.")
    return redirect("planner:tasks")


@login_required
@require_POST
def brightspace_disconnect(request):
    BrightspaceFeed.objects.filter(user=request.user).delete()
    removed = 0
    if request.POST.get("remove_work"):
        unfinished = AcademicTask.objects.filter(user=request.user, source=AcademicTask.BRIGHTSPACE, completed=False)
        removed = unfinished.count()
        unfinished.delete()
    messages.success(request, "Brightspace is disconnected." + (f" Removed {removed} unfinished Brightspace items." if removed else ""))
    return redirect("planner:import_hub")
