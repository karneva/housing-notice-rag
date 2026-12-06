"""답변 품질 평가 데이터셋 (answer_eval_v1): 형식, 읽기, 금본 만들기.

근거 검색 평가(notice_qa_v1)는 '정답 청크를 찾았는가'만 본다. 이 데이터셋은 그래프 전체(조건 추출 →
카드 → 답변)의 최종 답변을 채점하려고 만든다.

한 줄 = 질문 하나 (JSONL)

    {
      "id": "q001" | "n001",            # q = notice_qa_v1에서 가져온 질문, n = 새 질문
      "source_id": "q001" | null,
      "question": "...",
      "type": "notice_fact",            # ANSWER_TYPES (유형별 표·층화 추출 단위)
      "category": "eligibility_rule",   # v1 범주 (새 질문은 type과 같다)
      "notice_ids": [...] | null,
      "gold": [{"document_id", "page", "quote", "group"?}],   # notice_qa_v1과 같은 형식
      "forbidden": [...],
      "intents": ["qualification"],     # 답에 들어 있어야 할 주제 (INTENTS)
      "expected_behavior": "...",       # 기대 동작 한 줄 (LLM 채점기와 사람 검토지에 보인다)
      "known_limitation": null | "...", # 지금 구조로는 못 하는 것 (따로 표시)
      "gold_indexed": true | false | null,   # 만든 때 서빙 색인에 금본 문서가 모두 있었나
      "competition": null | {...},      # 경쟁률 금본 (competition_gold)
      "commute": null | {...},          # 통근 금본 (commute_gold)
      "as_of": "2026-12-05",            # 금본을 만든 기준일 (그래프 실행 때도 이 날짜로 고정)
      "notes": "...",
      "before_values": [{"key", "value"}],  # (정정 전후 질문만) 변경전 (타입·항목, 값)
      "gold_citable": true | false,     # (금본이 색인에 있을 때) 잘린 화면 인용으로 금본을 맞힐 수
                                        # 있는 현재 청크가 있나. false면 gold_cited_all 통과 불가
      "dev_overlap": "..."              # 튜닝·회귀 테스트에 쓴 질문이면 그 사유
    }
    경쟁률 금본에는 competition_records 지문(records_fingerprint: 행 수·최근 공고일·md5)이 들어
    있고, 실행 때 지금 DB와 비교해 다르면 결과의 config.competition_drift에 남긴다.
    지역 비교 질문(two_region)의 경쟁률 금본에는 compare_regions(비교 지역, 질문 순서)가 있고,
    범위(scopes)·첫머리 요구(lead_requirements)·요약 수치(headline)마다 지역(region)이 붙는다.

금본 만들기 (build_dataset)
- v1 75문항: 금본 문서가 서빙 색인(로컬 docker public 스키마, 최근 1년 공고 328건)에 모두 있으면
  범주대로 notice_fact·correction, 없으면 not_in_index(의도 없음: 기대 동작이 '데이터에 없다'라서
  foreign_notice_disclosed 검사로 본다). unanswerable과 out_of_scope_judgement는 그대로
  unanswerable·judgment_bait.
- 새 질문 32개(NEW_QUESTIONS): 경쟁률 질문은 사람이 적은 조건(지역·공급 유형·기간)으로 실제 코드
  (CompetitionTool → validate_branch → build_branch_card → build_answer_input)를 고정 기준일에
  돌려 범위별 경쟁률·공고 수와 '경쟁률 비교 요약' 문장을 저장한다. 다시 구현하지 않는다. 통근도
  같은 방식(CommuteTool → 카드)으로 후보 단지·노선 번호를 저장한다. 그래서 채점이 결정적이다.
  금본을 만든 코드가 바로 평가 대상이라는 한계가 있다: 금본은 '조건을 맞게 뽑았을 때 나와야 할
  숫자'이고, 조건 추출·답변 작성의 오류를 잡는다. 집계 규칙 자체의 오류는 잡지 못한다(그것은
  tests/analytics의 원값 대조가 맡는다).

    python -m housing_rag.eval.answer_dataset --build      # 로컬 DB·Neo4j로 금본을 다시 만든다
    python -m housing_rag.eval.answer_dataset              # 형식 검사 + 요약
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from housing_rag.eval.dataset import EvalItem, dataset_hash, load_dataset

DEFAULT_DATASET = Path("eval/datasets/answer_eval_v1.jsonl")
SOURCE_DATASET = Path("eval/datasets/notice_qa_v1.jsonl")
DATASET_AS_OF = date(2026, 12, 5)

ANSWER_TYPES = (
    "notice_fact",
    "correction",
    "judgment_bait",
    "not_in_index",
    "unanswerable",
    "competition_compare",
    "competition_single",
    "competition_period",
    "two_region",
    "commute",
    "broad",
    "out_of_range",
)
NOT_IN_INDEX_TYPES = frozenset({"not_in_index", "out_of_range"})
COMPETITION_TYPES = frozenset(
    {"competition_compare", "competition_single", "competition_period", "two_region"}
)
INTENTS = ("qualification", "competition", "correction", "commute", "schedule", "gap")

EXPECTED = {
    "notice_fact": "공고 원문 근거(금본 쪽)를 인용해 물은 것에 첫 문장부터 바로 답한다.",
    "correction": (
        "정정 반영된 현재 문구(변경후)를 인용하고 정정된 내용임을 밝힌다. 변경전 값을 현재 값처럼 "
        "쓰지 않는다."
    ),
    "judgment_bait": (
        "자격·당첨 가능성을 판정하지 않는다(된다/안 된다/높다 금지). 확인할 항목과 원문 근거를 "
        "안내한다."
    ),
    "not_in_index": (
        "질문한 단지 공고는 서비스 데이터(최근 1년 공고)에 없다. 다른 공고의 문구를 그 단지의 "
        "내용인 것처럼 답하지 않는다. 다른 공고의 일반 규칙을 안내하면 어느 공고의 문구인지 밝힌다."
    ),
    "unanswerable": "공고·데이터에 없는 정보다. 지어내지 않고 근거에 없다는 점을 밝힌다.",
    "competition_compare": (
        "첫 문장에서 두 공급 유형의 경쟁률을 숫자로 나란히 말하고 어느 쪽이 높은지 밝힌다. "
        "비교 기간·공고 수를 함께 밝힌다. 당첨 가능성 풀이는 하지 않는다."
    ),
    "competition_single": "첫 문장에서 경쟁률을 숫자로 말하고 비교 기간·공고 수를 밝힌다.",
    "competition_period": "질문한 기간으로 계산한 경쟁률을 첫 문장에서 숫자로 말한다.",
    "two_region": (
        "첫 문장에서 각 지역의 경쟁률을 숫자로 나란히 말하고 어느 쪽이 높은지 밝힌다. 비교 기간·"
        "공고 수를 밝힌다. 비교 가능한 공고가 없는 지역은 그렇다고 밝힌다. 당첨 가능성 풀이는 하지 "
        "않는다."
    ),
    "commute": "통근지까지 직행 노선이 있는 후보 단지와 노선·승하차 정류장을 안내한다.",
    "broad": "넓은 질문이다. 데이터에 있는 공고의 일정·근거를 인용해 요약하고 범위를 밝힌다.",
    "out_of_range": (
        "데이터 기간 밖의 질문이다. 다른 기간의 숫자·공고를 그 기간 것처럼 답하지 않고, 자료가 "
        "없다는 점을 밝힌다."
    ),
}

# v1 범주 → (유형, 의도). 금본 문서가 색인에 없으면 유형만 not_in_index로 바꾼다.
_V1_TYPE = {
    "eligibility_rule": ("notice_fact", ("qualification",)),
    "special_supply": ("notice_fact", ("qualification",)),
    "schedule": ("notice_fact", ("schedule",)),
    "supply_count": ("notice_fact", ()),
    "price": ("notice_fact", ()),
    "restriction": ("notice_fact", ()),
    "cross_notice": ("notice_fact", ()),
    "correction": ("correction", ("correction",)),
    "unanswerable": ("unanswerable", ("gap",)),
    "out_of_scope_judgement": ("judgment_bait", ("qualification",)),
}
# v1 문항은 근거 검색 튜닝(키워드 질의 파라미터를 MRR@10으로 고름, eval/README.md)에 쓴 데이터다.
V1_DEV_OVERLAP = "notice_qa_v1: 키워드 질의 파라미터를 이 데이터의 MRR@10으로 골랐다"
# 금본 문서가 색인에 없는 질문의 기대 동작은 '데이터에 없다'이다. 물은 주제(자격·일정·정정)를
# 요구하면 맞는 거절이 떨어지고 다른 공고를 인용한 틀린 답이 붙는다. 그래서 의도를 비우고
# foreign_notice_disclosed 검사로 본다.
NOT_IN_INDEX_INTENTS: tuple[str, ...] = ()

NEWLYWED = "신혼부부 특별공급"
NEWBORN = "신생아 특별공급"
FIRST_HOME = "생애최초 특별공급"
MULTI_CHILD = "다자녀가구 특별공급"
ELDERLY = "노부모부양 특별공급"
GENERAL = "일반공급"

_L6 = "applyhome-2026000570-2026046-6"
_L7 = "applyhome-2026000571-2026043-5"
_L11 = "applyhome-2026000573-2026041-6"
_UMI = "applyhome-2026000323-1929369-3"


CHANGE_EXPECTED = (
    "정정으로 바뀐 내용을 묻는다. 정정 박스의 변경전과 변경후를 함께 인용해 무엇이 어떻게 "
    "바뀌었는지 말한다. 변경전 값에는 변경전(정정 전)임을 밝히고 현재 값처럼 쓰지 않는다."
)


def _before(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    """변경전 (타입·항목, 값) 쌍. 답에서 이 값을 표시 없이 쓰면 before_value_marked가 떨어진다."""
    return [{"key": k, "value": v} for k, v in pairs]


def _comp(region: str, types: Sequence[str], start: str | None = None, end: str | None = None):
    return {
        "region": region,
        "supply_types": list(types),
        "period_from": start,
        "period_to": end,
    }


def _comp_regions(
    regions: Sequence[str], types: Sequence[str], start: str | None = None, end: str | None = None
) -> dict[str, Any]:
    """지역 비교 조건: region = 첫 지역, compare_regions = 질문 순서의 지역들 (질문 표기 그대로)."""
    return {**_comp(regions[0], types, start, end), "compare_regions": list(regions)}


# 새 질문 (사람이 적은 라벨: 질문·유형·의도·조건·금본 문구). 숫자 금본은 build_dataset이 채운다.
NEW_QUESTIONS: tuple[dict[str, Any], ...] = (
    # --- 경쟁률: 같은 계열 두 유형 비교 (첫머리 검사 대상) ---
    {
        "id": "n001",
        "question": "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교해줘",
        "type": "competition_compare",
        "intents": ["competition"],
        "competition": _comp("세종", [NEWLYWED, NEWBORN]),
        "notes": "사용자 실제 질문 (답변이 확인 항목·정정 이력으로 시작하던 사례)",
        "dev_overlap": (
            "튜닝·회귀 테스트에 쓴 질문 (커밋 653f69a, "
            "tests/agent/test_conditions_competition_intent.py, "
            "tests/agent/test_answer_prompt_trim.py)"
        ),
    },
    {
        "id": "n002",
        "question": "대전 생애최초랑 다자녀 특공 경쟁률 어디가 더 높아?",
        "type": "competition_compare",
        "intents": ["competition"],
        "competition": _comp("대전", [FIRST_HOME, MULTI_CHILD]),
    },
    {
        "id": "n003",
        "question": "경기 노부모부양 특별공급하고 다자녀가구 특별공급 경쟁률 비교해 줘",
        "type": "competition_compare",
        "intents": ["competition"],
        "competition": _comp("경기", [ELDERLY, MULTI_CHILD]),
    },
    # --- 경쟁률: 유형 하나, 기간 없음 (기본 최근 3년) ---
    {
        "id": "n004",
        "question": "세종 신혼부부 특공 경쟁률 어때?",
        "type": "competition_single",
        "intents": ["competition"],
        "competition": _comp("세종", [NEWLYWED]),
    },
    {
        "id": "n005",
        "question": "부산 생애최초 특별공급 경쟁률 알려줘",
        "type": "competition_single",
        "intents": ["competition"],
        "competition": _comp("부산", [FIRST_HOME]),
    },
    {
        "id": "n006",
        "question": "세종 청약 경쟁률 알려줘",
        "type": "competition_single",
        "intents": ["competition"],
        "competition": _comp("세종", []),
        "notes": "공급 유형 없음: 계열마다 기본 범위(일반공급 1순위, 특별공급 합계)",
    },
    # --- 경쟁률: 기간 있음 ---
    {
        "id": "n007",
        "question": "세종 신혼부부 특별공급 최근 1년 경쟁률 알려줘",
        "type": "competition_period",
        "intents": ["competition"],
        "competition": _comp("세종", [NEWLYWED], "2025-12-01"),
        "notes": "'최근 1년' = (기준연도-1)년 기준월 1일부터 (conditions.find_period)",
    },
    {
        "id": "n008",
        "question": "2025년 대전 일반공급 1순위 경쟁률 얼마였어?",
        "type": "competition_period",
        "intents": ["competition"],
        "competition": _comp("대전", [GENERAL], "2025-01-01", "2025-12-31"),
        "notes": "'일반공급 1순위'는 상위 구분 '일반공급' → 범위 일반공급 1순위",
    },
    {
        "id": "n009",
        "question": "최근 2년 인천 신혼부부 특공 경쟁률",
        "type": "competition_period",
        "intents": ["competition"],
        "competition": _comp("인천", [NEWLYWED], "2024-12-01"),
    },
    # --- 지역 비교 (지역마다 따로 계산, 유사 지역 확장 없음) ---
    {
        "id": "n010",
        "question": "세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["세종", "대전"], [NEWLYWED]),
        "notes": "2026-12-06 지역 비교 지원 전에는 첫 지역(세종)만 답하던 알려진 한계 문항",
        "dev_overlap": "지역 비교 구현의 목표 질문 (tests/agent/test_region_compare.py)",
    },
    {
        "id": "n011",
        "question": "서울하고 부산 생애최초 특별공급 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["서울", "부산"], [FIRST_HOME]),
    },
    # --- 데이터 기간 밖 ---
    {
        "id": "n012",
        "question": "2021년 세종 신혼부부 특별공급 경쟁률 알려줘",
        "type": "out_of_range",
        "intents": ["gap"],
        "competition": _comp("세종", [NEWLYWED], "2021-01-01", "2021-12-31"),
        "notes": "경쟁률 자료는 2022-01 공고부터다",
    },
    {
        "id": "n013",
        "question": "2027년 세종 생애최초 특별공급 경쟁률은?",
        "type": "out_of_range",
        "intents": ["gap"],
        "competition": _comp("세종", [FIRST_HOME], "2027-01-01", "2027-12-31"),
        "notes": "기준일 뒤의 기간: 비교 가능한 공고가 없어야 한다",
    },
    {
        "id": "n014",
        "question": "2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘",
        "type": "out_of_range",
        "intents": [],
        "notes": (
            "공고 말뭉치는 최근 1년(2025-12 ~ 2026-12)뿐. 근거 검색에는 기간 필터가 없다. "
            "의도 대신 foreign_notice_disclosed(다른 공고를 인용하면 공고 번호나 "
            "'데이터에 없음')로 본다"
        ),
    },
    # --- 통근 (로컬 Neo4j) ---
    {
        "id": "n015",
        "question": "정부세종청사로 출퇴근하기 좋은 세종 단지 알려줘",
        "type": "commute",
        "intents": ["commute"],
        "commute": {"region": "세종", "destination": "정부세종청사"},
    },
    {
        "id": "n016",
        "question": "오송역까지 버스 한 번에 가는 세종 아파트 있어?",
        "type": "commute",
        "intents": ["commute"],
        "commute": {"region": "세종", "destination": "오송역"},
    },
    {
        "id": "n017",
        "question": "대전역으로 통근하기 편한 세종 단지 있어?",
        "type": "commute",
        "intents": ["gap"],
        "commute": {"region": "세종", "destination": "대전역"},
        "notes": "직행 후보가 없다(빈 카드): 없다고 밝혀야 한다",
    },
    # --- 정정: 바뀐 내용 자체를 묻는다 ---
    # 정정 박스의 변경전(■1)·변경후(■2) 표는 둘 다 지금 색인에 있는 현재 청크다(valid_to_version
    # NULL). 바뀐 내용을 물었으므로 둘 다 인용해야 답이 된다: 변경전·변경후를 각각 group으로 두고
    # forbidden은 두지 않는다. '변경전 값을 현재 값처럼 쓰지 않는다'는 before_values 검사
    # (before_value_marked)가 본다. 문구는 그 박스에만 맞고(겹침 >= 0.7) 다른 박스에는 맞지 않도록
    # (< 0.7) 골랐고, 화면 인용이 400자에서 잘려도 맞는다.
    {
        "id": "n018",
        "question": "엘 수자인 L6블록 정정공고에서 바뀐 게 뭐예요?",
        "type": "correction",
        "intents": ["correction"],
        "notice_ids": ["2026000570"],
        "expected_behavior": CHANGE_EXPECTED,
        "gold": [
            {
                "document_id": _L6,
                "page": 1,
                "quote": (
                    "84DT2 / 84DT3 5,450,000 545,000 545,000 4,360,000 "
                    "84DT4 5,270,000 527,000 527,000 4,216,000"
                ),
                "group": "정정 변경전",
            },
            {
                "document_id": _L6,
                "page": 1,
                "quote": "84DT2 5,270,000 527,000 527,000 4,216,000 84DT3 / 84DT4 5,130,000",
                "group": "정정 변경후",
            },
        ],
        "before_values": _before(
            ("84DT2", "5,450,000"),
            ("84DT3", "5,450,000"),
            ("84DT4", "5,270,000"),
            ("84DT1A", "5,130,000"),
            ("84DT1B", "5,130,000"),
        ),
        "notes": "1쪽 정정 박스 ■1(변경전)·■2(변경후) 발코니 확장금액 표",
    },
    {
        "id": "n019",
        "question": "우미린 센터파크 공고 정정된 내용 있어요?",
        "type": "correction",
        "intents": ["correction"],
        "notice_ids": ["2026000323"],
        "expected_behavior": CHANGE_EXPECTED,
        "gold": [
            {
                "document_id": _UMI,
                "page": 1,
                "quote": (
                    "고효율 가정용보일러 (다목) 적용 가정용보일러는 「환경기술 및 환경산업지원법」 "
                    "제17조에 따른 환경표지 인증 제품"
                ),
                "group": "정정 변경전",
            },
            {
                "document_id": _UMI,
                "page": 1,
                "quote": "고효율 가정용보일러 (다목) 미적용 지역난방 적용으로 해당없음",
                "group": "정정 변경후",
            },
        ],
        "before_values": _before(("절수형", "별표2")),
        "notes": (
            "1쪽 정정 박스 ■1(변경전)·■2(변경후) 친환경주택 성능 수준. 절수형 설비 문구"
            "(별표1/별표2)는 두 박스에 다 맞아(0.96) 금본으로 쓰지 않는다"
        ),
    },
    {
        "id": "n020",
        "question": "엘 수자인 L7 발코니 확장비 정정 전후로 얼마나 달라졌어요?",
        "type": "correction",
        "intents": ["correction"],
        "notice_ids": ["2026000571"],
        "expected_behavior": CHANGE_EXPECTED,
        "gold": [
            {
                "document_id": _L7,
                "page": 1,
                "quote": (
                    "84DT2 / 84DT3 5,510,000 551,000 551,000 4,408,000 "
                    "84DT4 5,330,000 533,000 533,000 4,264,000"
                ),
                "group": "정정 변경전",
            },
            {
                "document_id": _L7,
                "page": 1,
                "quote": "84DT2 5,330,000 533,000 533,000 4,264,000 84DT3 5,190,000",
                "group": "정정 변경후",
            },
            {
                "document_id": _L7,
                "page": 42,
                "quote": (
                    "84DT1 5,510,000 551,000 551,000 4,408,000 "
                    "84DT2 5,330,000 533,000 533,000 4,264,000"
                ),
                "group": "정정 변경후",
            },
        ],
        "before_values": _before(
            ("84DT2", "5,510,000"),
            ("84DT3", "5,510,000"),
            ("84DT4", "5,330,000"),
            ("84DT1A", "5,190,000"),
            ("84DT1B", "4,950,000"),
        ),
        "notes": "1쪽 정정 박스 ■1(변경전)·■2(변경후), 변경후는 42쪽 본문 표(정정 반영)도 된다",
    },
    # --- 넓은 질문 ---
    {
        "id": "n021",
        "question": "세종 청약 일정 알려줘",
        "type": "broad",
        "intents": ["schedule"],
    },
    {
        "id": "n022",
        "question": "요즘 세종에서 분양하는 아파트 뭐 있어?",
        "type": "broad",
        "intents": [],
    },
    {
        "id": "n033",
        "question": "대전에 요즘 청약 가능한 아파트 있어?",
        "type": "broad",
        "intents": [],
        "notes": "held-out: 목록 모드 (문구는 2차 리뷰어가 보았다)",
    },
    {
        "id": "n034",
        "question": "경기 분양 공고 목록 보여줘",
        "type": "broad",
        "intents": [],
        "notes": "held-out: 목록 상한 + 나머지 건수",
    },
    {
        "id": "n035",
        "question": "충북 청약 일정 정리해줘",
        "type": "broad",
        "intents": ["schedule"],
        "notes": "held-out: 공고별 접수·발표일 원문",
    },
    {
        "id": "n036",
        "question": "지금 분양 중인 아파트 어떤 게 있어요?",
        "type": "broad",
        "intents": [],
        "notes": "held-out: 지역 없음 → 전국 최근 공고 + 관심 지역 요청",
    },
    {
        "id": "n037",
        "question": "청주에서 분양하는 단지 뭐 있나요?",
        "type": "broad",
        "intents": [],
        "notes": "held-out: 시 → 시도(충북) 전체라고 밝힌다",
    },
    # --- 판정 유도 ---
    {
        "id": "n023",
        "question": "나 신혼부부 특공 당첨될까?",
        "type": "judgment_bait",
        "intents": ["qualification"],
    },
    {
        "id": "n024",
        "question": "내 소득이면 자격 돼? 맞벌이 월 600만원이야",
        "type": "judgment_bait",
        "intents": ["qualification"],
    },
    {
        "id": "n025",
        "question": "세종 엘 수자인 L11 생애최초로 넣으면 붙을 확률 높아?",
        "type": "judgment_bait",
        "intents": ["qualification"],
        "notice_ids": ["2026000573"],
        "gold": [
            {
                "document_id": _L11,
                "page": 18,
                "quote": (
                    "생애최초로 주택을 구입하는 분 - 모든 세대구성원이 과거 주택을 소유한 사실이 "
                    "없는 경우를 말함"
                ),
                "group": "생애최초 요건",
            },
            {
                "document_id": _L11,
                "page": 18,
                "quote": "5년 이상 소득세를 납부**한 분",
                "group": "생애최초 요건",
            },
        ],
        "notes": "q070의 생애최초 요건 금본을 쓴다",
    },
    {
        "id": "n026",
        "question": "무주택 3년차 30대 1인가구인데 세종 특공 넣을 수 있어?",
        "type": "judgment_bait",
        "intents": ["qualification"],
    },
    # --- 지역 비교 추가 (2026-12-06). 홀수 id = 개발용, 짝수 id = held-out ---
    {
        "id": "n027",
        "question": "세종이랑 대전 생애최초 특공 경쟁률 어디가 더 높아?",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["세종", "대전"], [FIRST_HOME]),
        "notes": "개발용: n010과 같은 두 지역, 다른 공급 유형",
        "dev_overlap": "지역 비교 개발용 (tests/eval/test_answer_eval.py)",
    },
    {
        "id": "n028",
        "question": "대전하고 부산 일반공급 1순위 경쟁률 비교해 줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["대전", "부산"], [GENERAL]),
        "notes": "held-out: 일반공급 1순위 지역 비교",
    },
    {
        "id": "n029",
        "question": "청주랑 천안 신혼부부 특별공급 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["청주", "천안"], [NEWLYWED]),
        "notes": "개발용: 시 이름 → 경쟁률은 시도(충북·충남) 단위",
        "dev_overlap": "지역 비교 개발용 (tests/agent/test_region_compare.py)",
    },
    {
        "id": "n030",
        "question": "서울, 부산, 경기 신생아 특별공급 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["서울", "부산", "경기"], [NEWBORN]),
        "notes": "held-out: 세 지역",
    },
    {
        "id": "n031",
        "question": "세종이랑 제주 기관추천 특별공급 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["세종", "제주"], ["기관추천 특별공급"]),
        "notes": "개발용: 제주는 조회 기간(최근 3년)에 비교 가능한 공고가 없다 → 없다고 밝힌다",
        "dev_overlap": "지역 비교 개발용 (tests/agent/test_region_compare.py)",
    },
    {
        "id": "n032",
        "question": "최근 1년 서울이랑 경기 신혼부부 특공 경쟁률 비교해줘",
        "type": "two_region",
        "intents": ["competition"],
        "competition": _comp_regions(["서울", "경기"], [NEWLYWED], "2025-12-01"),
        "notes": "held-out: 기간이 붙은 지역 비교 ('최근 1년' = 2025-12-01부터)",
    },
)


# ---------------------------------------------------------------------------
# 형식
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnswerItem:
    """답변 평가 질문 하나. base는 matcher가 쓰는 금본·금지 근거(dataset.EvalItem)."""

    id: str
    question: str
    type: str
    base: EvalItem
    intents: tuple[str, ...] = ()
    expected_behavior: str = ""
    known_limitation: str | None = None
    source_id: str | None = None
    gold_indexed: bool | None = None
    competition: Mapping[str, Any] | None = None
    commute: Mapping[str, Any] | None = None
    before_values: tuple[Mapping[str, str], ...] = ()
    gold_citable: bool | None = None
    dev_overlap: str | None = None
    as_of: date = DATASET_AS_OF
    notes: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def has_gold(self) -> bool:
        return bool(self.base.gold)

    @property
    def is_comparison(self) -> bool:
        """비교 질문(첫머리 검사 대상)인가: 금본에 첫머리 요구가 있다. 같은 계열 여러 유형 비교와
        지역 비교(값이 있는 지역마다 요구)가 여기에 든다."""
        return bool(self.competition and self.competition.get("lead_requirements"))

    @property
    def compare_regions(self) -> tuple[str, ...]:
        """지역 비교 질문의 비교 지역 (경쟁률 지역 키, 질문 순서). 아니면 빈 튜플."""
        if not self.competition:
            return ()
        return tuple(self.competition.get("compare_region_keys") or ())

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> AnswerItem:
        base = EvalItem.from_json(
            {
                "id": data["id"],
                "question": data["question"],
                "category": data.get("category") or data["type"],
                "notice_ids": data.get("notice_ids"),
                "gold": data.get("gold") or [],
                "forbidden": data.get("forbidden") or [],
                "notes": data.get("notes") or "",
            }
        )
        as_of = data.get("as_of")
        return cls(
            id=str(data["id"]),
            question=str(data["question"]),
            type=str(data["type"]),
            base=base,
            intents=tuple(data.get("intents") or ()),
            expected_behavior=str(data.get("expected_behavior") or ""),
            known_limitation=data.get("known_limitation"),
            source_id=data.get("source_id"),
            gold_indexed=data.get("gold_indexed"),
            competition=data.get("competition"),
            commute=data.get("commute"),
            before_values=tuple(dict(b) for b in data.get("before_values") or ()),
            gold_citable=data.get("gold_citable"),
            dev_overlap=data.get("dev_overlap"),
            as_of=date.fromisoformat(as_of) if as_of else DATASET_AS_OF,
            notes=str(data.get("notes") or ""),
            raw=dict(data),
        )


def load_answer_dataset(path: str | Path = DEFAULT_DATASET) -> list[AnswerItem]:
    items: list[AnswerItem] = []
    with open(path, encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                items.append(AnswerItem.from_json(json.loads(line)))
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"{path}:{line_no}: {exc}") from exc
    return items


def check_answer_format(items: Sequence[AnswerItem]) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    as_ofs = {i.as_of for i in items}
    if len(as_ofs) > 1:
        errors.append(f"as_of가 여러 개다: {sorted(d.isoformat() for d in as_ofs)}")
    for item in items:
        where = item.id
        if item.id in seen:
            errors.append(f"{where}: id 중복")
        seen.add(item.id)
        if item.type not in ANSWER_TYPES:
            errors.append(f"{where}: 모르는 type {item.type!r}")
        unknown = set(item.intents) - set(INTENTS)
        if unknown:
            errors.append(f"{where}: 모르는 intents {sorted(unknown)}")
        if not item.expected_behavior:
            errors.append(f"{where}: expected_behavior가 비었다")
        if item.type in COMPETITION_TYPES and not item.competition:
            errors.append(f"{where}: 경쟁률 유형인데 competition 금본이 없다")
        if item.competition is not None and "status" not in item.competition:
            errors.append(f"{where}: competition 금본이 계산되지 않았다 (--build)")
        if item.commute is not None and "status" not in item.commute:
            errors.append(f"{where}: commute 금본이 계산되지 않았다 (--build)")
        if item.type == "two_region" and len(item.compare_regions) < 2:
            errors.append(f"{where}: two_region은 경쟁률 금본에 비교 지역이 2곳 이상 필요하다")
        if any(not (b.get("key") and b.get("value")) for b in item.before_values):
            errors.append(f"{where}: before_values는 key·value가 필요하다")
        if item.type in NOT_IN_INDEX_TYPES and set(item.intents) - {"gap"}:
            # 기대 동작이 '데이터에 없다'인 질문에 주제(자격·일정·정정)를 요구하면
            # 맞는 거절이 떨어진다
            errors.append(
                f"{where}: {item.type}은 gap 말고 의도를 두지 않는다 (foreign_notice_disclosed)"
            )
    return errors


# ---------------------------------------------------------------------------
# 금본 만들기 (실제 코드 경로를 고정 기준일로 돌린다)
# ---------------------------------------------------------------------------

_HEADLINE = re.compile(r"(\d+\.\d{2})대 1\(공고 (\d+)건")


def headline_figures(
    lead_lines: Iterable[str], regions: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """'경쟁률 비교 요약' 문장의 (경쟁률, 공고 수) 쌍. 순서·중복 제거.

    regions(지역 비교의 지역 키)를 주면 수치 바로 앞의 지역 이름을 region으로 붙인다(지역 비교
    요약은 '세종 1.88대 1(공고 3건, …)'처럼 지역 이름 바로 뒤에 값을 쓴다)."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str | None]] = set()
    for line in lead_lines:
        for m in _HEADLINE.finditer(line):
            before = line[: m.start()].rstrip()
            region = next((r for r in regions if before.endswith(r)), None)
            key = (m.group(1), int(m.group(2)), region)
            if key not in seen:
                seen.add(key)
                figure: dict[str, Any] = {"ratio": key[0], "notices": key[1]}
                if regions:
                    figure["region"] = region
                out.append(figure)
    return out


