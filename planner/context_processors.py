def app_shell(request):
    """Data for the phone app's "+" menu. Only looked up when a page actually uses it."""

    def coach_teams():
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated and user.profile.is_verified_coach):
            return []
        from .models import Team

        return list(Team.coached_by(user).order_by("name"))

    return {"app_coach_teams": coach_teams, "festive_season": festive_season()}


def festive_season(today=None):
    """Holiday decorations are offered Dec 1 - Jan 6. FESTIVE_THEME=on offers them all year, =off never."""
    from django.conf import settings
    from django.utils import timezone

    setting = getattr(settings, "FESTIVE_THEME", "auto")
    if setting == "off":
        return False
    if setting == "on":
        return True
    today = today or timezone.localdate()
    return today.month == 12 or (today.month == 1 and today.day <= 6)
