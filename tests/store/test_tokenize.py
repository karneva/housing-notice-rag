from housing_rag.store.tokenize import (
    normalize,
    to_document_text,
    to_tsquery_text,
    tokenize,
)


def test_hangul_words_and_bigrams():
    assert tokenize("신혼부부 특별공급(2025)") == [
        "신혼부부",
        "신혼",
        "혼부",
        "부부",
        "특별공급",
        "특별",
        "별공",
        "공급",
        "2025",
    ]


def test_two_letter_word_has_no_extra_bigram():
    assert tokenize("공급") == ["공급"]
    assert tokenize("및") == ["및"]


def test_particle_attached_word_still_matches_stem_bigram():
    # "공급은" -> 단어 + bigram(공급, 급은). 질의 "공급"과 bigram으로 맞는다.
    assert tokenize("공급은") == ["공급은", "공급", "급은"]


def test_normalization_fullwidth_and_units():
    # NFKC: 전각 ABC -> abc, 전각 공백 -> 공백, ㎡ -> m2
    assert normalize("ＡＢＣ　84㎡") == "abc 84m2"
    assert tokenize("ＡＢＣ　84㎡") == ["abc", "84", "m", "2"]


def test_mixed_scripts_split():
    assert tokenize("84A타입") == ["84", "a", "타입"]


def test_overlong_hangul_run_keeps_only_bigrams():
    tokens = tokenize("가" * 31)
    assert tokens == ["가가"] * 30


def test_document_text_space_joined_with_duplicates():
    assert to_document_text("공급 공급") == "공급 공급"


def test_tsquery_text_dedupes_and_ors():
    assert to_tsquery_text("공급 공급은") == "공급 | 공급은 | 급은"


def test_tsquery_text_empty_for_symbols_only():
    assert to_tsquery_text("!!! ... ()") == ""
    assert to_tsquery_text("") == ""