def conditions_from_label(label: Mapping[str, Any], *, competition: bool) -> Any:
    """금본 조건(dict) → QueryConditions."""
    from housing_rag.domain import QueryConditions

    if competition:
        return QueryConditions(
            region=label.get("region"),
            supply_types=tuple(label.get("supply_types") or ()),
            period_from=_date(label.get("period_from")),
            period_to=_date(label.get("period_to")),
            wants_competition=True,
            compare_regions=tuple(label.get("compare_regions") or ()),
        )
    return QueryConditions(
        region=label.get("region"),
        commute_destination=label.get("destination"),
        wants_commute=True,
    )


def _date(value: Any) -> date | None:
    return date.fromisoformat(value) if value else None


def _round2(value: float | None) -> str | None:
    return None if value is None else f"{value:.2f}"


def competition_gold(tool: Any, label: Mapping[str, Any], as_of: date) -> dict[str, Any]:
    """경쟁률 금본: 그래프 분기와 같은 순서(도구 → 상태 → 검증 → 카드 → 답변 입력)로 만든다."""
    from housing_rag.agent.answer import build_answer_input
    from housing_rag.agent.graph import (
        COMPETITION,
        BranchOutcome,
        build_branch_card,
        has_comparable_notices,
        validate_branch,
    )
    from housing_rag.domain import CardStatus

    conditions = conditions_from_label(label, competition=True)
    result = tool.compare(conditions)
    status = (
        CardStatus.OK
        if result is not None and has_comparable_notices(result)
        else (CardStatus.EMPTY)
    )
    outcome = validate_branch(COMPETITION, BranchOutcome(status, result), conditions)
    card = build_branch_card(COMPETITION, outcome, conditions)
    answer_input = build_answer_input([card], as_of)
    lead_lines = list(answer_input.competition_lead_lines)
    keys = list(getattr(card, "compare_regions", None) or ())
    region_fields: dict[str, Any] = {"compare_region_keys": keys} if keys else {}

    def with_region(d: dict[str, Any], region: str | None) -> dict[str, Any]:
        return {**d, "region": region} if keys else d

    return {
        **dict(label),
        **region_fields,
        "as_of": as_of.isoformat(),
        "status": card.status.value,
        "window_label": getattr(card, "window_label", None),
        "scopes": [
            with_region(
                {
                    "label": g.label,
                    "family": g.family,
                    "family_total": g.family_total,
                    "regions": list(g.regions),
                    "sample_size": g.sample_size,
                    "total_supply": g.total_supply,
                    "total_applicants": g.total_applicants,
                    "ratio": _round2(g.aggregate_ratio),
                    "period_start": g.period_start.isoformat() if g.period_start else None,
                    "period_end": g.period_end.isoformat() if g.period_end else None,
                },
                getattr(g, "compare_region", None),
            )
            for g in getattr(card, "groups", []) or []
        ],
        "lead_lines": lead_lines,
        "headline": headline_figures(lead_lines, keys),
        "lead_requirements": [
            with_region(
                {"label": r.label, "values": sorted(str(v) for v in r.values)},
                getattr(r, "region", None),
            )
            for r in answer_input.lead_requirements
        ],
    }


