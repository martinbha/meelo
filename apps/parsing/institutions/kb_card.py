"""KB Kookmin Card and KB Pay usage screens."""

from .base import InstitutionParser, InstitutionProfile


class KbCardParser(InstitutionParser):
    profile = InstitutionProfile(
        version="1.0",
        default_source_type="card_transaction_list",
        balance_column=False,
        chrome_markers=("전체", "더보기", "조회기간", "카드선택", "혜택", "포인트"),
        name="kb_card",
        display_name="KB국민카드",
        institution_markers=(
            "kb국민카드",
            "국민카드",
            "kb 국민카드",
            "국민 카드",
            "kb pay",
            "kbpay",
            "kb kookmin card",
            "kookmin card",
            "kb card",
        ),
        layout_markers=(
            "이용내역",
            "승인내역",
            "승인번호",
            "할부",
            "일시불",
            "청구금액",
            "카드이용",
        ),
        source_type_markers={
            "credit_card_payment": ("결제완료", "납부완료", "대금결제 완료", "출금완료"),
            "card_transaction_detail": ("승인상세", "이용상세", "거래상세", "이용내역 상세"),
            "credit_card_statement": ("이용대금명세서", "명세서", "청구서", "결제예정금액"),
            "card_transaction_list": ("이용내역", "승인내역", "이용 내역", "승인 내역"),
        },
    )
