"""질문의 단지·공고 이름 해석 (notice_names.NoticeCatalog, 순수 함수·네트워크 없음).

공고 목록은 실제 청약홈 주택명 꼴을 본뜬 가짜다.
- 세종스마트시티 엘 수자인 L6·L7·L8·L11블록: 같은 계열, 모두 게시
- 세종 우미 린 센터파크: 게시
- 대전 센터파크 자이: 게시 (이름 조각 '센터파크'가 겹치는 다른 계열)
- 세종 번암리 리치빌 1차·2차: 목록에만 있음(게시 안 됨)
"""

from __future__ import annotations

from datetime import date

import pytest

from housing_rag.domain import (
    MATCHED_BY_BLOCK,
    MATCHED_BY_ID,
    MATCHED_BY_NAME,
    NoticeCandidate,
    NoticeReferenceStatus,
)
from housing_rag.notice_names import (
    MAX_RESOLVED,
    NoticeCatalog,
    candidate_label,
    is_generic,
    normalize,
    variant_key,
)


def _c(notice_id: str, name: str, region: str, *, indexed: bool = True) -> NoticeCandidate:
    return NoticeCandidate(
        notice_id=notice_id,
        name=name,
        region=region,
        notice_date=date(2026, 11, 27),
        indexed=indexed,
    )


SUJAIN = "세종스마트시티 엘 수자인(행정중심복합도시 5-1생활권 {block}블록, 꽃나루마을 {n}단지)"
CATALOG = NoticeCatalog(
    [
        _c("570", SUJAIN.format(block="L6", n=16), "세종"),
        _c("571", SUJAIN.format(block="L7", n=24), "세종"),
        _c("572", SUJAIN.format(block="L8", n=26), "세종"),
        _c("573", SUJAIN.format(block="L11", n=28), "세종"),
        _c("323", "세종 우미 린 센터파크(5-2생활권 S1블록, 글미마을 9단지)", "세종"),
        _c("900", "대전 센터파크 자이", "대전"),
        _c("731", "세종 번암리 리치빌 1차", "세종", indexed=False),
        _c("732", "세종 번암리 리치빌 2차", "세종", indexed=False),
        _c("800", "부산 신혼희망타운 공공분양 입주자모집공고", "부산"),
    ]
)


def test_normalize_ignores_spacing_case_and_punctuation() -> None:
    assert normalize("엘 수자인") == normalize("엘수자인") == "엘수자인"
    assert normalize("L6 블록") == normalize("l6블록") == "l6블록"
    assert normalize("A-4블록") == "a4블록"
    assert normalize("ＬＨ") == "lh"  # 전각 → 반각(NFKC)


@pytest.mark.parametrize(
    ("word", "key"),
    [("L6블록", "l6"), ("A-17BL", "a17"), ("2블록", "2블록"), ("3단지", "3단지"), ("1차", "1차")],
)
def test_variant_keys(word: str, key: str) -> None:
    assert variant_key(normalize(word)) == key


def test_generic_words_are_not_names() -> None:
    for word in ("아파트", "공공분양", "입주자모집공고", "신혼희망타운", "5-1생활권", "본청약"):
        assert is_generic(normalize(word)), word
    assert not is_generic(normalize("센터파크"))


@pytest.mark.parametrize(
    "question",
    [
        "세종 엘 수자인 L6블록 당첨자 발표 언제예요?",
        "엘수자인 l6 당첨자 발표 언제예요?",
        "엘 수자인 L6 블록 당첨자 발표 언제예요?",
    ],
)
def test_block_code_selects_one_notice(question: str) -> None:
    ref = CATALOG.resolve(question)
    assert ref.status is NoticeReferenceStatus.RESOLVED
    assert ref.notice_ids == ("570",)
    # 검색 질의에서 이름·블록 표기는 빠지고 물은 내용은 남는다
    assert "수자인" not in ref.search_text and "L6" not in ref.search_text.upper()
    assert "당첨자 발표" in ref.search_text