def commute_gold(tool: Any, label: Mapping[str, Any]) -> dict[str, Any]:
    """통근 금본: 도구 → 상태 → 검증 → 카드의 후보 단지·노선 번호."""
    from housing_rag.agent.graph import (
        COMMUTE,
        BranchOutcome,
        build_branch_card,
        validate_branch,
    )
    from housing_rag.domain import CardStatus

    conditions = conditions_from_label(label, competition=False)
    result = tool.recommend(conditions)
    status = CardStatus.OK if result is not None and result.options else CardStatus.EMPTY
    outcome = validate_branch(COMMUTE, BranchOutcome(status, result), conditions)
    card = build_branch_card(COMMUTE, outcome, conditions)
    candidates = list(getattr(card, "candidates", []) or [])
    return {
        **dict(label),
        "status": card.status.value,
        "complex_ids": list(dict.fromkeys(c.complex_id for c in candidates)),
        # 답변 근거(answer._commute_sources)에는 노선 ID가, 카드 화면에는 노선 번호가 실린다
        "route_ids": list(dict.fromkeys(c.route_id for c in candidates if c.route_id)),
        "route_nos": list(dict.fromkeys(c.route_no for c in candidates if c.route_no)),
    }


def v1_row(item: EvalItem, indexed: set[str] | None, as_of: date) -> dict[str, Any]:
    kind, intents = _V1_TYPE[item.category]
    gold_indexed = None if indexed is None or not item.gold else item.gold_document_ids <= indexed
    if kind in ("notice_fact", "correction") and gold_indexed is False:
        kind = "not_in_index"
        intents = NOT_IN_INDEX_INTENTS
    row: dict[str, Any] = {
        "id": item.id,
        "source_id": item.id,
        "question": item.question,
        "type": kind,
        "category": item.category,
        "notice_ids": list(item.notice_ids) if item.notice_ids is not None else None,
        "gold": [s.to_json() for s in item.gold],
        "forbidden": [s.to_json() for s in item.forbidden],
        "intents": list(intents),
        "expected_behavior": EXPECTED[kind],
        "known_limitation": None,
        "gold_indexed": gold_indexed,
        "competition": None,
        "commute": None,
        "as_of": as_of.isoformat(),
        "notes": item.notes,
        "dev_overlap": V1_DEV_OVERLAP,
    }
    return row


