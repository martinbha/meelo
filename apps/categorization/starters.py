"""Conservative merchant defaults for first-time card imports."""

from typing import Any

from apps.core.blind_index import SearchKey
from apps.core.errors import InvalidRequestError
from apps.core.names import name_index

from .models import Category
from .normalization import normalize_merchant

DEFAULTS = {
    "쿠팡": "Shopping",
    "다이소": "Shopping",
    "무신사": "Shopping",
    "배달의민족": "Dining",
    "요기요": "Dining",
    "쿠팡이츠": "Dining",
    "스타벅스": "Coffee",
    "이디야커피": "Coffee",
    "메가커피": "Coffee",
    "이마트": "Groceries",
    "홈플러스": "Groceries",
    "롯데마트": "Groceries",
    "카카오택시": "Transport",
    "티머니": "Transport",
    "넷플릭스": "Subscriptions",
    "netflix": "Subscriptions",
    "이케아": "Household",
}


def starter_category(
    merchant: str, *, user: Any, data_key: bytes, search_key: SearchKey | bytes, version: int
) -> Category | None:
    try:
        name = DEFAULTS.get(normalize_merchant(merchant))
    except InvalidRequestError:
        return None
    if not name:
        return None
    index = name_index(Category, name, user, search_key)
    existing = Category.objects.filter(user=user, parent=None, name_blind_index=index).first()
    if existing:
        usable = existing.is_active and existing.category_type == Category.CategoryType.EXPENSE
        return existing if usable else None
    category = Category(
        user=user, category_type=Category.CategoryType.EXPENSE, name_blind_index=index
    )
    category.encrypt_fields({"name_encrypted": name}, key=data_key, key_version=version)
    category.save()
    return category
