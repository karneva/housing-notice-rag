"""질문의 단지·공고 이름 → 공고 목록의 공고 (결정적 규칙, LLM 없음).

공고 목록(NoticeCatalog)은 청약홈 모집공고 목록의 주택명이다. 서비스 게시본에 원문이 있는
공고(indexed)와 목록에만 있는 공고(수집 기간 밖·미적재)를 함께 둔다. 그래야 "그 단지 공고는
서비스 데이터에 없다"를 다른 공고를 가리키지 않고 말할 수 있다.

정규화 (normalize)
    NFKC → 소문자 → 숫자·영문 소문자·한글만 남긴다. '엘 수자인'·'엘수자인', 'L6블록'·'L6 블록',
    'A-4블록'·'A4블록', '우미 린'·'우미린'이 같아진다.

주택명 읽기 (괄호 밖이 이름, 괄호 안은 부가 정보)
- 낱말을 셋으로 나눈다.
  · 구분 표기(variant): 'L6블록'·'A-17BL'(영문+숫자 블록 → 'l6'·'a17'), '2블록'·'1BL'('2블록'),
    '3단지'·'1차'. 같은 이름의 여러 공고(블록·단지·차수)를 가른다.
  · 일반 낱말(generic): 공공분양주택, 조합원 취소분, 본청약, 2회차, 5-1생활권, 행정중심복합도시 …
    이름이 아니라서 버린다(이 낱말에서 이름 조각이 끊긴다).
  · 이름 낱말: 나머지. 괄호 안에서는 '꽃나루마을'처럼 이름 낱말만 쓴다.
- 이름 조각(n-gram) = 이어진 이름 낱말 묶음을 붙여 쓴 것. '세종 우미 린 센터파크' →
  '우미린센터파크', '린센터파크', '센터파크', '세종우미린센터파크' …
- 같은 계열(family) = 괄호 밖 이름 낱말이 같은 공고들 (L6·L7·L8·L11블록, 1·2·3차, 조합원 취소분).

찾기 (NoticeCatalog.resolve)
0. 질문에 공고번호(10자리, 'applyhome-' 접두 허용)가 있으면 이름보다 먼저 목록과 대조한다.
   게시 공고면 RESOLVED, 목록에만 있으면 NOT_INDEXED, 목록에 없는 번호면 NONE.
1. 공고마다 질문(정규화)에 든 이름 조각을 긴 것부터 겹치지 않게 고른다. 점수 = 덮은 글자 수.
   장소를 가리키는 낱말과 숫자는 '구별 글자'로 치지 않는다. 장소 낱말: 지역 이름('세종', '부산'),
   여러 계열의 첫 낱말('용인', '더샵', '에코델타시티'), '…역'·'…지구'·'…도시'(신도시 포함),
   '…지구'·'…도시' 바로 앞 낱말('고덕 국제신도시'의 '고덕'), 장소 낱말 + 한글 1~2자로 붙여 쓴
   복합어('남양주왕숙', '화성동탄'). 구별 글자가 2자 미만이면 이름이 맞은 것으로 보지 않는다
   (장소·브랜드만 말한 질문은 이름 해석을 하지 않는다).
2. 점수가 가장 높은 공고들을 고른다. 질문에 나온 지역(시도)으로 좁힐 수 있으면 좁힌다(이름이
   맞았으므로 지역이 안 맞아도 버리지 않는다: '대전 사는데 ○○ 넣을 수 있나요'의 지역은 거주지다).
3. 질문에 구분 표기가 있으면 그 표기를 가진 공고로 좁힌다. 물은 영문 블록 표기('L9')를 가진
   공고가 후보 계열에 없으면 하나로 정하지 못한 것(AMBIGUOUS)이다(계열에 게시 공고가 없으면 5).
4. 이름이 하나도 맞지 않았는데 영문 블록 표기('L11')만 있으면 그 표기를 가진 게시 공고를 찾는다.
   질문에 지역이 있으면 그 지역 공고만 남기고, 남는 것이 없으면 NONE이다('부산 L6'를 세종 L6로
   정하지 않는다). 한 계열이면 그 공고들이다(matched_by=block).
5. 결과
   - 후보 중 게시 공고가 없으면 NOT_INDEXED (이름이 맞은 공고들을 안내용으로 싣는다). 단,
     · 후보가 서로 다른 계열이면(계열 열쇠에서 '6단지'·'1차' 같은 번호를 뗀 뒤 비교) NONE
     · 질문에서 맞은 이름 조각(구별 글자가 있는 것)이 모두 어떤 게시 공고 이름에도 들어 있으면
       NONE ('에코델타' ⊂ '에코델타시티 …'): 게시 공고를 말했을 수도 있으므로 "없다"고 단정하지
       않고 일반 근거 검색으로 보낸다.
   - 한 계열이고 게시 공고가 MAX_RESOLVED개 이하면 RESOLVED (그 게시 공고들 안에서 근거 검색)
   - 그 밖이면 AMBIGUOUS (게시 공고 후보를 MAX_LISTED개까지 싣는다)
search_text는 질문에서 맞은 이름 조각·구분 표기·공고번호를 지운 글이다(공고 안 근거 검색 질의).
NONE인데 이름 조각(장소 낱말뿐이어도)이나 영문 블록 표기가 하나라도 맞았으면 name_hint가 참이다
(단지를 말한 질문이라 지역 공고 목록 질문으로 보지 않는다).

목록 (NoticeCatalog.list_published)
    시도의 게시 공고를 최근 공고 먼저 MAX_LIST개까지와 총 건수. 지역 공고 목록을 물은 넓은
    질문('세종 청약 일정 알려줘')에 쓴다.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from housing_rag.domain import (
    MATCHED_BY_BLOCK,
    MATCHED_BY_ID,
    MATCHED_BY_NAME,
    NoticeCandidate,
    NoticeReference,
    NoticeReferenceStatus,
)
from housing_rag.regions import CITIES, CITY_PROVINCE, PROVINCES

MAX_RESOLVED = 4  # 한 질문에서 함께 검색할 게시 공고 수 상한 (같은 계열일 때)
MAX_LISTED = 5  # 안내 문구에 나열할 후보 수 상한
MAX_LIST = 5  # 지역 공고 목록(list_published)에 싣는 공고 수 상한
MIN_NGRAM_CHARS = 3  # 이름 조각의 최소 글자 수 (정규화 뒤)
MIN_DISTINCT_CHARS = 2  # 이름이 맞았다고 보려면 필요한 구별 글자 수

_KEEP = re.compile(r"[0-9a-z가-힣]")
_PAREN = re.compile(r"\(([^()]*)\)")

# 이름이 아닌 낱말 (정규화한 꼴로 비교)
_GENERIC_WORDS = frozenset(
    {
        "아파트",
        "민영",
        "본청약",
        "조합원",
        "취소분",
        "조합원취소분",
        "자격상실",
        "제명세대",
        "세대분",
        "후속사업",
        "보류지",
        "지분적립형",
        "공가세대",
        "일반공급",
        "잔여세대",
        "우선분양전환",
        "후",
        "및",
        "행정중심복합도시",
        "임차인모집",
        "토지임대부",
    }
)
_GENERIC_PATTERN = re.compile(
    r"^\d+(?:회차|년)$|생활권$|분양|임대|조합원|취소|공급|모집|공고|입주자|주택$|희망타운|무순위"
)
# 장소를 가리키는 낱말: 이름 조각 안에 있어도 구별 글자로 치지 않는다
_PLACE_PATTERN = re.compile(r"^.{1,4}역$|지구$|도시$")
# 이 낱말 바로 앞 낱말도 장소다('고덕 국제신도시'의 '고덕', '진접 2지구'의 '진접')
_PLACE_HEAD = re.compile(r"지구$|도시$")
# 장소 낱말에 붙여 쓴 동네 이름 꼬리('남양주왕숙'의 '왕숙', '화성동탄'의 '동탄')
_PLACE_TAIL = re.compile(r"[가-힣]{1,2}")
# 공고번호: 청약홈 주택관리번호 10자리. 'applyhome-2026000570'(인용 출처 꼴)·'공고번호 …'도 받는다
_NOTICE_ID = re.compile(
    r"(?:공고\s*번호\s*[:：]?\s*)?(?:applyhome-)?(?<![0-9])(?P<id>\d{10})(?![0-9])",
    re.IGNORECASE,
)
# 계열 열쇠에서 뗄 번호 ('가락마을6단지' → '가락마을')
_FAMILY_NUMBER = re.compile(r"\d+(?:단지|차|블록|bl)")
# 구분 표기 낱말
_VARIANT_WORD = re.compile(
    r"^(?:(?P<num>\d{1,2})(?P<unit>차|단지)|(?P<blk>\d{1,2})(?:블록|bl)"
    r"|(?P<code>[a-z]{1,3}\d{1,3})(?:블록|bl)?)$"
)
# 질문(정규화)의 구분 표기. 영문 블록 표기는 앞뒤가 영문·숫자가 아닐 때만 ('84dt2'의 'dt2' 제외)
_Q_CODE = re.compile(r"(?<![a-z0-9])(?P<code>[a-z]{1,3}\d{1,3})(?![0-9])(?:블록|bl)?")
_Q_NUMBERED = re.compile(r"(?<![0-9])(?P<num>\d{1,2})(?P<unit>차|단지|블록|bl)")


def normalize(text: str) -> str:
    return normalize_with_map(text)[0]


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """정규화한 글과, 정규화한 글자마다 원문 위치."""
    out: list[str] = []
    positions: list[int] = []
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch).lower():
            if _KEEP.fullmatch(c):
                out.append(c)
                positions.append(i)
    return "".join(out), positions


def _region_words() -> frozenset[str]:
    forms = [form for _, forms in PROVINCES for form in forms]
    forms += [form for _, forms, _ in CITIES for form in forms]
    return frozenset(normalize(f) for f in forms)


_REGION_WORDS = _region_words()


def _region_forms() -> tuple[tuple[str, str], ...]:
    """(정규화한 지역 표기, 시도 키) — 긴 표기부터."""
    pairs = [(normalize(f), key) for key, forms in PROVINCES for f in forms]
    pairs += [(normalize(f), CITY_PROVINCE[city]) for city, forms, _ in CITIES for f in forms]
    return tuple(sorted(set(pairs), key=lambda p: -len(p[0])))


_REGION_FORMS = _region_forms()


def variant_key(word: str) -> str | None:
    """정규화한 낱말이 구분 표기면 그 열쇠 ('l6', '2블록', '3단지', '1차'), 아니면 None."""
    m = _VARIANT_WORD.match(word)
    if m is None:
        return None
    if m.group("num"):
        return f"{int(m.group('num'))}{m.group('unit')}"
    if m.group("blk"):
        return f"{int(m.group('blk'))}블록"
    return m.group("code")


def is_generic(word: str) -> bool:
    return word in _GENERIC_WORDS or _GENERIC_PATTERN.search(word) is not None


def _is_code(key: str) -> bool:
    return key[:1].isalpha() and not key.endswith(("차", "단지", "블록"))


@dataclass(frozen=True)
class _ParsedName:
    stem_words: tuple[str, ...]  # 괄호 밖 이름 낱말 (계열 열쇠)
    runs: tuple[tuple[str, ...], ...]  # 이름 조각을 만들 낱말 묶음들 (괄호 안 포함)
    variants: frozenset[str]


def parse_name(name: str) -> _ParsedName:
    base = _PAREN.sub(" ", name)
    inner = [part for group in _PAREN.findall(name) for part in group.split(",")]
    stem: list[str] = []
    runs: list[tuple[str, ...]] = []
    variants: set[str] = set()

    def scan(text: str, *, outside: bool) -> None:
        run: list[str] = []
        for raw in text.split():
            word = normalize(raw)
            if not word:
                continue
            key = variant_key(word)
            if key is not None or is_generic(word):
                if key is not None:
                    variants.add(key)
                if run:
                    runs.append(tuple(run))
                run = []
                continue
            run.append(word)
            if outside:
                stem.append(word)
        if run:
            runs.append(tuple(run))

    scan(base, outside=True)
    for part in inner:
        scan(part, outside=False)
    return _ParsedName(tuple(stem), tuple(runs), frozenset(variants))


@dataclass(frozen=True)
class _Entry:
    candidate: NoticeCandidate
    family: str
    ngrams: tuple[tuple[str, int], ...]  # (이름 조각, 구별 글자 수), 긴 것부터
    variants: frozenset[str]
    province: str | None


@dataclass
class _Score:
    covered: int = 0
    distinct: int = 0
    spans: list[tuple[int, int]] = field(default_factory=list)
    pieces: list[tuple[str, int]] = field(default_factory=list)  # (맞은 이름 조각, 구별 글자 수)


class NoticeCatalog:
    """공고 목록의 이름 색인. 만들 때 한 번 낱말을 나누고, resolve는 질문 하나를 본다."""

    def __init__(self, candidates: Iterable[NoticeCandidate]) -> None:
        unique: dict[str, NoticeCandidate] = {}
        for c in candidates:
            if c.name and c.name.strip():
                unique.setdefault(c.notice_id, c)
        parsed = {nid: parse_name(c.name) for nid, c in unique.items()}
        families = {
            nid: " ".join(p.stem_words) or normalize(unique[nid].name) for nid, p in parsed.items()
        }
        # 여러 계열이 첫 낱말로 쓰는 말은 장소·브랜드다('용인', '더샵', '에코델타시티').
        first_words: dict[str, set[str]] = defaultdict(set)
        for nid, p in parsed.items():
            if len(p.stem_words) >= 2:
                first_words[p.stem_words[0]].add(families[nid])
        self._weak = _REGION_WORDS | {w for w, fams in first_words.items() if len(fams) >= 2}
        self._entries: list[_Entry] = []
        self._by_ngram: dict[str, list[int]] = defaultdict(list)
        self._by_code: dict[str, list[int]] = defaultdict(list)
        self._by_id: dict[str, int] = {}
        self._indexed_names: tuple[str, ...] = tuple(
            normalize(c.name) for c in unique.values() if c.indexed
        )
        # 게시 공고(indexed)의 모집공고일 범위. '이 서비스는 최근 N개월(…) 공고 원문만 담고 있다'
        # 안내에 쓴다. 공고일을 아는 게시 공고가 없으면 None.
        indexed_dates = [
            c.notice_date for c in unique.values() if c.indexed and c.notice_date is not None
        ]
        self.indexed_window: tuple[date, date] | None = (
            (min(indexed_dates), max(indexed_dates)) if indexed_dates else None
        )
        for nid, c in unique.items():
            p = parsed[nid]
            grams: dict[str, int] = {}
            for run in p.runs:
                weights = self._distinct_weights(run)
                for i in range(len(run)):
                    for j in range(i + 1, len(run) + 1):
                        gram = "".join(run[i:j])
                        if len(gram) < MIN_NGRAM_CHARS:
                            continue
                        grams[gram] = max(grams.get(gram, 0), sum(weights[i:j]))
            index = len(self._entries)
            entry = _Entry(
                candidate=c,
                family=families[nid],
                ngrams=tuple(sorted(grams.items(), key=lambda g: (-len(g[0]), g[0]))),
                variants=p.variants,
                province=c.region,
            )
            self._entries.append(entry)
            self._by_id[nid] = index
            for gram in grams:
                self._by_ngram[gram].append(index)
            for key in p.variants:
                if _is_code(key):
                    self._by_code[key].append(index)

    def __len__(self) -> int:
        return len(self._entries)

    def _is_place(self, word: str) -> bool:
        if word in self._weak or _PLACE_PATTERN.search(word):
            return True
        # 장소 낱말 + 동네 이름을 붙여 쓴 복합어 ('남양주왕숙', '화성동탄')
        return any(
            word[:cut] in self._weak and _PLACE_TAIL.fullmatch(word[cut:])
            for cut in range(max(1, len(word) - 2), len(word))
        )

    def _distinct_weights(self, run: Sequence[str]) -> list[int]:
        """낱말마다 구별 글자 수: 장소 낱말은 0, 나머지는 숫자를 뺀 글자 수."""
        weights: list[int] = []
        for k, w in enumerate(run):
            before_place = k + 1 < len(run) and _PLACE_HEAD.search(run[k + 1]) is not None
            if before_place or self._is_place(w):
                weights.append(0)
            else:
                weights.append(sum(1 for ch in w if not ch.isdigit()))
        return weights

    # -- 찾기 ---------------------------------------------------------------

    def resolve(self, question: str) -> NoticeReference:
        by_id = self._resolve_ids(question)
        if by_id is not None:
            return by_id
        qn, positions = normalize_with_map(question)
        if not qn:
            return NoticeReference()
        q_variants, variant_spans = _question_variants(qn)
        provinces = _question_provinces(qn)

        def in_province(i: int) -> bool:
            return self._entries[i].province in provinces

        scores = self._score(qn)
        codes = {v for v in q_variants if _is_code(v)}
        # 이름 조각(장소 낱말뿐이어도)이나 영문 블록 표기가 맞았다: 공고를 정하지 못해도(NONE)
        # 단지를 말한 질문이라 지역 공고 목록 질문으로 보지 않는다(NoticeReference.name_hint).
        hint = bool(scores) or bool(codes)
        tied = self._best_named(scores)
        if tied:
            tied = _narrow(tied, in_province, bool(provinces))
            narrowed = self._by_variant(tied, q_variants)
            if narrowed is None:
                # 'L9'처럼 계열에 없는 블록을 물었다 → 계열의 게시 공고를 후보로 되묻는다
                text = _strip(question, positions, [*self._spans(scores, tied), *variant_spans])
                indexed = [i for i in tied if self._entries[i].candidate.indexed]
                if not indexed:  # 계열에 게시 공고가 없다 → 블록과 상관없이 5의 규칙
                    return _hinted(self._decide(tied, text, scores), hint)
                return NoticeReference(
                    NoticeReferenceStatus.AMBIGUOUS, self._listed(indexed), text, MATCHED_BY_NAME
                )
            spans = self._spans(scores, narrowed)
            text = _strip(question, positions, [*spans, *variant_spans])
            return _hinted(self._decide(narrowed, text, scores), hint)
        # 이름은 맞지 않았고 영문 블록 표기('L11블록')만 있다 → 그 표기를 가진 게시 공고.
        # 블록 표기는 약한 근거라 질문의 지역과 맞는 공고만 남긴다(맞는 것이 없으면 찾지 않음).
        hits = sorted({i for code in codes for i in self._by_code.get(code, ())})
        hits = [i for i in hits if self._entries[i].candidate.indexed]
        if provinces:
            hits = [i for i in hits if in_province(i)]
        if not hits:
            return _hinted(NoticeReference(), hint)
        text = _strip(question, positions, variant_spans)
        return _hinted(self._decide(hits, text, scores, matched_by=MATCHED_BY_BLOCK), hint)

    def list_published(
        self, region: str | None, limit: int = MAX_LIST
    ) -> tuple[tuple[NoticeCandidate, ...], int]:
        """게시 공고(indexed) 중 그 시도(region, 시도 키)의 공고를 최근 공고 먼저 limit개까지와
        그 시도의 게시 공고 총 건수. region이 None이면 전국. 질문 원문은 받지 않는다.

        지역 공고 목록을 물은 넓은 질문(agent.graph.notice_list_mode)이 쓴다. 정렬은 이름 해석
        후보와 같다(_order: 모집공고일 최근 먼저, 같은 날이면 공고 ID 순).
        """
        if limit < 1:
            raise ValueError("limit는 1 이상")
        published = [
            e.candidate
            for e in self._entries
            if e.candidate.indexed and (region is None or e.province == region)
        ]
        ordered = sorted(published, key=_order)
        return tuple(ordered[:limit]), len(ordered)

    def _resolve_ids(self, question: str) -> NoticeReference | None:
        """질문의 공고번호. 목록에 있는 번호가 없으면 None(이름 해석으로 넘어간다)."""
        matches = list(_NOTICE_ID.finditer(question))
        known = [self._by_id[m.group("id")] for m in matches if m.group("id") in self._by_id]
        if not known:
            return None
        known = list(dict.fromkeys(known))
        text = question
        for m in reversed(matches):
            text = text[: m.start()] + " " + text[m.end() :]
        text = " ".join(text.split())
        indexed = [i for i in known if self._entries[i].candidate.indexed]
        if not indexed:
            return NoticeReference(
                NoticeReferenceStatus.NOT_INDEXED, self._listed(known), text, MATCHED_BY_ID
            )
        if len(indexed) > MAX_RESOLVED:
            return NoticeReference(
                NoticeReferenceStatus.AMBIGUOUS, self._listed(indexed), text, MATCHED_BY_ID
            )
        ordered = sorted((self._entries[i].candidate for i in indexed), key=_order)
        return NoticeReference(NoticeReferenceStatus.RESOLVED, tuple(ordered), text, MATCHED_BY_ID)

    def _best_named(self, scores: dict[int, _Score]) -> list[int]:
        """가장 많이 덮은 공고들 중 구별 글자가 충분한 것 (이름이 맞은 공고).

        장소·브랜드만 덮은 공고('에코델타시티')가 가장 길게 맞으면 빈 목록이다: 더 짧게 맞은 다른
        공고('에코델타')로 내려가지 않는다.
        """
        if not scores:
            return []
        best = max(s.covered for s in scores.values())
        return sorted(
            i for i, s in scores.items() if s.covered == best and s.distinct >= MIN_DISTINCT_CHARS
        )

    def _by_variant(self, tied: list[int], q_variants: frozenset[str]) -> list[int] | None:
        """질문의 구분 표기로 좁힌다. 후보에 없는 영문 블록 표기를 물었으면 None.

        영문 블록 표기('L6')는 후보 공고에 그 표기가 없으면(블록 표기가 아예 없는 단지 포함)
        다른 공고를 말한 것일 수 있어 그대로 두지 않는다. 번호 표기('3단지', '2차')는 질문에서
        이름 밖 뜻으로도 쓰이므로 맞는 것이 없으면 좁히지 않는다.
        """
        if not q_variants:
            return tied
        chosen = [i for i in tied if self._entries[i].variants & q_variants]
        if chosen:
            return chosen
        return None if any(_is_code(v) for v in q_variants) else tied

    def _score(self, qn: str) -> dict[int, _Score]:
        matched = [gram for gram in self._by_ngram if gram in qn]
        if not matched:
            return {}
        touched = sorted({i for gram in matched for i in self._by_ngram[gram]})
        present = set(matched)
        out: dict[int, _Score] = {}
        for i in touched:
            score = _Score()
            used = [False] * len(qn)
            for gram, distinct in self._entries[i].ngrams:
                if gram not in present:
                    continue
                start = qn.find(gram)
                while start != -1:
                    end = start + len(gram)
                    if not any(used[start:end]):
                        for k in range(start, end):
                            used[k] = True
                        score.covered += len(gram)
                        score.distinct += distinct
                        score.spans.append((start, end))
                        score.pieces.append((gram, distinct))
                        break
                    start = qn.find(gram, start + 1)
            if score.covered:
                out[i] = score
        return out

    @staticmethod
    def _spans(scores: dict[int, _Score], chosen: Iterable[int]) -> list[tuple[int, int]]:
        return [span for i in chosen if i in scores for span in scores[i].spans]

    def _decide(
        self,
        chosen: list[int],
        search_text: str,
        scores: dict[int, _Score],
        *,
        matched_by: str = MATCHED_BY_NAME,
    ) -> NoticeReference:
        entries = [self._entries[i] for i in chosen]
        indexed = [i for i in chosen if self._entries[i].candidate.indexed]
        if not indexed:
            if not self._surely_not_indexed(chosen, scores):
                return NoticeReference()
            return NoticeReference(
                NoticeReferenceStatus.NOT_INDEXED, self._listed(chosen), search_text, matched_by
            )
        if len({e.family for e in entries}) == 1 and len(indexed) <= MAX_RESOLVED:
            ordered = sorted((self._entries[i].candidate for i in indexed), key=_order)
            return NoticeReference(
                NoticeReferenceStatus.RESOLVED, tuple(ordered), search_text, matched_by
            )
        return NoticeReference(
            NoticeReferenceStatus.AMBIGUOUS, self._listed(indexed), search_text, matched_by
        )

    def _surely_not_indexed(self, chosen: list[int], scores: dict[int, _Score]) -> bool:
        """이름이 맞은 공고들이 모두 게시본에 없을 때, "그 단지 공고는 없다"고 단정해도 되나.

        - 서로 다른 계열이면 아니다('포레스트'·'퍼스트'처럼 브랜드 꼬리말만 겹친 질문).
          계열 열쇠에서 '6단지'·'1차' 같은 번호를 떼고 비교한다('가락마을6단지 …'·'가락마을7단지').
        - 맞은 이름 조각(구별 글자가 있는 것)이 모두 어떤 게시 공고 이름에도 들어 있으면 아니다
          ('에코델타' ⊂ '에코델타시티 …'): 질문이 그 게시 공고를 말했을 수도 있다.
        """
        families = {_FAMILY_NUMBER.sub("", self._entries[i].family) for i in chosen}
        if len(families) != 1:
            return False
        pieces = {gram for i in chosen if i in scores for gram, d in scores[i].pieces if d > 0}
        if not pieces:
            return False
        return not all(any(p in name for name in self._indexed_names) for p in pieces)

    def _listed(self, chosen: Iterable[int]) -> tuple[NoticeCandidate, ...]:
        ordered = sorted((self._entries[i].candidate for i in chosen), key=_order)
        return tuple(ordered[:MAX_LISTED])


def _hinted(ref: NoticeReference, hint: bool) -> NoticeReference:
    """공고를 정하지 못한 결과(NONE)에 이름 힌트를 붙인다 (NoticeReference.name_hint)."""
    if hint and ref.status is NoticeReferenceStatus.NONE:
        return replace(ref, name_hint=True)
    return ref


def _order(c: NoticeCandidate) -> tuple[int, str]:
    """최근 공고 먼저, 같은 날이면 공고 ID 순."""
    ordinal = c.notice_date.toordinal() if c.notice_date is not None else 0
    return (-ordinal, c.notice_id)


def _narrow(items: list[int], keep: Callable[[int], bool], active: bool) -> list[int]:
    """조건(keep)으로 좁혀서 남는 것이 있으면 좁힌 목록, 아니면 그대로."""
    if not active:
        return items
    narrowed = [i for i in items if keep(i)]
    return narrowed or items


def _question_variants(qn: str) -> tuple[frozenset[str], list[tuple[int, int]]]:
    keys: set[str] = set()
    spans: list[tuple[int, int]] = []
    for m in _Q_CODE.finditer(qn):
        keys.add(m.group("code"))
        spans.append(m.span())
    for m in _Q_NUMBERED.finditer(qn):
        unit = m.group("unit")
        num = int(m.group("num"))
        keys.add(f"{num}블록" if unit in ("블록", "bl") else f"{num}{unit}")
        spans.append(m.span())
    return frozenset(keys), spans


def _question_provinces(qn: str) -> frozenset[str]:
    return frozenset(key for form, key in _REGION_FORMS if form in qn)


def _strip(question: str, positions: Sequence[int], spans: Iterable[tuple[int, int]]) -> str:
    """정규화한 글의 구간들을 원문에서 지운다(공백으로 바꾼다)."""
    drop = [False] * len(question)
    for start, end in spans:
        if start >= end:
            continue
        for k in range(positions[start], positions[end - 1] + 1):
            drop[k] = True
    kept = "".join(" " if drop[i] else ch for i, ch in enumerate(question))
    return " ".join(kept.split())


def candidate_label(c: NoticeCandidate) -> str:
    """안내 문구용 공고 표기. 예: "세종 우미 린 센터파크(…) (공고 2026000323, 2026.08.21 공고)"."""
    when = f", {c.notice_date:%Y.%m.%d} 공고" if c.notice_date is not None else ""
    return f"{c.name} (공고 {c.notice_id}{when})"
