"""Syllabus import and Brightspace sync."""

import io
import json
import zipfile
from datetime import date, datetime, time, timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import brightspace, syllabus
from .models import AcademicTask, BrightspaceFeed, Profile, PushSubscription

TODAY = date(2026, 8, 25)

# Laid out like a "Week of ..." schedule with one line per class meeting.
WEEKLY = """Calculus II, Fall 2026 Syllabus
This course meets Mon/Wed/Friday 1:30 - 2:20pm, in Fuller 207.
Homework (20%): Assigned each class meeting, due at the start of the next one.
Quizzes: Ten minutes each, during Friday classes.
Exam Dates: Fri 10/02, Fri 11/06; and Monday 12/14 at 2:30 - 5:00pm.
The continuation of MAT 117.
Schedule for MAT-118-01, Fall 2026
Week of Aug. 31 - Sep. 02 - 04: Textbook Volume 1.
3.1 - 3.2 Defining the Derivative; The Derivative as a Function
3.3 - 3.9 Differentiation Rules; Derivatives of Trigonometric Functions; Derivatives of
Exponential and Logarithmic Functions
4.5, 4.10 Derivatives and the Shape of a Graph; Antiderivatives
Week of Sep. 07 - 09 - 11: Textbook Volume 2.
-.- Labor Day break (no classes)
1.1 Approximating Areas
1.1 Approximating Areas; QUIZ
Week of Sep. 28 - 30 - Oct. 02
1.5 Substitution
1.5 Substitution
! . ! EXAM 1
Week of Nov. 02 - 04 - 06
2.5 Physical Applications
2.7 Integrals, Exponential Functions, and Logarithms
! . ! EXAM 2
Monday, Dec. 14
! . ! FINAL EXAM: 2:30 - 5:00pm.
This page was last updated August 17, 2026.
"""

# Laid out as a table: date, topic, and "HW1 Out" / "HW1 Due".
TABLE = """CSC 305 - Data Structures
Class meeting: Tue./Thu. 2:00 PM - 3:15 PM
Assignments are due at 12:00 PM on the indicated date (usually a Wednesday).
Midterm Exam 1: 15% October 1st
Final Exam: 20% December 11th @ 2:30 PM
Date Topics Assignment
Thu. 9/3 Python Programming (Review) HW1 Out
Tue. 9/15 Computational Complexity - continue HW1 Due
Thu. 10/1 Midterm Exam 1 HW2 Out
Tue. 10/13 Fall break - No class HW2 Due
Thu. 12/10 Wrap-up, Final review
Fri. 12/11 Final Exam at 11:30 AM 2:30 PM
"""


def rows(found):
    return [(f.due, f.due_time, f.task_type, f.title) for f in found if f.picked]


