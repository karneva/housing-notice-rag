"""공용 공급 유형 모듈(housing_rag.supply_types): 요청 이름 해석과 별칭 확장.

기대값은 별칭표(DEFAULT_ALIASES)를 보고 손으로 적었다. 별칭 목록은 파이썬 문자열 정렬 순서다
('생'(U+C0DD) < '신'(U+C2E0), ' '(U+0020) < 한글, '공'(U+ACF5) < '별'(U+BCC4) < '특'(U+D2B9)).
"""

import subprocess
import sys

import pytest

from housing_rag.domain import ToolNeedsInfo
from housing_rag.supply_types import (
    DEFAULT_UMBRELLA_GROUPS,
    SupplyTypeMapper,
    UnknownSupplyTypeError,
    match_aliases,
    match_evidence_labels,
    resolve_canonical_names,
    resolve_evidence_names,
    unknown_supply_type_message,
)

MAPPER = SupplyTypeMapper()

NEWLYWED_ALIASES = (
    "신혼부부",
    "신혼부부 특공",
    "신혼부부 특별공급",
    "신혼부부특별공급",
    "신혼특공",
)
FIRST_HOME_ALIASES = ("생애최초", "생애최초 특공", "생애최초 특별공급", "생애최초특별공급")


@pytest.mark.parametrize(
    "requested",
    ["신혼부부 특공", "신혼부부특별공급", "신혼특공", "신혼부부", "  신혼부부 특별공급 "],
)
def test_every_newlywed_alias_expands_to_the_same_alias_set(requested):
    assert match_aliases([requested], MAPPER) == NEWLYWED_ALIASES


def test_expansion_unions_aliases_of_several_types_sorted():
    expected = (*FIRST_HOME_ALIASES, *NEWLYWED_ALIASES)
    assert match_aliases(["신혼특공", "생애최초"], MAPPER) == expected


def test_unicode_whitespace_in_request_is_normalized_like_ingest():
    # NBSP·전각 공백·탭도 normalize_name이 한 칸으로 줄인다
    requested = ["신혼부부\u00a0특별공급", "\t신혼부부\u3000특공"]
    assert match_aliases(requested, MAPPER) == NEWLYWED_ALIASES


def test_resolve_keeps_first_appearance_order_and_drops_duplicates():
    requested = ["신혼특공", "생애최초", "신혼부부", "생애최초 특공"]
    assert resolve_canonical_names(requested, MAPPER) == ("신혼부부 특별공급", "생애최초 특별공급")


def test_empty_request_resolves_to_nothing():
    assert resolve_canonical_names([], MAPPER) == ()
    assert match_aliases([], MAPPER) == ()


def test_unknown_names_raise_needs_info_listing_them_in_input_order():
    with pytest.raises(ToolNeedsInfo) as info:
        match_aliases(["신혼희망", "신혼부부", "일반공급"], MAPPER)
    err = info.value
    assert isinstance(err, UnknownSupplyTypeError)
    assert isinstance(err, ValueError)
    assert err.user_message == (
        "공급 유형 '신혼희망, 일반공급'을(를) 공고 원문 기준 유형으로 찾지 못했습니다. "
        "공고에 적힌 공급 유형 이름(예: 신혼부부 특별공급, 생애최초 특별공급)으로 알려 주세요."
    )


@pytest.mark.parametrize("label", ["일반공급", "특별공급", "합계"])
def test_umbrella_labels_are_not_a_supply_type_request(label):
    # 상위 구분 표기는 특정 유형이 아니다: 경쟁률 집계와 같이 되묻는다
    with pytest.raises(UnknownSupplyTypeError):
        resolve_canonical_names([label], MAPPER)


# --- 근거 검색용 해석: 상위 구분 표기는 묶는 유형으로 펼친다 ---------------------------

SPECIAL_TYPES = (
    "기관추천 특별공급",
    "노부모부양 특별공급",
    "다자녀가구 특별공급",
    "생애최초 특별공급",
    "신생아 특별공급",
    "신혼부부 특별공급",
    "이전기관 특별공급",
    "청년 특별공급",
)  # 별칭표의 특별공급 표준명 8개, 정렬 ('기' < '노' < '다' < '생' < '신생' < '신혼' < '이' < '청')


def test_default_umbrella_groups_table():
    assert DEFAULT_UMBRELLA_GROUPS["일반공급"] == ("일반공급 1순위", "일반공급 2순위")
    for label in ("특별공급", "특별공급 계", "특별공급 합계"):
        assert tuple(sorted(DEFAULT_UMBRELLA_GROUPS[label])) == SPECIAL_TYPES


def test_evidence_resolution_expands_general_supply_umbrella():
    assert resolve_evidence_names(["일반공급"], MAPPER) == ("일반공급 1순위", "일반공급 2순위")


def test_evidence_resolution_keeps_order_and_dedupes_across_umbrella_and_alias():
    requested = ["1순위", "일반공급", "신혼특공"]
    assert resolve_evidence_names(requested, MAPPER) == (
        "일반공급 1순위",
        "일반공급 2순위",
        "신혼부부 특별공급",
    )


def test_evidence_resolution_of_special_supply_umbrella_is_every_special_type():
    assert resolve_evidence_names(["특별공급 합계"], MAPPER) == SPECIAL_TYPES


@pytest.mark.parametrize("names", [["합계"], ["계"], ["소계"], ["신혼희망"], ["일반공급", "합계"]])
def test_evidence_resolution_still_asks_for_totals_and_unknown_names(names):
    with pytest.raises(UnknownSupplyTypeError):
        resolve_evidence_names(names, MAPPER)