def test_two_blocks_of_the_same_family() -> None:
    ref = CATALOG.resolve("엘 수자인 L6이랑 L7 둘 다 넣어도 되나요?")
    assert ref.status is NoticeReferenceStatus.RESOLVED
    assert set(ref.notice_ids) == {"570", "571"}


def test_family_without_block_resolves_all_members_up_to_the_cap() -> None:
    ref = CATALOG.resolve("세종스마트시티 엘 수자인 단지들 전매제한 기간 다 똑같아요?")
    assert ref.status is NoticeReferenceStatus.RESOLVED
    assert set(ref.notice_ids) == {"570", "571", "572", "573"}
    assert len(ref.notice_ids) <= MAX_RESOLVED


def test_block_code_alone_finds_the_indexed_notice() -> None:
    # 단지 이름 없이 'L11'만 말해도 그 블록 표기를 가진 게시 공고는 하나다
    ref = CATALOG.resolve("L11 신혼부부 특공 맞벌이면 소득 기준 몇 %예요?")
    assert ref.notice_ids == ("573",)


def test_unknown_block_of_a_known_family_is_ambiguous() -> None:
    ref = CATALOG.resolve("엘 수자인 L9블록 분양가 얼마예요?")
    assert ref.status is NoticeReferenceStatus.AMBIGUOUS
    assert ref.notice_ids == ()  # 하나로 정하지 못하면 공고를 좁혀 검색하지 않는다


def test_name_only_in_catalog_is_not_indexed() -> None:
    ref = CATALOG.resolve("번암리 리치빌 1차 넣으려는데 분양권 있으면 집 있는 걸로 쳐요?")
    assert ref.status is NoticeReferenceStatus.NOT_INDEXED
    assert [c.notice_id for c in ref.candidates] == ["731"]
    assert ref.notice_ids == ()


def test_shared_name_piece_across_families_is_ambiguous_until_region_narrows() -> None:
    ref = CATALOG.resolve("센터파크 계약은 언제 어디서 하나요?")
    assert ref.status is NoticeReferenceStatus.AMBIGUOUS
    assert {c.notice_id for c in ref.candidates} == {"323", "900"}

    narrowed = CATALOG.resolve("대전 센터파크 계약은 언제 어디서 하나요?")
    assert narrowed.notice_ids == ("900",)


def test_longer_name_match_wins() -> None:
    ref = CATALOG.resolve("우미린 센터파크 신생아 특별공급 물량 얼마나 돼요?")
    assert ref.notice_ids == ("323",)


@pytest.mark.parametrize(
    "question",
    [
        "세종에서 신혼부부 특별공급 경쟁률 알려줘",
        "부산 신혼희망타운 입주자모집공고 일정 알려줘",  # 일반 낱말만 겹친다
        "2027년에 세종에서 분양 예정인 아파트 있어요?",
        "나 신혼부부 특공 당첨될까?",
    ],
)
def test_questions_without_a_complex_name_are_not_resolved(question: str) -> None:
    ref = CATALOG.resolve(question)
    assert ref.status is NoticeReferenceStatus.NONE
    assert ref.notice_ids == () and ref.candidates == ()


def test_empty_catalog_resolves_nothing() -> None:
    assert NoticeCatalog(()).resolve("엘 수자인 L6 분양가").status is NoticeReferenceStatus.NONE


def test_candidate_label_has_name_id_and_date() -> None:
    label = candidate_label(_c("731", "세종 번암리 리치빌 1차", "세종", indexed=False))
    assert label == "세종 번암리 리치빌 1차 (공고 731, 2026.11.27 공고)"