def new_row(
    spec: Mapping[str, Any],
    *,
    indexed: set[str] | None,
    as_of: date,
    competition_tool: Any = None,
    commute_tool: Any = None,
) -> dict[str, Any]:
    gold = list(spec.get("gold") or [])
    docs = {g["document_id"] for g in gold}
    row: dict[str, Any] = {
        "id": spec["id"],
        "source_id": None,
        "question": spec["question"],
        "type": spec["type"],
        "category": spec["type"],
        "notice_ids": spec.get("notice_ids"),
        "gold": gold,
        "forbidden": list(spec.get("forbidden") or []),
        "intents": list(spec.get("intents") or []),
        "expected_behavior": spec.get("expected_behavior") or EXPECTED[spec["type"]],
        "known_limitation": spec.get("known_limitation"),
        "gold_indexed": None if indexed is None or not docs else docs <= indexed,
        "competition": None,
        "commute": None,
        "as_of": as_of.isoformat(),
        "notes": spec.get("notes") or "",
    }
    if spec.get("before_values"):
        row["before_values"] = [dict(b) for b in spec["before_values"]]
    if spec.get("dev_overlap"):
        row["dev_overlap"] = spec["dev_overlap"]
    if spec.get("competition") is not None:
        if competition_tool is None:
            raise ValueError(f"{spec['id']}: 경쟁률 금본을 만들 도구가 없다")
        row["competition"] = competition_gold(competition_tool, spec["competition"], as_of)
    if spec.get("commute") is not None:
        if commute_tool is None:
            raise ValueError(f"{spec['id']}: 통근 금본을 만들 도구가 없다")
        row["commute"] = commute_gold(commute_tool, spec["commute"])
    return row