class SyllabusParsingTests(TestCase):
    def test_week_of_schedule(self):
        found = syllabus.parse(WEEKLY, today=TODAY)
        picked = rows(found)
        exams = [r for r in picked if r[2] == AcademicTask.EXAM]
        self.assertEqual(exams, [
            (date(2026, 9, 11), time(13, 30), "exam", "Quiz 1"),
            (date(2026, 10, 2), time(13, 30), "exam", "Exam 1"),
            (date(2026, 11, 6), time(13, 30), "exam", "Exam 2"),
            (date(2026, 12, 14), time(14, 30), "exam", "Final Exam"),
        ])
        homework = [r for r in picked if r[2] == AcademicTask.ASSIGNMENT]
        # Each class's homework is due at the start of the next class; the holiday is skipped.
        self.assertIn((date(2026, 9, 2), time(13, 30), "assignment",
                       "Homework: Defining the Derivative; The Derivative as a Function"), homework)
        self.assertIn((date(2026, 9, 9), time(13, 30), "assignment",
                       "Homework: Derivatives and the Shape of a Graph; Antiderivatives"), homework)
        self.assertTrue(any("Exponential and Logarithmic Functions" in r[3] for r in homework))  # wrapped line joined
        self.assertFalse(any(f.title == "And" or "updated" in f.title.lower() for f in found))
        self.assertEqual(syllabus.guess_course(WEEKLY), "MAT 118")

    def test_table_schedule(self):
        picked = rows(syllabus.parse(TABLE, today=TODAY))
        self.assertEqual(picked, [
            (date(2026, 9, 15), time(12, 0), "assignment", "HW1"),
            (date(2026, 10, 1), time(14, 0), "exam", "Midterm Exam 1"),
            (date(2026, 10, 13), time(12, 0), "assignment", "HW2"),  # due even though there's no class
            (date(2026, 12, 11), time(14, 30), "exam", "Final Exam"),
        ])
        self.assertEqual(syllabus.guess_course(TABLE), "CSC 305")

    def test_simple_lines(self):
        text = "Sept 29  Lab 2 report due by 5 pm\nThursday, October 22: Project proposal due\nDec 15, 9 am Final exam\n" \
               "Sept 15  Quiz 1; Read Ch. 3\nOct 13 No class - Fall break"
        picked = rows(syllabus.parse(text, today=TODAY))
        self.assertEqual(picked, [
            (date(2026, 9, 15), time(8, 0), "exam", "Quiz 1"),
            (date(2026, 9, 15), time(23, 59), "reading", "Read Ch. 3"),
            (date(2026, 9, 29), time(17, 0), "assignment", "Lab 2 report"),
            (date(2026, 10, 22), time(23, 59), "project", "Project proposal"),
            (date(2026, 12, 15), time(9, 0), "exam", "Final exam"),
        ])

    def test_dates_in_the_past_are_not_ticked(self):
        found = syllabus.parse("Sept 8 HW 1 due\nNov 3 HW 2 due", today=date(2026, 10, 1))
        self.assertEqual([(f.title, f.picked) for f in found], [("HW 1", False), ("HW 2", True)])

    def test_spring_dates_get_next_year(self):
        [item] = syllabus.parse("Jan 20 Quiz 1", today=date(2026, 12, 1))
        self.assertEqual(item.due, date(2027, 1, 20))

    def test_word_file(self):
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        cell = lambda t: f'<w:tc><w:p><w:r><w:t>{t}</w:t></w:r></w:p></w:tc>'
        xml = (f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>BIO 101 Schedule</w:t></w:r></w:p>'
               f'<w:tbl><w:tr>{cell("Sept 10")}{cell("Lab 1 report due")}</w:tr>'
               f'<w:tr>{cell("Oct 8")}{cell("Midterm")}</w:tr></w:tbl></w:body></w:document>')
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("word/document.xml", xml)
        upload = SimpleUploadedFile("bio.docx", buffer.getvalue())
        text = syllabus.text_from_upload(upload)
        self.assertIn("Sept 10 | Lab 1 report due", text)
        self.assertEqual([f.title for f in syllabus.parse(text, today=TODAY)], ["Lab 1 report", "Midterm"])

    def test_unreadable_files(self):
        with self.assertRaises(syllabus.SyllabusError):
            syllabus.text_from_upload(SimpleUploadedFile("x.pdf", b"%PDF-1.4 garbage"))
        with self.assertRaises(syllabus.SyllabusError):
            syllabus.text_from_upload(SimpleUploadedFile("x.exe", b"MZ"))
        with self.assertRaises(syllabus.SyllabusError):
            syllabus.text_from_upload(SimpleUploadedFile("x.docx", b"not a zip"))


def make_user(username="athlete"):
    user = User.objects.create_user(username, password="pw-test-123")
    profile = user.profile
    profile.role = profile.verified_role = Profile.STUDENT
    profile.verification_status = Profile.VERIFIED
    profile.save()
    return user


class SyllabusPageTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client.login(username="athlete", password="pw-test-123")

    def test_hub_and_links(self):
        self.assertContains(self.client.get(reverse("planner:import_hub")), "Upload a syllabus")
        self.assertContains(self.client.get(reverse("planner:tasks")), reverse("planner:import_hub"))

    def test_paste_review_and_save(self):
        with mock.patch("planner.syllabus.date") as fake_date:
            fake_date.today.return_value = TODAY
            fake_date.side_effect = lambda *a, **k: date(*a, **k)
            response = self.client.post(reverse("planner:syllabus_upload"), {"text": TABLE})
        self.assertContains(response, "Check your due dates")
        self.assertContains(response, 'value="CSC 305"')
        self.assertContains(response, 'value="Midterm Exam 1"')

        found = response.context["found"]
        data = {"course": "CSC 305", "rows": len(found)}
        for i, item in enumerate(found):
            data.update({f"title-{i}": item.title, f"type-{i}": item.task_type,
                         f"date-{i}": item.due.isoformat(), f"time-{i}": item.due_time.strftime("%H:%M")})
            if item.picked:
                data[f"pick-{i}"] = "1"
        response = self.client.post(reverse("planner:syllabus_save"), data)
        self.assertRedirects(response, reverse("planner:tasks"))
        tasks = AcademicTask.objects.filter(user=self.user)
        self.assertEqual(tasks.count(), 4)
        exam = tasks.get(title="Midterm Exam 1")
        self.assertEqual((exam.course, exam.source, exam.priority, exam.estimated_minutes), ("CSC 305", "syllabus", "high", 180))
        self.assertEqual(timezone.localtime(exam.due_date).time(), time(14, 0))

        # Saving the same list again doesn't make copies.
        self.client.post(reverse("planner:syllabus_save"), data)
        self.assertEqual(tasks.count(), 4)

    def test_nothing_found(self):
        response = self.client.post(reverse("planner:syllabus_upload"), {"text": "Grading: homework 30%"})
        self.assertContains(response, "No dates were found", status_code=400)

    def test_bad_rows_are_skipped(self):
        self.client.post(reverse("planner:syllabus_save"), {
            "course": "X 100", "rows": 2, "pick-0": "1", "title-0": "HW", "type-0": "bogus", "date-0": "2026-10-01",
            "pick-1": "1", "title-1": "HW", "type-1": "assignment", "date-1": "not a date",
        })
        self.assertFalse(AcademicTask.objects.exists())


def ics(*events):
    body = "".join(
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nSUMMARY:{summary}\r\nLOCATION:{course}\r\n"
        f"DTSTART;TZID=America/New_York:{start}\r\nDTEND;TZID=America/New_York:{start}\r\n"
        "END:VEVENT\r\n"
        for uid, summary, course, start in events
    )
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//D2L//Brightspace//EN\r\n{body}END:VCALENDAR\r\n"


def soon(days, hour=23, minute=59):
    day = timezone.localdate() + timedelta(days=days)
    return datetime.combine(day, time(hour, minute)).strftime("%Y%m%dT%H%M%S")


FEED_URL = "https://mybrightspace.assumption.edu/d2l/le/calendar/feed/user/feed.ics?token=abc123"