# --- 다른 공고로 정하지 않기 (리뷰 회귀) -----------------------------------------------
#
# 실제 목록에서 문제가 된 이름 꼴을 본뜬 목록. 게시(indexed) 여부도 실제와 같다.
PLACES = NoticeCatalog(
    [
        _c("570", SUJAIN.format(block="L6", n=16), "세종"),
        _c("573", SUJAIN.format(block="L11", n=28), "세종"),
        # 남양주 왕숙: 게시본에는 '왕숙 한신더휴 센텀(남양주 왕숙 A-17BL)'만 있다
        _c("575", "왕숙 한신더휴 센텀(남양주 왕숙 A-17BL) 공공분양주택", "경기"),
        _c("817", "남양주왕숙 A-24블록 신혼희망타운(공공분양)(본청약)", "경기", indexed=False),
        _c("326", "남양주왕숙 A1블록 공공분양주택(본청약)", "경기", indexed=False),
        _c("324", "왕숙 푸르지오 더 퍼스트 1단지 공공분양주택(본청약)", "경기", indexed=False),
        _c("330", "남양주 진접 서한이다음(S1BL)", "경기", indexed=False),
        _c("331", "남양주 별내리슈빌아파트 분양전환 후 잔여세대", "경기", indexed=False),
        _c("560", "화성동탄 센트럴포레스트 공가세대 일반공급", "경기", indexed=False),
        _c("757", "평택 고덕 국제신도시 A-55 대광로제비앙 모아엘가", "경기", indexed=False),
        _c("398", "e편한세상 에코델타 센터포인트", "부산", indexed=False),
        _c("320", "강서자이 에코델타(20블록) 공공분양주택", "부산", indexed=False),
        _c("601", "에코델타시티 디에트르 더 퍼스트", "부산"),
        _c("602", "에코델타시티 푸르지오 센터파크", "부산"),
        _c("420", "성산 더리브 포레스트", "경남", indexed=False),
        _c("431", "안양자이 더 포레스트", "경기", indexed=False),
        _c("436", "더 퍼스트 데시앙", "광주", indexed=False),
        _c("120", "가락마을6단지 중흥S-클래스 프라디움", "세종", indexed=False),
        _c("121", "가락마을7단지 중흥S-클래스 프라디움", "세종", indexed=False),
        _c("700", "대전 센터파크 자이", "대전"),
    ]
)


@pytest.mark.parametrize(
    "question",
    [
        "부산 L6 분양가 얼마예요?",  # 블록 표기만 있고 질문 지역(부산)에 L6 공고가 없다
        "경기 L11블록 당첨자 발표일",
        "화성 동탄 L6블록 분양가",  # '화성동탄'은 장소, L6는 세종 공고
    ],
)
def test_block_code_alone_in_another_region_is_not_resolved(question: str) -> None:
    ref = PLACES.resolve(question)
    assert ref.status is NoticeReferenceStatus.NONE
    assert ref.notice_ids == ()


def test_block_code_alone_in_the_same_region_is_resolved_by_block() -> None:
    ref = PLACES.resolve("세종 L6 분양가 얼마예요?")
    assert ref.notice_ids == ("570",)
    assert ref.matched_by == MATCHED_BY_BLOCK


def test_name_match_is_by_name_and_keeps_a_residence_region() -> None:
    ref = CATALOG.resolve("대전 사는데 번암리 리치빌 1차 넣을 수 있어요?")
    assert ref.status is NoticeReferenceStatus.NOT_INDEXED
    assert ref.matched_by == MATCHED_BY_NAME


def test_asked_block_missing_from_the_named_complex_is_not_ignored() -> None:
    # '대전 센터파크 자이'에는 블록 표기가 없다 → L6를 무시하고 그 공고로 정하지 않는다
    ref = PLACES.resolve("센터파크 자이 L6 분양가")
    assert ref.status is NoticeReferenceStatus.AMBIGUOUS
    assert ref.notice_ids == ()


@pytest.mark.parametrize(
    "question",
    [
        "남양주 왕숙 분양가 얼마예요?",  # 게시본에 남양주 왕숙 공고(575)가 있다
        "남양주왕숙 분양가",
        "고덕국제신도시 분양가",  # 장소 이름
        "에코델타 공고 분양가",  # 게시된 '에코델타시티 …' 공고가 있다
        "포레스트 분양가",  # 브랜드 꼬리말, 서로 다른 계열
        "퍼스트 분양가",
    ],
)
def test_places_and_brand_tails_are_not_said_to_be_missing(question: str) -> None:
    ref = PLACES.resolve(question)
    assert ref.status is not NoticeReferenceStatus.NOT_INDEXED, ref
    assert ref.notice_ids == ()


