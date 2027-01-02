"""The rules in apps/core/htmx.py and static/css/app.css, checked over every page."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.test import Client
from django.urls import get_resolver, reverse

from apps.core.form_renderer import BootstrapRenderer
from apps.financial_accounts.models import FinancialAccount
from apps.transactions.forms import ManualTransactionForm
from tests.factories import make_account, make_transaction
from tests.test_pipeline_failure_modes import worker_user as worker_user

pytestmark = pytest.mark.django_db

TEMPLATES = sorted((settings.BASE_DIR / "templates").rglob("*.html"))
STYLES = (settings.BASE_DIR / "static/css/app.css").read_text()

#: Pages that take no identifier and answer a plain GET with a page.
PAGES = sorted(
    name
    for name, entries in get_resolver().reverse_dict.lists()
    if isinstance(name, str)
    and any(not parameters for _, parameters in [entry[0][0] for entry in entries])
    and name
    not in {
        "audit-verify",
        "drafts-confirm",
        "health-check",
        "logout",
        "recovery-codes-regenerate",
        "sessions-revoke-others",
    }
)


@pytest.fixture
def owner(worker_user: Any, client: Client) -> Any:
    client.force_login(worker_user)
    return worker_user


def test_the_page_list_is_not_accidentally_empty() -> None:
    assert {"dashboard", "transaction-list", "report-trend", "installment-list"} <= set(PAGES)


@pytest.mark.parametrize("name", PAGES)
def test_every_page_has_a_full_and_a_partial_form(owner: Any, client: Client, name: str) -> None:
    url = reverse(name)
    full = client.get(url)
    if full.status_code == 302:
        pytest.skip("redirects when already signed in")
    partial = client.get(url, HTTP_HX_REQUEST="true")

    body = full.content.decode()
    assert body.count("<main") == body.count('<header class="site-header"') == 1
    assert "HX-Request" in full["Vary"]
    fragment = partial.content.decode()
    assert partial.status_code == full.status_code
    assert "<!doctype" not in fragment.lower()
    assert "<main" not in fragment and "site-header" not in fragment
    assert fragment.lstrip().startswith("<title>")


def test_error_responses_are_partial_too(owner: Any, client: Client) -> None:
    for url, status in (
        ("/nowhere/", 404),
        (reverse("report-trend") + "?months=5", 400),
    ):
        response = client.get(url, HTTP_HX_REQUEST="true")
        assert response.status_code == status
        assert "<!doctype" not in response.content.decode().lower()


def test_old_messages_are_cleared_by_the_next_page(owner: Any, client: Client) -> None:
    fragment = client.get(reverse("transaction-list"), HTTP_HX_REQUEST="true").content.decode()
    assert re.search(r'id="flash-messages"[^>]*hx-swap-oob="true"[^>]* hidden', fragment)


def test_signing_in_reloads_the_whole_page(client: Client) -> None:
    target = reverse("transaction-list")
    plain = client.get(target)
    assert plain.status_code == 302
    boosted = client.get(target, HTTP_HX_REQUEST="true")
    assert boosted.status_code == 204
    assert boosted["HX-Redirect"] == plain["Location"]


def test_ordinary_redirects_are_left_to_the_browser(owner: Any, client: Client) -> None:
    row = make_transaction(owner, make_account(owner), status="confirmed")
    response = client.get(reverse("transaction-edit", args=[row.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 302


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda path: path.name)
def test_templates_follow_the_conventions(path: Path) -> None:
    text = path.read_text()
    for form in re.findall(r"<form\b.*?</form>", text, re.S):
        if re.search(r'method="post"', form, re.I):
            assert "{% csrf_token %}" in form
    # Unsafe requests come from forms, which carry the token.
    assert not re.search(r"hx-(post|put|patch|delete)", text)
    assert not re.search(r"\sstyle=|\son[a-z]+=|\sx-data", text)
    assert not re.search(r'(src|href)="(https?:)?//', text)
    assert "<script>" not in text


def test_a_request_without_a_token_is_refused(owner: Any) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(owner)
    for headers in ({}, {"HX-Request": "true"}):
        response = client.post(reverse("financial-account-new"), {}, headers=headers)
        assert response.status_code == 403


def test_vendored_styles_reference_nothing_outside_this_site() -> None:
    for path in (settings.BASE_DIR / "static").rglob("*.css"):
        text = path.read_text()
        assert "@import" not in text
        assert "sourceMappingURL" not in text
        for target in re.findall(r"url\(\s*[\"']?([^\"')]+)", text):
            assert target.startswith(("data:", "#")), (path.name, target[:40])


def test_every_tone_comes_from_the_tokens() -> None:
    root, rest = STYLES.split("}", 1)
    assert "--tone-good:" in root
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgb\(", rest)


def test_every_status_a_page_can_show_has_a_tone() -> None:
    from apps.observations.models import ImportedObservation
    from apps.transactions.models import CanonicalTransaction

    for status in CanonicalTransaction.Status.values:
        assert f".status-{status}" in STYLES
    for status in ImportedObservation.ReviewStatus.values:
        if status != "merged":  # Neutral on purpose: nothing is left to do.
            assert f".status-{status}" in STYLES
    for level in ("low", "medium", "high"):
        assert f".confidence-{level}" in STYLES


def luminance(colour: str) -> float:
    channels = [int(colour[index : index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


@pytest.mark.parametrize("tone", ["good", "caution", "bad", "neutral"])
def test_each_tone_is_readable_on_its_background(tone: str) -> None:
    tokens = dict(re.findall(r"--(tone-[a-z-]+): (#[0-9a-f]{6});", STYLES))
    pair = sorted([luminance(tokens[f"tone-{tone}"]), luminance(tokens[f"tone-{tone}-bg"])])
    assert (pair[1] + 0.05) / (pair[0] + 0.05) >= 4.5


def test_form_controls_get_the_framework_class(owner: Any) -> None:
    html = ManualTransactionForm(user=owner, renderer=BootstrapRenderer()).as_p()
    assert re.search(r'<input[^>]*name="merchant"[^>]*class="form-control"', html)
    assert re.search(r'<select[^>]*name="currency|<select[^>]*class="form-select"', html)
    assert FinancialAccount.AccountType.values
