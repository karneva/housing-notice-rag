"""deploy.dimension_sizing: 전국 색인 크기 예측 계산 (DB 없음)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from housing_rag.deploy import dimension_sizing as ds
from housing_rag.deploy.sizing import MIB

# eval/results/emb-*.json의 세종 색인(6,103청크) 실측값
BASE = ds.IndexSample("halfvec", 512, 6103, 45_260_800, 5_513_216, "hv512")
HALF_1024 = ds.IndexSample("halfvec", 1024, 6103, 59_097_088, 11_001_856, "hv1024")
VEC_1024 = ds.IndexSample("vector", 1024, 6103, 96_944_128, 32_980_992, "v1024")


def test_base_config_reproduces_the_measured_national_index() -> None:
    e = ds.scale_to_national(BASE, BASE)
    assert e.bytes_per_chunk == 3977.0 and e.bytes_per_chunk_no_hnsw == 3076.0
    assert e.total_mb == 652.9  # neon-plan-1y.md의 실측 합계
    assert e.fits_limit and e.fits_budget and e.budget_mb == 716.8
    assert not e.borderline  # 여유 36%


def test_halfvec_1024_adds_the_per_chunk_difference() -> None:
    e = ds.scale_to_national(BASE, HALF_1024)
    delta = (59_097_088 - 45_260_800) / 6103
    hnsw_delta = (11_001_856 - 5_513_216) / 6103
    assert e.bytes_per_chunk == pytest.approx(3977 + delta, abs=0.05)
    assert e.bytes_per_chunk_no_hnsw == pytest.approx(3977 + delta - (901 + hnsw_delta), abs=0.1)
    assert e.total_mb == pytest.approx(166_952 * (3977 + delta) / MIB + 19.7, abs=0.05)
    assert e.hnsw_indexable
    assert e.fits_limit and not e.fits_budget  # 1 GB 안이지만 70% 예산은 넘는다
    assert e.fits_limit_no_hnsw
    # 여유 약 1%(10 MiB): 들어간다고 적지 않고 '경계'로 적는다. HNSW가 없으면 여유 29%.
    assert e.borderline and 0 < e.limit_margin_ratio < 0.02
    assert not e.borderline_no_hnsw
    assert "| 1,013.9 | 경계 | no |" in ds.format_table(ds.NationalAnchor(), [e])
    assert e.fit_total_mb > e.total_mb  # 맞춤 계수는 상한


def test_vector_1024_does_not_fit_even_without_hnsw() -> None:
    e = ds.scale_to_national(BASE, VEC_1024)
    assert e.total_mb > 1900 and not e.fits_limit and not e.fits_limit_no_hnsw
    assert not e.borderline and not e.borderline_no_hnsw  # 초과는 경계가 아니라 no


def test_hnsw_limit_flag_and_custom_limit() -> None:
    wide = ds.IndexSample("halfvec", 4096, 6103, 150_000_000, 0, "hv4096")
    e = ds.scale_to_national(BASE, wide, limit_mb=10_000, budget_ratio=0.5)
    assert not e.hnsw_indexable and e.budget_mb == 5000.0 and e.fits_limit
    assert ds.scale_to_national(BASE, VEC_1024).hnsw_indexable  # vector 한도 2000


def test_inputs_are_validated() -> None:
    with pytest.raises(ValueError, match="halfvec 512"):
        ds.scale_to_national(HALF_1024, VEC_1024)  # 기준은 전국 기준점과 같은 조합
    other = ds.IndexSample("halfvec", 1024, 5000, 59_097_088, 11_001_856)
    with pytest.raises(ValueError, match="청크 수"):
        ds.scale_to_national(BASE, other)
    with pytest.raises(ValueError, match="hnsw_bytes"):
        ds.IndexSample("halfvec", 1024, 10, 100, 200)
    with pytest.raises(ValueError):
        ds.IndexSample("float8", 1024, 10, 100, 50)
    with pytest.raises(ValueError, match="budget_ratio"):
        ds.scale_to_national(BASE, HALF_1024, budget_ratio=0)


def _result(path: Path, sample: ds.IndexSample) -> str:
    payload = {
        "config": {
            "embedding": {"storage": sample.storage, "dimension": sample.dim},
            "corpus": {
                "storage_stats": {
                    "chunks": sample.chunks,
                    "table_total_bytes": sample.total_bytes,
                    "vector_index_bytes": sample.hnsw_bytes,
                }
            },
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_cli_reads_eval_results(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _result(tmp_path / "base.json", BASE)
    target = _result(tmp_path / "t.json", HALF_1024)
    assert ds.sample_from_result(target) == ds.IndexSample(
        "halfvec", 1024, 6103, 59_097_088, 11_001_856, "t.json"
    )
    assert ds.main(["--base", base, "--target", target, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["anchor"]["chunks"] == 166_952
    (estimate,) = out["estimates"]
    assert estimate["storage"] == "halfvec" and estimate["dim"] == 1024
    assert estimate["fits_limit"] is True and estimate["fits_budget"] is False
    assert estimate["borderline"] is True

    assert ds.main(["--base", base, "--target", target]) == 0
    assert "| halfvec | 1024 | yes |" in capsys.readouterr().out
