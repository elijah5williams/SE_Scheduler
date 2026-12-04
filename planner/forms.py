from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from .models import AcademicTask, Assignment, Event, FlexibleRoutine, Profile, Team

# Only these school email domains can sign up.
ALLOWED_DOMAINS = {"assumption.edu"}


class DateInput(forms.DateInput):
    input_type = "date"


class TimeInput(forms.TimeInput):
    input_type = "time"


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"


NO_TEAM = "none"


class SignupForm(UserCreationForm):
    """Sign-up for athletes (the main path) or coaches (?as=coach, reviewed by an admin)."""

    field_order = ["first_name", "last_name", "username", "school_email", "team", "password1", "password2", "role"]

    first_name = forms.CharField(max_length=150, label="First name")
    last_name = forms.CharField(max_length=150, label="Last name")
    school_email = forms.EmailField(label="School email")
    team = forms.ChoiceField(
        label="Your team",
        error_messages={"required": "Choose your team, or pick \u201cMy team isn't listed\u201d."},
    )
    role = forms.ChoiceField(choices=Profile.ROLE_CHOICES, widget=forms.HiddenInput, initial=Profile.STUDENT, required=False)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("first_name", "last_name", "username")

    def __init__(self, *args, role=Profile.STUDENT, **kwargs):
        super().__init__(*args, **kwargs)
        self.role = role if role in dict(Profile.ROLE_CHOICES) else Profile.STUDENT
        self.fields["role"].initial = self.role
        self.fields["first_name"].widget.attrs.update(autocomplete="given-name", autocapitalize="words")
        self.fields["last_name"].widget.attrs.update(autocomplete="family-name", autocapitalize="words")
        self.fields["username"].widget.attrs.update(autocapitalize="none", autocorrect="off", spellcheck="false")
        self.fields["school_email"].widget.attrs.update(autocomplete="email", placeholder="first.last@assumption.edu")
        self.fields["password2"].label = "Confirm password"
        if self.role == Profile.COACH:
            del self.fields["team"]
        else:
            teams = [(str(team.pk), team.name.replace("Assumption ", "", 1)) for team in Team.objects.order_by("name")]
            self.fields["team"].choices = [("", "Choose your team")] + teams + [(NO_TEAM, "My team isn't listed")]

    def clean_role(self):
        return self.role  # set by which sign-up page this is, not by the visitor

    def clean_team(self):
        value = self.cleaned_data.get("team")
        if value == NO_TEAM:
            return None
        team = Team.objects.filter(pk=value).first() if str(value).isdigit() else None
        if team is None:
            raise forms.ValidationError("Choose your team, or pick \u201cMy team isn't listed\u201d.")
        return team

    def clean_school_email(self):
        email = self.cleaned_data["school_email"].lower()
        domain = email.rsplit("@", 1)[1]
        if domain not in ALLOWED_DOMAINS:
            raise forms.ValidationError("Please use your school email address.")
        if Profile.objects.filter(school_email=email).exists() or User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(
                "You already have an account (it may have come from your team's roster). "
                "Use \u201cForgot password?\u201d on the log-in page to set your password."
            )
        return email


class EventForm(forms.ModelForm):
    weekdays = forms.MultipleChoiceField(
        choices=Event.WEEKDAYS,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Repeat on",
    )

    class Meta:
        model = Event
        fields = [
            "event_type",
            "title",
            "date",
            "start_time",
            "end_time",
            "location",
            "repeat_weekly",
            "repeat_until",
            "notes",
        ]
        widgets = {
            "date": DateInput(),
            "start_time": TimeInput(format="%H:%M"),
            "end_time": TimeInput(format="%H:%M"),
            "repeat_until": DateInput(),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "date": "First date",
            "repeat_weekly": "Repeat every week",
            "repeat_until": "Repeat until (optional)",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].widget.attrs["placeholder"] = "Example: CSC 305 or Football practice"
        self.fields["location"].widget.attrs["placeholder"] = "Example: Fuller Hall"
        self.fields["notes"].widget.attrs["placeholder"] = "Anything else you want to remember"
        if self.instance.pk and not self.is_bound:
            self.initial["weekdays"] = [str(day) for day in sorted(self.instance.weekday_numbers)]

    def clean(self):
        cleaned_data = super().clean()
        selected_days = cleaned_data.get("weekdays", [])
        if cleaned_data.get("repeat_weekly") and not selected_days and cleaned_data.get("date"):
            selected_days = [str(cleaned_data["date"].weekday())]
        cleaned_data["weekdays"] = selected_days
        return cleaned_data

    def save(self, commit=True):
        event = super().save(commit=False)
        event.weekdays = ",".join(self.cleaned_data.get("weekdays", []))
        if commit:
            event.save()
            self.save_m2m()
        return event


