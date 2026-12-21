"""モデル予測ツール（get_model_predictions）と期待値ツール（get_bet_ev / Plackett-Luce）の単体テスト。"""

from __future__ import annotations

import json
from itertools import combinations, permutations
from pathlib import Path

import pytest

from data.ev import (
    evaluate_bet_ev,
    normalize_win_probs,
    pl_place_probabilities,
    pl_wide_probability,
    place_paid_slots,
)
from data.model_predictions import ModelPredictionSource
from db import Database
from mcp.client.client import Client
from server import KeibaService, create_server
from tests.conftest import SAT_MORNING, Clock, make_config
from voter.dry_run import DryRunVoter
from data.dummy import DummyDataSource


def _write_sample_predictions(pred_dir: Path, date_str: str = "2026-12-20") -> None:
    pred_dir.mkdir(parents=True, exist_ok=True)
    # 8頭立ての阪神11R（202612200911）を架空データで作成
    probs = [0.25, 0.20, 0.15, 0.12, 0.10, 0.08, 0.06, 0.04]
    places = [0.55, 0.48, 0.40, 0.34, 0.29, 0.24, 0.18, 0.12]
    lines = [
        "race_id,date,course,R,hasso_jikoku,surface,kyori,shusso_tosu,umaban,bamei,horse,p_win,p_place,rank_win,rank_place,data_kubun,bataiju_missing,baba_missing"
    ]
    ymd = date_str.replace("-", "")
    for i, (pw, pp) in enumerate(zip(probs, places), start=1):
        lines.append(
            f"{ymd}0911,{ymd},阪神,11,1540,芝,1600,8,{i},テスト馬{i},202410000{i},{pw},{pp},{i},{i},2,1,1"
        )
    (pred_dir / f"{date_str}_predictions.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (pred_dir / f"{date_str}_run.json").write_text(
        json.dumps({"model_version": "v2.3", "status": "ok"}), encoding="utf-8"
    )


# ------------------------------------------------------------------
# 1. Plackett-Luce 厳密計算・手計算検証・数学的性質
# ------------------------------------------------------------------


def test_pl_hand_calculated_3_and_4_horses():
    # 3頭: p = {1: 0.5, 2: 0.3, 3: 0.2}
    # top_k=2 の手計算:
    #   P(1 in top2) = 0.5 + 0.3*(0.5/0.7) + 0.2*(0.5/0.8) = 0.5 + 3/14 + 1/8
    p3 = {1: 0.5, 2: 0.3, 3: 0.2}
    top2 = pl_place_probabilities(p3, top_k=2)
    assert top2[1] == pytest.approx(0.5 + 0.3 * (0.5 / 0.7) + 0.2 * (0.5 / 0.8))
    assert top2[2] == pytest.approx(0.3 + 0.5 * (0.3 / 0.5) + 0.2 * (0.3 / 0.8))
    assert top2[3] == pytest.approx(0.2 + 0.5 * (0.2 / 0.5) + 0.3 * (0.2 / 0.7))
    assert sum(top2.values()) == pytest.approx(2.0)

    # 3頭なら全ペアが必ず3着以内なので wide 確率はすべて 1.0
    for a, b in combinations([1, 2, 3], 2):
        assert pl_wide_probability(p3, a, b) == pytest.approx(1.0)

    # 4頭: 全24順列の直接列挙と厳密一致することを確認
    p4 = {1: 0.4, 2: 0.3, 3: 0.2, 4: 0.1}
    brute_place3 = {h: 0.0 for h in p4}
    brute_wide = {pair: 0.0 for pair in combinations(sorted(p4), 2)}
    for a, b, c in permutations(p4.keys(), 3):
        prob = p4[a] * (p4[b] / (1.0 - p4[a])) * (p4[c] / (1.0 - p4[a] - p4[b]))
        for h in (a, b, c):
            brute_place3[h] += prob
        for x, y in combinations(sorted((a, b, c)), 2):
            brute_wide[(x, y)] += prob

    got_place3 = pl_place_probabilities(p4, top_k=3)
    for h in p4:
        assert got_place3[h] == pytest.approx(brute_place3[h], abs=1e-12)
    for (a, b), expected in brute_wide.items():
        assert pl_wide_probability(p4, a, b) == pytest.approx(expected, abs=1e-12)


