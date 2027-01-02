from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.categorization.models import Category
from apps.core.blind_index import SearchKey
from apps.core.encrypted_fields import encryption_required
from apps.core.key_management import get_user_data_key, get_user_search_key, load_master_key
from apps.core.names import name_index
from apps.core.searchable import institution_index
from apps.financial_accounts.models import FinancialAccount
from apps.users.models import User


class Command(BaseCommand):
    help = "Load safe starter categories and a representative account for a user."

    def add_arguments(self, parser) -> None:  # type: ignore[no-untyped-def]
        parser.add_argument("--email", required=True, help="Email address of the target user.")

    @transaction.atomic
    def handle(self, *args: object, **options: object) -> None:
        email = str(options["email"]).strip().lower()
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist as exc:
            raise CommandError(f"No user exists for {email}.") from exc

        categories = (
            ("Groceries", "fixture-groceries", Category.CategoryType.EXPENSE),
            ("Salary", "fixture-salary", Category.CategoryType.INCOME),
            ("Transfers", "fixture-transfers", Category.CategoryType.TRANSFER),
        )
        data_key: bytes | None = None
        search_key: SearchKey | None = None
        if encryption_required():
            # Written exactly as the setup pages write them, so the loaded rows
            # are readable, findable, and count as duplicates of a same-named
            # one the owner adds later.
            master_key = load_master_key()
            data_key = get_user_data_key(user=user, actor=user, master_key=master_key)
            search_key = get_user_search_key(user=user, actor=user, master_key=master_key)

        def save(record: Category | FinancialAccount, **values: str) -> None:
            if data_key is not None:
                record.encrypt_fields(values, key=data_key, key_version=user.encryption_key_version)
            else:
                for field, value in values.items():
                    setattr(record, field, value)
            record.save()

        for name, blind_index, category_type in categories:
            if search_key is not None:
                blind_index = name_index(Category, name, user, search_key)
            if Category.objects.filter(
                user=user, name_blind_index=blind_index, parent=None
            ).exists():
                continue
            save(
                Category(
                    user=user,
                    name_blind_index=blind_index,
                    category_type=category_type,
                    is_system=True,
                ),
                name_encrypted=name,
            )

        account_name, institution = "Checking account", "Example bank"
        account_index, bank_index = "fixture-checking", "fixture-bank"
        if search_key is not None:
            account_index = name_index(FinancialAccount, account_name, user, search_key)
            bank_index = institution_index(institution, user_id=user.pk, key=search_key)
        if not FinancialAccount.objects.filter(user=user, name_blind_index=account_index).exists():
            save(
                FinancialAccount(
                    user=user,
                    name_blind_index=account_index,
                    institution_blind_index=bank_index,
                    account_type=FinancialAccount.AccountType.CHECKING,
                    currency="KRW",
                ),
                name_encrypted=account_name,
                institution_encrypted=institution,
            )
        self.stdout.write(self.style.SUCCESS(f"Loaded domain fixtures for {email}."))