class AcademicTaskForm(forms.ModelForm):
    class Meta:
        model = AcademicTask
        fields = [
            "task_type",
            "title",
            "course",
            "due_date",
            "estimated_minutes",
            "priority",
            "notes",
        ]
        widgets = {
            "due_date": DateTimeInput(format="%Y-%m-%dT%H:%M"),
            "estimated_minutes": forms.NumberInput(attrs={"min": 15, "step": 15}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {"estimated_minutes": "Estimated work time (minutes)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].widget.attrs["placeholder"] = "Example: Merge sort assignment"
        self.fields["course"].widget.attrs["placeholder"] = "Example: CSC 305"
        self.fields["notes"].widget.attrs["placeholder"] = "Requirements, chapters, or reminders"

    def clean_estimated_minutes(self):
        minutes = self.cleaned_data["estimated_minutes"]
        if minutes < 15:
            raise forms.ValidationError("Enter at least 15 minutes.")
        if minutes > 1440:
            raise forms.ValidationError("Break work longer than 24 hours into smaller tasks.")
        return minutes


class FlexibleRoutineForm(forms.ModelForm):
    weekdays = forms.MultipleChoiceField(
        choices=FlexibleRoutine.WEEKDAYS,
        widget=forms.CheckboxSelectMultiple,
        label="Days to schedule",
    )

    class Meta:
        model = FlexibleRoutine
        fields = [
            "title",
            "duration_minutes",
            "window_start",
            "window_end",
            "weekdays",
            "active",
            "notes",
        ]
        widgets = {
            "duration_minutes": forms.NumberInput(attrs={"min": 5, "max": 180, "step": 5}),
            "window_start": TimeInput(format="%H:%M"),
            "window_end": TimeInput(format="%H:%M"),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "duration_minutes": "Time needed each day (minutes)",
            "window_start": "Available from (optional)",
            "window_end": "Available until (optional)",
            "active": "Include this routine when generating plans",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].widget.attrs["placeholder"] = "Example: Bible study"
        self.fields["notes"].widget.attrs["placeholder"] = "Optional reminder or goal"
        self.fields["window_start"].help_text = "Leave both availability fields blank if any open time works."
        self.fields["window_end"].help_text = "Example: breakfast is available until 1:30 PM."
        if self.instance.pk and not self.is_bound:
            self.initial["weekdays"] = [str(day) for day in sorted(self.instance.weekday_numbers)]
        elif not self.is_bound:
            self.initial["weekdays"] = [str(day) for day in range(7)]

    def clean(self):
        cleaned_data = super().clean()
        selected_days = cleaned_data.get("weekdays", [])
        cleaned_data["weekdays"] = ",".join(selected_days)
        return cleaned_data

    def save(self, commit=True):
        routine = super().save(commit=False)
        routine.weekdays = self.cleaned_data["weekdays"]
        if commit:
            routine.save()
            self.save_m2m()
        return routine

class TeamForm(forms.ModelForm):
    class Meta:
        model = Team
        fields = ["name"]
        labels = {"name": "Team name"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].widget.attrs["placeholder"] = "Example: Varsity Football"


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = Assignment
        fields = [
            "event_type", "title", "date", "start_time", "end_time",
            "location", "repeat_weekly", "repeat_until", "notes",
        ]
        widgets = {
            "date": DateInput(),
            "start_time": TimeInput(format="%H:%M"),
            "end_time": TimeInput(format="%H:%M"),
            "repeat_until": DateInput(),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "event_type": "What is it?",
            "date": "First date",
            "repeat_weekly": "Repeat every week",
            "repeat_until": "Repeat until (optional)",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].widget.attrs["placeholder"] = "Example: Lower body lift"
        self.fields["location"].widget.attrs["placeholder"] = "Example: Weight room"
        self.fields["notes"].widget.attrs["placeholder"] = "Anything athletes should bring or know"


class JoinTeamForm(forms.Form):
    code = forms.CharField(max_length=12, label="Team code")

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        try:
            self.team = Team.objects.get(join_code=code)
        except Team.DoesNotExist:
            raise forms.ValidationError("That code doesn't match a team.")
        return code