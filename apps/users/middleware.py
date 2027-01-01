from __future__ import annotations

from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core.client_ip import client_ip

from .sessions import track_session


class SessionTrackingMiddleware:
    """Refresh privacy-safe activity metadata for authenticated sessions."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def _track(self, request: HttpRequest) -> None:
        if request.user.is_authenticated and request.session.session_key:
            track_session(
                user=request.user,
                session_key=request.session.session_key,
                ip_address=client_ip(request),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self._track(request)
        response = self.get_response(request)
        self._track(request)
        return response


class TwoFactorRequiredMiddleware:
    """Keep enrolled users behind verification for every authenticated route."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        allowed = {reverse("login"), reverse("logout"), reverse("two-factor-verify")}
        user = request.user
        requires_verification = (
            user.is_authenticated
            and TOTPDevice.objects.filter(user=user, confirmed=True).exists()
            and not bool(getattr(user, "is_verified", lambda: False)())
        )
        static_path = f"/{settings.STATIC_URL.lstrip('/')}"
        if (
            requires_verification
            and request.path not in allowed
            and not request.path.startswith(static_path)
        ):
            request.session["two_factor_next"] = request.get_full_path()
            return redirect("two-factor-verify")
        return self.get_response(request)