def test_numbered_members_of_one_complex_are_still_not_indexed() -> None:
    # 계열 열쇠의 단지 번호를 떼면 같은 이름 → 게시본에 없다고 말한다
    ref = PLACES.resolve("가락마을 6단지랑 7단지 중흥S클래스 프라디움 전매제한 같아요?")
    assert ref.status is NoticeReferenceStatus.NOT_INDEXED
    assert {c.notice_id for c in ref.candidates} <= {"120", "121"}


# --- 공고번호 -------------------------------------------------------------------------

IDS = NoticeCatalog(
    [
        _c("2026000570", SUJAIN.format(block="L6", n=16), "세종"),
        _c("2026000323", "세종 우미 린 센터파크(5-2생활권 S1블록, 글미마을 9단지)", "세종"),
        _c("2024000731", "세종 번암리 리치빌 1차", "세종", indexed=False),
    ]
)


@pytest.mark.parametrize(
    ("question", "notice_id"),
    [
        ("2026000570 공고 접수일 언제야", "2026000570"),
        ("공고번호 2026000323 계약일", "2026000323"),
        ("applyhome-2026000570 계약 장소", "2026000570"),
        ("부산 사는데 2026000570 넣을 수 있나요", "2026000570"),  # 번호는 지역 검사를 하지 않는다
    ],
)
def test_notice_id_in_the_question_resolves_that_notice(question: str, notice_id: str) -> None:
    ref = IDS.resolve(question)
    assert ref.status is NoticeReferenceStatus.RESOLVED
    assert ref.notice_ids == (notice_id,)
    assert ref.matched_by == MATCHED_BY_ID
    assert notice_id not in ref.search_text and "공고번호" not in ref.search_text


def test_notice_id_only_in_the_catalog_is_not_indexed() -> None:
    ref = IDS.resolve("2024000731 공고 분양가 얼마예요?")
    assert ref.status is NoticeReferenceStatus.NOT_INDEXED
    assert [c.notice_id for c in ref.candidates] == ["2024000731"]


@pytest.mark.parametrize(
    "question",
    ["2019000001 공고 분양가", "계좌 12026000570 맞나요", "전화 010-2026-000570"],
)
def test_unknown_or_partial_numbers_are_not_notice_ids(question: str) -> None:
    assert IDS.resolve(question).status is NoticeReferenceStatus.NONE


# --- 지역 공고 목록 (넓은 질문) ---------------------------------------------------------------


def test_list_published_is_newest_first_by_region_and_skips_unindexed() -> None:
    catalog = NoticeCatalog(
        [
            NoticeCandidate("100", "세종 옛 단지", "세종", date(2026, 3, 1), True),
            NoticeCandidate("300", "세종 새 단지", "세종", date(2026, 11, 1), True),
            NoticeCandidate("200", "세종 같은 날 단지", "세종", date(2026, 11, 1), True),
            NoticeCandidate("400", "세종 목록에만", "세종", date(2026, 12, 1), False),
            NoticeCandidate("500", "대전 단지", "대전", date(2026, 12, 2), True),
        ]
    )
    shown, total = catalog.list_published("세종", 2)
    assert [c.notice_id for c in shown] == ["200", "300"] and total == 3
    everywhere, all_total = catalog.list_published(None)
    assert everywhere[0].notice_id == "500" and all_total == 4
    assert catalog.list_published("제주") == ((), 0)


def test_name_hint_marks_unresolved_questions_that_named_a_complex() -> None:
    # q064: 이름 조각('에코델타시티')이 맞았지만 공고를 정하지 못했다 → 목록 질문으로 보지 않는다
    assert PLACES.resolve("부산 에코델타시티 공공분양 청약 일정 알려줘").name_hint
    for question in ("요즘 세종에서 분양하는 아파트 뭐 있어?", "세종 청약 일정 알려줘"):
        ref = CATALOG.resolve(question)
        assert ref.status is NoticeReferenceStatus.NONE and not ref.name_hint