def test_evidence_labels_for_specific_types_equal_competition_aliases():
    # 특정 유형만 요청하면 경쟁률 집계와 같은 별칭 목록 (상위·합계 표기는 더하지 않는다)
    for names in (["신혼부부"], ["일반 2순위", "생애최초"]):
        assert match_evidence_labels(names, MAPPER) == match_aliases(names, MAPPER)
    assert match_evidence_labels(["신혼부부"], MAPPER) == NEWLYWED_ALIASES


def test_evidence_labels_for_general_supply_umbrella():
    # 1·2순위 모든 별칭 + 요청한 '일반공급' 표기. '일반 ' < '일반공급' (공백 < 한글)
    assert match_evidence_labels(["일반공급"], MAPPER) == (
        "1순위",
        "2순위",
        "일반 1순위",
        "일반 2순위",
        "일반공급",
        "일반공급 1순위",
        "일반공급 2순위",
        "일반공급1순위",
        "일반공급2순위",
    )


def test_evidence_labels_keep_the_requested_umbrella_normalized():
    # 탭 + '특별공급  계 ' -> '특별공급 계' (묶는 유형: 특별공급 전부).
    # 요청한 그 표기만 들어가고 다른 특별공급 상위 표기는 들어가지 않는다.
    labels = match_evidence_labels(["\t특별공급  계 ", "다자녀"], MAPPER)
    assert "특별공급 계" in labels
    assert "특별공급" not in labels and "특별공급 합계" not in labels
    assert set(NEWLYWED_ALIASES) <= set(labels)


def test_evidence_labels_empty_request():
    assert match_evidence_labels([], MAPPER) == ()
    assert resolve_evidence_names([], MAPPER) == ()


def test_competition_resolution_still_rejects_umbrella_labels():
    # 경쟁률: 1·2순위 합은 분모가 겹치므로 '일반공급'은 여전히 되묻는다
    with pytest.raises(UnknownSupplyTypeError):
        match_aliases(["일반공급"], MAPPER)


def test_custom_mapper_without_groups_still_asks_for_non_target_labels():
    m = SupplyTypeMapper({"A형": ("에이",)}, non_target_labels=("합계", "일반공급"))
    assert m.umbrella_members("일반공급") is None
    assert match_evidence_labels(["에이"], m) == ("A형", "에이")
    with pytest.raises(UnknownSupplyTypeError):
        match_evidence_labels(["일반공급"], m)


def test_custom_umbrella_groups():
    m = SupplyTypeMapper(
        {"A형": ("에이",), "B형": ()},
        non_target_labels=("전체", "합계"),
        residual_types=(),
        umbrella_groups={" 전체 ": ("A형",)},
    )
    assert m.umbrella_members("전체") == frozenset({"A형"})
    assert resolve_evidence_names(["전체"], m) == ("A형",)
    # 'A' U+0041 < '에' U+C5D0 < '전' U+C804
    assert match_evidence_labels(["전체"], m) == ("A형", "에이", "전체")
    assert match_evidence_labels(["B형"], m) == ("B형",)
    with pytest.raises(UnknownSupplyTypeError):
        match_evidence_labels(["합계"], m)


@pytest.mark.parametrize(
    ("groups", "message"),
    [
        ({"없는표기": ("A형",)}, "비대상 표기에 없음"),
        ({"전체": ("C형",)}, "표준명이 아님"),
        ({"전체": ()}, "묶인 유형이 없음"),
    ],
)
def test_invalid_umbrella_groups_are_rejected(groups, message):
    with pytest.raises(ValueError, match=message):
        SupplyTypeMapper({"A형": ()}, non_target_labels=("전체",), umbrella_groups=groups)


def test_no_partial_string_guessing():
    for name in ("신혼", "신혼부부 특별공급(추가)", "신 혼부부"):
        with pytest.raises(UnknownSupplyTypeError):
            match_aliases([name], MAPPER)


def test_custom_table():
    m = SupplyTypeMapper({"A형": ("에이", "a")}, non_target_labels=(), residual_types=())
    assert match_aliases(["에이"], m) == ("A형", "a", "에이")
    with pytest.raises(UnknownSupplyTypeError):
        match_aliases(["신혼부부"], m)


def test_message_has_no_internal_details():
    message = unknown_supply_type_message(["x"])
    assert "x" in message
    for internal in ("SQL", "별칭표", "Mapper", "alias"):
        assert internal not in message


def test_analytics_path_re_exports_the_same_objects():
    import housing_rag.supply_types as shared
    from housing_rag.analytics import competition
    from housing_rag.analytics import supply_types as legacy

    for name in (
        "DEFAULT_ALIASES",
        "DEFAULT_NON_TARGET_LABELS",
        "DEFAULT_RESIDUAL_TYPES",
        "WHITESPACE_CHARS",
        "WHITESPACE_RUN_PATTERN",
        "SupplyTypeMapper",
        "normalize_name",
    ):
        assert getattr(legacy, name) is getattr(shared, name)
    assert competition.UnknownSupplyTypeError is shared.UnknownSupplyTypeError


def test_shared_module_depends_only_on_domain():
    code = (
        "import sys, housing_rag.supply_types; "
        "print(sorted(m for m in sys.modules if m.startswith('housing_rag')))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "['housing_rag', 'housing_rag.domain', 'housing_rag.supply_types']"