def test_pl_sum_identities_and_monotonicity():
    probs = {1: 0.30, 2: 0.22, 3: 0.16, 4: 0.12, 5: 0.08, 6: 0.06, 7: 0.04, 8: 0.02}

    # 複勝確率の合計 = 払戻頭数
    p_top2 = pl_place_probabilities(probs, top_k=2)
    p_top3 = pl_place_probabilities(probs, top_k=3)
    assert sum(p_top2.values()) == pytest.approx(2.0, abs=1e-12)
    assert sum(p_top3.values()) == pytest.approx(3.0, abs=1e-12)

    # ワイド全組合計 = C(3, 2) = 3.0
    wide_sum = sum(pl_wide_probability(probs, a, b) for a, b in combinations(probs.keys(), 2))
    assert wide_sum == pytest.approx(3.0, abs=1e-12)

    # 単調性: 勝率が高い馬ほど複勝確率も高い
    for h1, h2 in zip(range(1, 8), range(2, 9)):
        assert p_top2[h1] > p_top2[h2]
        assert p_top3[h1] > p_top3[h2]
        assert pl_wide_probability(probs, 1, h1 + 1) >= pl_wide_probability(probs, 1, min(8, h2 + 1))


def test_pl_zero_prob_and_normalization():
    # 合計が1でない入力を正規化
    norm, normalized, raw_sum = normalize_win_probs({1: 0.5, 2: 0.3, 3: 0.2, 4: 0.2})
    assert normalized is True
    assert raw_sum == pytest.approx(1.2)
    assert sum(norm.values()) == pytest.approx(1.0)

    # 0確率の馬が混ざってもゼロ除算せず、その馬の確率は0
    p_with_zero = {1: 0.5, 2: 0.3, 3: 0.2, 4: 0.0, 5: 0.0, 6: 0.0, 7: 0.0, 8: 0.0}
    res = evaluate_bet_ev(win_probs=p_with_zero, bet_type="place", horses=[4])
    assert res["sold"] is True
    assert res["hit_prob"] == 0.0
    assert res["breakeven_odds"] is None

    res_wide_zero = evaluate_bet_ev(win_probs=p_with_zero, bet_type="wide", horses=[1, 4])
    assert res_wide_zero["hit_prob"] == 0.0
    assert res_wide_zero["breakeven_odds"] is None


def test_jra_small_field_rules_for_place_and_wide():
    assert place_paid_slots(4) == 0
    assert place_paid_slots(5) == 2
    assert place_paid_slots(7) == 2
    assert place_paid_slots(8) == 3

    # 4頭: 複勝は発売なし、ワイドは発売あり
    p4 = {1: 0.4, 2: 0.3, 3: 0.2, 4: 0.1}
    r_place4 = evaluate_bet_ev(win_probs=p4, bet_type="複勝", horses=[1], odds=1.5)
    assert r_place4["sold"] is False
    assert r_place4["hit_prob"] is None
    assert r_place4["place_paid_count"] == 0

    r_wide4 = evaluate_bet_ev(win_probs=p4, bet_type="ワイド", horses=[2, 1], odds=2.0)
    assert r_wide4["sold"] is True
    assert r_wide4["combination"] == "1-2"  # 昇順正規化
    assert r_wide4["expected_value"] == pytest.approx(r_wide4["hit_prob"] * 2.0, abs=1e-3)

    # 3頭: ワイドも発売なし
    p3 = {1: 0.5, 2: 0.3, 3: 0.2}
    r_wide3 = evaluate_bet_ev(win_probs=p3, bet_type="wide", horses=[1, 2])
    assert r_wide3["sold"] is False

    # 6頭: 複勝は2着払い
    p6 = {i: 1 / 6 for i in range(1, 7)}
    r_place6 = evaluate_bet_ev(win_probs=p6, bet_type="place", horses=[1])
    assert r_place6["sold"] is True
    assert r_place6["place_paid_count"] == 2
    assert r_place6["hit_prob"] == pytest.approx(2 / 6, abs=1e-6)
    assert r_place6["breakeven_odds"] == pytest.approx(3.0, abs=1e-3)

    # 8頭から1頭取消 → 発売開始時8頭基準のため複勝は3着払いのまま（確率は出走7頭で再正規化）
    p8 = {i: 1 / 8 for i in range(1, 9)}
    r_scratched = evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], scratched_horses=[8])
    assert r_scratched["runner_count"] == 7
    assert r_scratched["payout_field_size"] == 8
    assert r_scratched["payout_field_size_source"] == "win_probs_total"
    assert r_scratched["place_paid_count"] == 3
    assert r_scratched["normalized"] is True
    assert r_scratched["hit_prob"] == pytest.approx(3 / 7, abs=1e-6)

    # 8頭から1頭が「発売開始前」に取消された場合は initial_field_size=7 で2着払いを明示できる
    r_pre_sale = evaluate_bet_ev(
        win_probs=p8, bet_type="place", horses=[1], scratched_horses=[8], initial_field_size=7
    )
    assert r_pre_sale["runner_count"] == 7
    assert r_pre_sale["payout_field_size"] == 7
    assert r_pre_sale["payout_field_size_source"] == "explicit"
    assert r_pre_sale["place_paid_count"] == 2
    assert r_pre_sale["hit_prob"] == pytest.approx(2 / 7, abs=1e-6)

    # 7頭（発売開始時）→ 2着払い、1頭取消で6頭出走になっても2着払い・確率は6頭計算
    p7 = {i: 1 / 7 for i in range(1, 8)}
    r_place7 = evaluate_bet_ev(win_probs=p7, bet_type="place", horses=[1], scratched_horses=[7])
    assert r_place7["sold"] is True
    assert r_place7["runner_count"] == 6
    assert r_place7["payout_field_size"] == 7
    assert r_place7["place_paid_count"] == 2
    assert r_place7["hit_prob"] == pytest.approx(2 / 6, abs=1e-6)

    # 5頭（発売開始時）から1頭取消で4頭出走 → 複勝は発売あり（2着払い）、確率は4頭で計算
    p5 = {i: 1 / 5 for i in range(1, 6)}
    r_place5_scratched = evaluate_bet_ev(win_probs=p5, bet_type="place", horses=[1], scratched_horses=[5])
    assert r_place5_scratched["sold"] is True
    assert r_place5_scratched["runner_count"] == 4
    assert r_place5_scratched["payout_field_size"] == 5
    assert r_place5_scratched["place_paid_count"] == 2
    assert r_place5_scratched["hit_prob"] == pytest.approx(2 / 4, abs=1e-6)

    # 4頭（発売開始時）から1頭取消で3頭出走 → ワイドは発売あり（3頭しかいないので任意の2頭が必ず3着内=1.0）
    r_wide4_scratched = evaluate_bet_ev(win_probs=p4, bet_type="wide", horses=[1, 2], scratched_horses=[4])
    assert r_wide4_scratched["sold"] is True
    assert r_wide4_scratched["runner_count"] == 3
    assert r_wide4_scratched["payout_field_size"] == 4
    assert r_wide4_scratched["hit_prob"] == pytest.approx(1.0, abs=1e-6)

    # initial_field_size が実出走頭数未満または非正整数なら ValueError
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], initial_field_size=7)
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], initial_field_size=0)