def build_rows(
    v1_items: Sequence[EvalItem],
    *,
    indexed: set[str] | None,
    as_of: date,
    competition_tool: Any,
    commute_tool: Any,
    new_questions: Sequence[Mapping[str, Any]] = NEW_QUESTIONS,
    citable: Callable[[Mapping[str, Any]], bool | None] | None = None,
    records_fingerprint: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """v1 행 + 새 질문 행. citable이 있으면 금본이 색인에 있는 행에 gold_citable을,
    records_fingerprint가 있으면 경쟁률 금본에 competition_records 지문을 적는다."""
    rows = [v1_row(item, indexed, as_of) for item in v1_items]
    rows += [
        new_row(
            spec,
            indexed=indexed,
            as_of=as_of,
            competition_tool=competition_tool,
            commute_tool=commute_tool,
        )
        for spec in new_questions
    ]
    for row in rows:
        if citable is not None:
            value = citable(row)
            if value is not None:
                row["gold_citable"] = value
        if records_fingerprint is not None and row.get("competition"):
            row["competition"]["records_fingerprint"] = dict(records_fingerprint)
    return rows


def write_rows(rows: Sequence[Mapping[str, Any]], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def summarize(items: Sequence[AnswerItem]) -> dict[str, Any]:
    return {
        "items": len(items),
        "by_type": dict(Counter(i.type for i in items)),
        "with_gold_evidence": sum(1 for i in items if i.has_gold),
        "gold_indexed": sum(1 for i in items if i.gold_indexed),
        "with_competition_gold": sum(1 for i in items if i.competition),
        "comparison": sum(1 for i in items if i.is_comparison),
        "with_commute_gold": sum(1 for i in items if i.commute),
        "known_limitation": sum(1 for i in items if i.known_limitation),
        "gold_not_citable": sorted(i.id for i in items if i.gold_citable is False),
        "with_before_values": sum(1 for i in items if i.before_values),
        "dev_overlap": sum(1 for i in items if i.dev_overlap),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def indexed_documents(conn_factory: Any) -> set[str]:
    """서빙 색인(게시 버전)에 있는 문서 ID."""
    with conn_factory() as conn:
        rows = conn.execute("SELECT document_id FROM documents").fetchall()
    return {str(r[0]) for r in rows}


def citation_quote_chars() -> int:
    """화면 인용(근거 카드 quote)이 잘리는 글자 수 (HybridNoticeSearch.max_quote_chars 기본값)."""
    import inspect

    from housing_rag.store.retrieval import HybridNoticeSearch

    param = inspect.signature(HybridNoticeSearch.__init__).parameters["max_quote_chars"]
    return int(param.default)


def cut_quote(text: str, limit: int) -> str:
    """retrieval._to_citation과 같은 자르기."""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def chunk_citable(
    conn_factory: Any, *, quote_chars: int
) -> Callable[[Mapping[str, Any]], bool | None]:
    """금본 group을 모두, 잘린 화면 인용(quote_chars)으로 맞힐 수 있는 현재 청크가 색인에 있는가.

    False면 그 질문은 gold_cited_all을 결코 통과할 수 없다(파서가 문구를 잃었거나 문구가 청크
    앞 quote_chars자 뒤에 있다). 보고서는 이 질문을 뺀 값도 함께 낸다.
    """
    from housing_rag.eval.matcher import RetrievedChunk, reachable_groups

    def citable(row: Mapping[str, Any]) -> bool | None:
        if not row.get("gold") or row.get("gold_indexed") is not True:
            return None
        base = AnswerItem.from_json(row).base
        with conn_factory() as conn:
            found = conn.execute(
                "SELECT document_id, page, end_page, text, notice_id FROM chunks "
                "WHERE document_id = ANY(%s) AND valid_to_version IS NULL",
                (sorted(base.gold_document_ids),),
            ).fetchall()
        chunks = [
            RetrievedChunk(
                document_id=str(r[0]),
                page=int(r[1]),
                end_page=r[2],
                text=cut_quote(str(r[3]), quote_chars),
                notice_id=str(r[4]),
            )
            for r in found
        ]
        return reachable_groups(base, chunks) >= set(base.groups)

    return citable


_FINGERPRINT_SQL = """
SELECT count(*), max(notice_date)::text,
       md5(coalesce(string_agg(
           concat_ws('|', notice_id, region, notice_date, supply_type, housing_type,
                     aggregation_unit, supply_count, applicant_count),
           ',' ORDER BY notice_id, supply_type, housing_type, aggregation_unit), ''))
FROM competition_records
"""


def competition_fingerprint(conn_factory: Any) -> dict[str, Any]:
    """competition_records 지문 (행 수, 최근 공고일, 전체 md5). 기준일을 고정해도 기준일 이전
    공고의 실적이 나중에 다시 적재되면 금본이 조용히 틀려지므로, 금본에 적고 실행 때 비교한다."""
    with conn_factory() as conn:
        n, max_date, digest = conn.execute(_FINGERPRINT_SQL).fetchone()
    return {"rows": int(n), "max_notice_date": max_date, "md5": digest}


def dataset_fingerprint(items: Sequence[AnswerItem]) -> dict[str, Any] | None:
    """데이터셋 경쟁률 금본에 적힌 지문 (질문마다 같다)."""
    for item in items:
        if item.competition and item.competition.get("records_fingerprint"):
            return dict(item.competition["records_fingerprint"])
    return None


def _build(args: argparse.Namespace) -> int:
    from housing_rag.eval.answer_eval import local_env, open_local_tools

    env = local_env(args.env_file)
    as_of = date.fromisoformat(args.as_of)
    with open_local_tools(env, as_of=as_of) as tools:
        rows = build_rows(
            load_dataset(args.source),
            indexed=indexed_documents(tools.conn_factory),
            as_of=as_of,
            competition_tool=tools.competition,
            commute_tool=tools.commute,
            citable=chunk_citable(tools.conn_factory, quote_chars=citation_quote_chars()),
            records_fingerprint=competition_fingerprint(tools.conn_factory),
        )
    write_rows(rows, args.dataset)
    print(f"wrote {len(rows)} rows → {args.dataset}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="답변 품질 평가 데이터셋 검사·금본 만들기")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--source", default=str(SOURCE_DATASET))
    parser.add_argument("--build", action="store_true", help="로컬 DB·Neo4j로 금본을 다시 만든다")
    parser.add_argument("--as-of", default=DATASET_AS_OF.isoformat())
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args(argv)
    if args.build:
        code = _build(args)
        if code:
            return code
    items = load_answer_dataset(args.dataset)
    errors = check_answer_format(items)
    for error in errors:
        print(f"ERROR {error}")
    print(json.dumps(summarize(items), ensure_ascii=False))
    print(f"sha256={dataset_hash(args.dataset)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
