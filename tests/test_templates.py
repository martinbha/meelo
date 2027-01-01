from typing import Any, cast

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse


def test_login_uses_shared_template_shell(client: Client) -> None:
    response = client.get(reverse("login"))
    content = response.content.decode()

    assert response.status_code == 200
    assert 'id="main-content"' in content
    assert 'hx-boost="true"' in content
    assert 'src="/static/js/vendor/htmx-2.0.4.min.js"' in content
    # The production policy is script-src 'self': anything else never runs.
    assert "https://" not in content.split("</head>")[0]
    assert 'href="/static/css/app.css"' in content
    assert 'src="/static/js/app.js"' in content
    assert 'name="csrfmiddlewaretoken"' in content
    assert '<form method="post" hx-boost="false">' in content


def test_static_files_use_manifest_storage_and_a_dedicated_root() -> None:
    from config.settings import base

    assert base.STORAGES["staticfiles"]["BACKEND"].endswith("ManifestStaticFilesStorage")
    assert settings.STATIC_ROOT.name == "staticfiles"


def test_collected_static_files_are_served_when_debug_is_off(
    client: Client, settings: Any, tmp_path: Any
) -> None:
    css = tmp_path / "css"
    css.mkdir()
    (css / "app.css").write_text("body { color: black; }", encoding="utf-8")
    settings.STATIC_ROOT = tmp_path
    settings.DEBUG = False

    response = client.get("/static/css/app.css")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/css")
    streaming_response = cast(Any, response)
    assert b"".join(streaming_response.streaming_content) == b"body { color: black; }"


def test_base_shell_exposes_progress_indicator(client: Client) -> None:
    response = client.get(reverse("login"))

    assert 'id="global-progress"' in response.content.decode()


@pytest.mark.django_db
def test_authenticated_dashboard_uses_shared_shell(client: Client, django_user_model: Any) -> None:
    user = django_user_model.objects.create_user("shell@example.com", password="password")
    client.force_login(user)

    response = client.get(reverse("dashboard"))

    assert response.status_code == 200
    content = response.content.decode()
    assert "<!doctype html>" in content
    assert 'id="dashboard-heading"' in content
    assert reverse("transaction-list") in content
    assert reverse("upload-list") in content
    assert f'<form action="{reverse("logout")}" method="post" hx-boost="false">' in content


@pytest.mark.django_db
def test_htmx_navigation_returns_content_without_duplicate_shell(
    client: Client, django_user_model: Any
) -> None:
    user = django_user_model.objects.create_user("partial@example.com", password="password")
    client.force_login(user)

    response = client.get(reverse("transaction-list"), HTTP_HX_REQUEST="true")

    assert response.status_code == 200
    content = response.content.decode()
    assert 'id="transactions-heading"' in content
    assert "<!doctype html>" not in content
    assert "<header" not in content


def test_every_page_has_a_partial_form_for_boosted_navigation() -> None:
    """A page that always brings the whole shell would nest it inside itself."""

    for template in (settings.BASE_DIR / "templates").rglob("*.html"):
        assert '{% extends "base.html" %}' not in template.read_text(), template.name


def test_decrypted_pages_are_not_kept_in_browser_storage(client: Client) -> None:
    content = client.get(reverse("login")).content.decode()

    assert '"historyCacheSize":0' in content