def test_ev_single_and_range_odds_and_validation():
    p8 = {i: 1 / 8 for i in range(1, 9)}
    r_single = evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], odds=3.0)
    assert r_single["hit_prob"] == pytest.approx(3 / 8, abs=1e-6)
    assert r_single["expected_value"] == pytest.approx(3 / 8 * 3.0, abs=1e-4)
    assert r_single["positive_ev"] is True
    assert "Plackett-Luce" in r_single["note"]
    assert "新馬戦" in r_single["note"]

    r_range = evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], odds=2.0, odds_max=3.2)
    assert r_range["odds_min"] == 2.0
    assert r_range["odds_max"] == 3.2
    assert r_range["expected_value_min"] == pytest.approx(3 / 8 * 2.0, abs=1e-4)
    assert r_range["expected_value_max"] == pytest.approx(3 / 8 * 3.2, abs=1e-4)
    assert r_range["expected_value"] == r_range["expected_value_min"]
    assert r_range["positive_ev"] is False

    # 不正入力の検証
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="win", horses=[1])  # 複勝・ワイド以外
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="wide", horses=[1, 1])  # 重複馬番
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], odds=0)
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], odds=3.0, odds_max=2.0)
    with pytest.raises(ValueError):
        evaluate_bet_ev(win_probs=p8, bet_type="place", horses=[1], scratched_horses=[1])


# ------------------------------------------------------------------
# 2. ModelPredictionSource & KeibaService 統合テスト（CSV読み取り・欠損・不在）
# ------------------------------------------------------------------


