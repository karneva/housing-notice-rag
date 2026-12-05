import sys

import pytest

from housing_rag.analytics.supply_types import WHITESPACE_CHARS, SupplyTypeMapper, normalize_name


@pytest.mark.parametrize(
    "raw",
    [
        "신혼부부",
        "신혼부부 특별공급",
        "신혼부부특별공급",
        "  신혼부부   특별공급 ",
        "신혼부부\t특별공급",
    ],
)
def test_newlywed_aliases_map_to_one_canonical_name(raw):
    assert SupplyTypeMapper().canonical(raw) == "신혼부부 특별공급"


@pytest.mark.parametrize(
    "raw",
    ["신혼부부 특별공급(추가)", "신혼", "특별공급", "신 혼부부", "", "기타"],
)
def test_unknown_names_are_not_guessed(raw):
    # 부분 문자열이 겹쳐도 별칭표에 없으면 None
    assert SupplyTypeMapper().canonical(raw) is None


def test_custom_alias_table():
    m = SupplyTypeMapper({"A형": ("에이", "a")})
    assert m.canonical("에이") == "A형"
    assert m.canonical("A형") == "A형"
    assert m.canonical("b") is None
    assert m.known_aliases() == ("A형", "a", "에이")
    assert m.aliases_for(["A형"]) == ("A형", "a", "에이")
    assert m.aliases_for(["없는유형"]) == ()


def test_alias_registered_to_two_canonicals_is_rejected():
    with pytest.raises(ValueError):
        SupplyTypeMapper({"가": ("공통",), "나": ("공통",)})


def test_normalize_name_only_trims_and_collapses_whitespace():
    assert normalize_name("  a  b ") == "a b"
    assert normalize_name("ab") == "ab"


def test_whitespace_chars_match_python_definition():
    # SQL과 파이썬이 같은 문자 집합을 쓰므로, 그 집합이 파이썬 str.isspace()와 같아야 한다
    expected = "".join(chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace())
    assert expected == WHITESPACE_CHARS


@pytest.mark.parametrize(
    "raw",
    [
        "신혼부부\n",
        "\t신혼부부 특별공급",
        "신혼부부 특별공급",  # NBSP
        "　신혼부부　특별공급　",  # 전각 공백
        "신혼부부\r\n특별공급",
    ],
)
def test_unicode_whitespace_is_normalized(raw):
    assert SupplyTypeMapper().canonical(raw) == "신혼부부 특별공급"


def test_normalize_collapses_then_trims():
    assert normalize_name("\t a  \n b 　") == "a b"


def test_non_target_labels_are_known_but_never_canonical():
    m = SupplyTypeMapper()
    for label in ("일반공급", "특별공급", " 합계 "):
        assert m.canonical(label) is None
        assert m.is_non_target_label(label)
        assert m.is_known(label)
    assert not m.is_known("신혼희망")
    assert "일반공급" in m.known_labels()
    assert "일반공급" not in m.known_aliases()


def test_non_target_label_cannot_also_be_an_alias():
    with pytest.raises(ValueError):
        SupplyTypeMapper({"가": ("합계",)})


def test_default_targets_exclude_residual_rank():
    targets = SupplyTypeMapper().default_targets()
    assert "일반공급 1순위" in targets
    assert "신혼부부 특별공급" in targets
    assert "일반공급 2순위" not in targets


# ---------------------------------------------------------------------------
# 공급 계열 (일반공급과 특별공급은 한 분모로 합치지 않는다)
# ---------------------------------------------------------------------------


def test_default_families():
    m = SupplyTypeMapper()
    assert m.family("일반공급 1순위") == "일반공급"
    assert m.family("일반공급 2순위") == "일반공급"
    for name in m.canonical_names() - {"일반공급 1순위", "일반공급 2순위"}:
        assert m.family(name) == "특별공급", name
    assert m.is_residual("일반공급 2순위") and not m.is_residual("일반공급 1순위")


def test_split_by_family_orders_families_and_members():
    m = SupplyTypeMapper()
    split = m.split_by_family(["생애최초 특별공급", "일반공급 1순위", "신혼부부 특별공급"])
    # 계열: 일반공급 → 특별공급. 계열 안: 별칭표 순서(신혼부부 → 생애최초)
    assert split == (
        ("일반공급", ("일반공급 1순위",)),
        ("특별공급", ("신혼부부 특별공급", "생애최초 특별공급")),
    )
    assert m.split_by_family([]) == ()
    with pytest.raises(ValueError):
        m.split_by_family(["신혼부부"])  # 별칭은 표준명이 아님


def test_custom_table_without_families_keeps_each_type_alone():
    m = SupplyTypeMapper({"A형": ("에이",), "B형": ()})
    assert m.family("A형") == "A형"
    assert m.split_by_family(["B형", "A형"]) == (("A형", ("A형",)), ("B형", ("B형",)))


def test_custom_families_are_validated():
    aliases = {"A형": (), "B형": (), "C형": ()}
    m = SupplyTypeMapper(aliases, families={"묶음": ("A형", "B형")})
    assert m.split_by_family(["C형", "B형", "A형"]) == (
        ("묶음", ("A형", "B형")),
        ("C형", ("C형",)),
    )
    with pytest.raises(ValueError, match="중복"):
        SupplyTypeMapper(aliases, families={"가": ("A형",), "나": ("A형",)})
    with pytest.raises(ValueError, match="표준명"):
        SupplyTypeMapper(aliases, families={"가": ("D형",)})
    with pytest.raises(ValueError, match="유형이 없음"):
        SupplyTypeMapper(aliases, families={"가": ()})