@override_settings(PUSH_SEND_INLINE=True, VAPID_PUBLIC_KEY="BKey", VAPID_PRIVATE_KEY="private")
class BrightspaceTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client.login(username="athlete", password="pw-test-123")
        patcher = mock.patch("pywebpush.webpush")
        self.webpush = patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_brightspace_calendar_links(self):
        self.assertEqual(brightspace.check_url(FEED_URL), FEED_URL)
        self.assertEqual(brightspace.check_url(FEED_URL.replace("https://", "webcal://")), FEED_URL)
        for bad in ("http://assumption.brightspace.com/d2l/le/calendar/feed/user/feed.ics",
                    "https://evil.com/d2l/le/calendar/feed/user/feed.ics",
                    "https://brightspace.com.evil.com/d2l/le/calendar/feed/user/feed.ics",
                    "https://assumption.brightspace.com:8443/d2l/le/calendar/feed/user/feed.ics",
                    "https://assumption.brightspace.com/d2l/home", "https://169.254.169.254/feed.ics", ""):
            with self.assertRaises(brightspace.BrightspaceError, msg=bad):
                brightspace.check_url(bad)
        brightspace.check_url("https://assumption.brightspace.com/d2l/le/calendar/feed/user/feed.ics?token=1")
        with self.assertRaisesRegex(brightspace.BrightspaceError, "Subscribe"):
            brightspace.check_url("https://mybrightspace.assumption.edu/d2l/home")  # the home page, not the calendar link
        with self.assertRaises(brightspace.BrightspaceError):
            brightspace.check_url("https://evilmybrightspace.assumption.edu/d2l/le/calendar/feed/user/feed.ics")
        with override_settings(BRIGHTSPACE_HOSTS=["lms.example.edu"]):
            brightspace.check_url("https://lms.example.edu/d2l/le/calendar/feed/user/feed.ics?token=1")

    def test_reads_due_dates(self):
        events = brightspace.parse_ics(ics(
            ("a1", "Lab Report 2 - Due", "CSC-305-01 Data Structures Fall 2026", soon(3)),
            ("a2", "Quiz 3 - Availability Starts", "MAT-118-01 Calculus II", soon(2)),
            ("a3", "Quiz 3 - Availability Ends", "MAT-118-01 Calculus II", soon(4, 13, 30)),
            ("old", "HW 0 - Due", "MAT-118-01 Calculus II", soon(-30)),
        ))
        work = brightspace.work_from_events(events)
        self.assertEqual(sorted(work), ["a1", "a3"])
        self.assertEqual((work["a1"]["title"], work["a1"]["course"], work["a1"]["task_type"]), ("Lab Report 2", "CSC 305", "assignment"))
        self.assertEqual((work["a3"]["title"], work["a3"]["task_type"]), ("Quiz 3", "exam"))
        self.assertEqual(timezone.localtime(work["a3"]["due_date"]).time(), time(13, 30))

    def test_connect_sync_and_notify(self):
        PushSubscription.objects.create(user=self.user, endpoint="https://fcm.googleapis.com/fcm/send/x", p256dh="k", auth="a")
        first = ics(("a1", "HW 1 - Due", "MAT-118-01 Calculus II", soon(3)))
        with mock.patch.object(brightspace, "download", return_value=first):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("planner:brightspace_connect"), {"url": FEED_URL})
        self.assertRedirects(response, reverse("planner:tasks"))
        task = AcademicTask.objects.get(user=self.user)
        self.assertEqual((task.title, task.course, task.source), ("HW 1", "MAT 118", "brightspace"))
        self.webpush.assert_not_called()  # the first sync just fills the list

        # Later: a new assignment and a moved due date both send a notification.
        later = ics(("a1", "HW 1 - Due", "MAT-118-01 Calculus II", soon(5)),
                    ("a2", "HW 2 - Due", "MAT-118-01 Calculus II", soon(7)))
        feed = BrightspaceFeed.objects.get(user=self.user)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(brightspace.sync_feed(feed, text=later), (1, 1))
        titles = [json.loads(call.kwargs["data"])["title"] for call in self.webpush.call_args_list]
        self.assertEqual(titles, ["New on Brightspace: HW 2", "Due date changed: HW 1"])
        task.refresh_from_db()
        self.assertEqual(timezone.localtime(task.due_date).date(), timezone.localdate() + timedelta(days=5))

        # Deleting a Brightspace item keeps it from coming back.
        self.client.post(reverse("planner:task_delete", args=[task.pk]))
        feed.refresh_from_db()
        brightspace.sync_feed(feed, text=later)
        self.assertEqual(list(AcademicTask.objects.values_list("title", flat=True)), ["HW 2"])

    def test_bad_link_is_not_saved(self):
        with mock.patch.object(brightspace, "download", side_effect=brightspace.BrightspaceError("Brightspace didn't accept that link.")):
            response = self.client.post(reverse("planner:brightspace_connect"), {"url": FEED_URL})
        self.assertContains(response, "didn&#x27;t accept", status_code=400)
        self.assertFalse(BrightspaceFeed.objects.exists())
        response = self.client.post(reverse("planner:brightspace_connect"), {"url": "https://example.com/x.ics"})
        self.assertContains(response, "isn&#x27;t a Brightspace link", status_code=400)

    def test_checks_again_when_stale(self):
        feed = BrightspaceFeed.objects.create(user=self.user, url=FEED_URL, synced_at=timezone.now() - timedelta(hours=2))
        text = ics(("a1", "HW 1 - Due", "MAT 118", soon(3)))
        with mock.patch.object(brightspace, "download", return_value=text) as download:
            self.client.get(reverse("planner:app_status"))
            self.client.get(reverse("planner:dashboard"))  # synced a moment ago, so not again
        download.assert_called_once()
        feed.refresh_from_db()
        self.assertGreater(feed.synced_at, timezone.now() - timedelta(minutes=1))
        self.assertTrue(AcademicTask.objects.filter(title="HW 1").exists())

    def test_disconnect(self):
        BrightspaceFeed.objects.create(user=self.user, url=FEED_URL)
        AcademicTask.objects.create(user=self.user, title="HW 1", course="MAT 118", source="brightspace",
                                    external_id="a1", due_date=timezone.now() + timedelta(days=1))
        self.client.post(reverse("planner:brightspace_disconnect"), {"remove_work": "1"})
        self.assertFalse(BrightspaceFeed.objects.exists())
        self.assertFalse(AcademicTask.objects.exists())

    def test_downloads_refuse_redirects(self):
        import urllib.error

        error = urllib.error.HTTPError(FEED_URL, 302, "Found", {}, None)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
            with self.assertRaisesRegex(brightspace.BrightspaceError, "log-in page"):
                brightspace.download(FEED_URL)


class AllDayAndScheduleTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client.login(username="athlete", password="pw-test-123")

    def test_all_day_items_stay_on_their_day(self):
        day = timezone.localdate() + timedelta(days=3)
        text = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:q7\r\nSUMMARY:quiz 7\r\nLOCATION:Discrete Structures\r\n"
                f"DTSTART;VALUE=DATE:{day:%Y%m%d}\r\nDTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n")
        work = brightspace.work_from_events(brightspace.parse_ics(text))
        self.assertEqual(timezone.localtime(work["q7"]["due_date"]).date(), day)

        # One saved a day late by the old reading is moved back without a "due date changed" alert.
        feed = BrightspaceFeed.objects.create(user=self.user, url=FEED_URL, synced_at=timezone.now())
        AcademicTask.objects.create(user=self.user, title="quiz 7", course="Discrete Structures", source="brightspace",
                                    external_id="q7", due_date=work["q7"]["due_date"] + timedelta(days=1))
        self.assertEqual(brightspace.sync_feed(feed, text=text), (0, 0))
        self.assertEqual(timezone.localtime(AcademicTask.objects.get().due_date).date(), day)

    def test_academic_work_shows_on_my_schedule(self):
        due = timezone.localtime() + timedelta(days=2)
        AcademicTask.objects.create(user=self.user, title="hw7", course="Data Structures", due_date=due.replace(hour=23, minute=59))
        AcademicTask.objects.create(user=self.user, title="Old done one", course="X", completed=True, due_date=due)
        AcademicTask.objects.create(user=self.user, title="Far away", course="X", due_date=due + timedelta(days=30))
        response = self.client.get(reverse("planner:schedule"))
        self.assertContains(response, "hw7")
        self.assertContains(response, "Due 11:59 PM")
        self.assertContains(response, "type-deadline")
        self.assertNotContains(response, "Old done one")
        self.assertNotContains(response, "Far away")
        self.assertContains(response, "data-theme-toggle")