def test_model_predictions_reads_csv_and_run_json(tmp_path):
    pred_dir = tmp_path / "out"
    _write_sample_predictions(pred_dir, "2026-12-20")
    src = ModelPredictionSource(pred_dir, infer_command_hint="python infer/predict.py --date {date}")

    # 存在するレース
    res = src.get_race_predictions("20261220-hanshin-11")
    assert res["available"] is True
    assert res["race_id"] == "20261220-HANSHIN-11"
    assert res["jv_race_id"] == "202612200911"
    assert res["model_version"] == "v2.3"
    assert res["bataiju_missing"] is True
    assert res["bataiju_missing_count"] == 8
    assert res["baba_missing"] is True
    assert len(res["horses"]) == 8
    assert res["horses"][0]["number"] == 1
    assert res["horses"][0]["p_win"] == pytest.approx(0.25)
    assert res["horses"][0]["p_place"] == pytest.approx(0.55)
    assert res["horses"][0]["rank_win"] == 1

    # CSVはあるが対象レースが無い（障害レース等）
    missing_race = src.get_race_predictions("20261220-NAKAYAMA-04")
    assert missing_race["available"] is False
    assert missing_race["reason"] == "race_not_in_csv"
    assert missing_race["model_version"] == "v2.3"

    # CSVが存在しない日 → 推論を実行せず案内を返す
    missing_day = src.get_race_predictions("20261227-NAKAYAMA-11")
    assert missing_day["available"] is False
    assert missing_day["reason"] == "csv_not_found"
    assert "2026-12-27" in missing_day["infer_command_hint"]
    assert "推論は自動実行しません" in missing_day["note"]
    assert not (pred_dir / "2026-12-27_predictions.csv").exists()

    # 未設定ディレクトリ
    unconfigured = ModelPredictionSource(None).get_race_predictions("20261220-HANSHIN-11")
    assert unconfigured["available"] is False
    assert unconfigured["reason"] == "not_configured"


@pytest.mark.anyio
async def test_mcp_model_predictions_and_bet_ev_end_to_end(tmp_path):
    pred_dir = tmp_path / "out"
    _write_sample_predictions(pred_dir, "2026-12-20")
    cfg = make_config(tmp_path)
    svc = KeibaService(
        config=cfg,
        data=DummyDataSource(instant_results=True, clock=Clock(SAT_MORNING)),
        voter=DryRunVoter(),
        db=Database(cfg.db_path),
        clock=Clock(SAT_MORNING),
        model_predictions=ModelPredictionSource(pred_dir),
    )
    try:
        server = create_server(svc)
        async with Client(server) as client:
            # 1. 予測取得
            pred = await client.call_tool("get_model_predictions", {"race_id": "20261220-HANSHIN-11"})
            assert not pred.is_error
            assert pred.structured_content["available"] is True
            assert pred.structured_content["model_version"] == "v2.3"

            # 2. ワイド期待値計算（オッズ付き）
            ev_wide = await client.call_tool(
                "get_bet_ev",
                {"race_id": "20261220-HANSHIN-11", "bet_type": "wide", "horses": [1, 2], "odds": 3.5, "odds_max": 4.2},
            )
            assert not ev_wide.is_error
            sc = ev_wide.structured_content
            assert sc["available"] is True
            assert sc["sold"] is True
            assert sc["combination"] == "1-2"
            assert sc["model_version"] == "v2.3"
            assert sc["expected_value_min"] == pytest.approx(sc["hit_prob"] * 3.5, abs=1e-3)
            assert sc["expected_value_max"] == pytest.approx(sc["hit_prob"] * 4.2, abs=1e-3)
            assert len(sc["selected_horses"]) == 2
            assert sc["selected_horses"][0]["p_place"] == pytest.approx(0.55)

            # 2b. 8頭CSVから1頭取消の複勝（発売開始時8頭基準で3着払い維持）＋明示指定で7頭2着払い
            ev_place_scratched = await client.call_tool(
                "get_bet_ev",
                {"race_id": "20261220-HANSHIN-11", "bet_type": "place", "horses": [1], "scratched_horses": [8]},
            )
            assert not ev_place_scratched.is_error
            sc_p = ev_place_scratched.structured_content
            assert sc_p["runner_count"] == 7
            assert sc_p["payout_field_size"] == 8
            assert sc_p["payout_field_size_source"] == "csv_total_horses"
            assert sc_p["place_paid_count"] == 3

            ev_place_explicit = await client.call_tool(
                "get_bet_ev",
                {
                    "race_id": "20261220-HANSHIN-11",
                    "bet_type": "place",
                    "horses": [1],
                    "scratched_horses": [8],
                    "initial_field_size": 7,
                },
            )
            assert not ev_place_explicit.is_error
            sc_pe = ev_place_explicit.structured_content
            assert sc_pe["payout_field_size"] == 7
            assert sc_pe["payout_field_size_source"] == "explicit"
            assert sc_pe["place_paid_count"] == 2

            # 3. 予測が無い日の EV 照会 → available=False
            ev_missing = await client.call_tool(
                "get_bet_ev",
                {"race_id": "20261227-NAKAYAMA-11", "bet_type": "place", "horses": [1]},
            )
            assert not ev_missing.is_error
            assert ev_missing.structured_content["available"] is False
            assert ev_missing.structured_content["reason"] == "csv_not_found"
    finally:
        svc.db.close()


@pytest.fixture
def anyio_backend():
    return "asyncio"
