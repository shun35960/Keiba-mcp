"""複勝・ワイドの的中確率・損益分岐オッズ・期待値計算（複勝は校正済み D 優先・PL フォールバック、ワイドは PL）。

純粋関数で構成し、DB やファイルに依存せず単体テストできる。

確率の出所:
- 複勝（place）: 新形式 CSV（`p_place_raw` 列あり）の校正済み D 値（PL 複勝 B とレース内合計 k へ頭打ち付き
  再正規化した別モデル複勝 C の単純平均 `(B+C)/2`）を優先使用する。ただし、①新形式 CSV、②全馬の D 値が
  有限・0〜1、③CSV 後取消なし（`scratched_excluded` が空）、④払戻頭数 k に対し `|sum(D) - k| <= 0.01` の
  4 条件をすべて満たす場合のみ採用し、1 つでも欠ければ理由明記のうえ勝率 `p_win` からの厳密 Plackett-Luce 近似に
  フォールバックする。
- ワイド（wide）: 常に勝率 `p_win` からの厳密 Plackett-Luce（Harville）近似を使用する。

JRA 発売・払戻ルール:
- 複勝（place）: 発売開始時 8 頭以上で 3 着まで払戻、5〜7 頭で 2 着まで払戻、4 頭以下は発売なし
- ワイド（wide）: 発売開始時 4 頭以上で発売（3 着以内 2 頭）、3 頭以下は発売なし
- 払戻頭数・発売有無の判定は **発売開始時の頭数**（JRA ルール）を基準とする。
  - 任意引数 ``initial_field_size`` が指定されていればそれを採用する。
  - 未指定時は取消除外前の入力総頭数（予測 CSV 記載の全頭数 ``len(win_probs)``）を発売開始時頭数とみなす。
  - 限界: 予測 CSV 生成前や発売開始前の取消・除外は区別できないため、該当ケースでは ``initial_field_size`` を明示指定する。
- Plackett-Luce 的中確率自体は取消・除外を除いた実出走馬（``runner_count``）のみで正規化して算出する。
"""

from __future__ import annotations

import math
from typing import Any

from models import BetType, combination_key, normalize_horses, parse_bet_type

SUPPORTED_EV_BET_TYPES = frozenset({BetType.PLACE, BetType.WIDE})

PLACE_D_SUM_TOLERANCE = 0.01

PL_APPROX_NOTE = (
    "Plackett-Luce（Harville）近似で各馬のモデル勝率 p_win から算出した確率です"
    "（モデルの直接出力である複勝率 p_place とは別計算）。"
    "新馬戦など過去走の無いレースでは予測の不確実性・幅が大きくなります。"
)

PLACE_D_NOTE = (
    "複勝確率は予測CSVの校正済み D 値（勝率由来の厳密 Plackett-Luce 確率と、"
    "レース内合計を払戻頭数 k へ頭打ち付き再正規化した別モデル複勝率の単純平均）を使用しています。"
)

PL_PLACE_BIAS_NOTE = (
    "なお PL 複勝は高確率帯で過大になりやすい傾向があります"
    "（valid 2024: 予測帯 [0.6, 0.8) で実績が予測を 0.079〜0.094 下回る）。"
)

WIDE_PL_NOTE = (
    "ワイド確率は各馬のモデル勝率 p_win からの Plackett-Luce（Harville）近似で算出しています。"
    "ワイドPLは高確率帯（p>=0.2）で 15〜20% ほど過大になりやすく"
    "（valid 2024: モデル1-2位同士 予測35.2%対実績27.8%）、EV 1.0 付近の薄利買いは危険です。"
    "一方、穴同士（低確率帯、p<0.1）は保守的（過小側）に出ます。"
)

NEWCOMER_UNCERTAINTY_NOTE = "新馬戦など過去走の無いレースでは予測の不確実性・幅が大きくなります。"


def normalize_win_probs(
    win_probs: dict[int, float],
    *,
    scratched: set[int] | None = None,
) -> tuple[dict[int, float], bool, float]:
    """勝率辞書から取消馬を除外し、合計が 1 でなければ正規化する。

    Returns:
        (正規化後の {馬番: 勝率}, 正規化を行ったか, 正規化前の合計)
    """
    excluded = scratched or set()
    active: dict[int, float] = {}
    for num, p in win_probs.items():
        if num in excluded:
            continue
        if p is None or not isinstance(p, (int, float)) or isinstance(p, bool) or math.isnan(p) or math.isinf(p):
            raise ValueError(f"馬番 {num} の勝率（p_win）が欠損または不正です。")
        if p < 0:
            raise ValueError(f"馬番 {num} の勝率（p_win={p}）は 0 以上である必要があります。")
        active[int(num)] = float(p)

    if not active:
        raise ValueError("有効な出走馬の勝率データがありません。")

    raw_sum = sum(active.values())
    if raw_sum <= 0:
        raise ValueError("有効な出走馬の勝率合計が 0 のため確率を計算できません。")

    needs_norm = abs(raw_sum - 1.0) > 1e-6
    if needs_norm:
        norm = {num: p / raw_sum for num, p in active.items()}
    else:
        norm = dict(active)
    return norm, needs_norm, raw_sum


def place_paid_slots(initial_field_size: int) -> int:
    """JRA 複勝の払戻対象着順数（発売開始時頭数基準）。8頭以上=3、5〜7頭=2、4頭以下=0（発売なし）。"""
    if initial_field_size >= 8:
        return 3
    if initial_field_size >= 5:
        return 2
    return 0


def pl_place_probabilities(probs: dict[int, float], *, top_k: int) -> dict[int, float]:
    """厳密な Plackett-Luce 確率で各馬が top_k 着以内（top_k ∈ {1, 2, 3}）に入る確率を返す。

    入力 probs は非負かつ合計 1.0 であること。
    """
    if top_k not in (1, 2, 3):
        raise ValueError(f"top_k は 1〜3 で指定してください（現在: {top_k}）")
    items = list(probs.items())
    if top_k == 1:
        return {num: p for num, p in items}

    out: dict[int, float] = {}
    for num_i, p_i in items:
        if p_i <= 0.0:
            out[num_i] = 0.0
            continue
        # 1着
        prob = p_i
        # 2着: sum_{a != i} p_a * p_i / (1 - p_a)
        for num_a, p_a in items:
            if num_a == num_i or p_a <= 0.0:
                continue
            rem_a = 1.0 - p_a
            if rem_a <= 0.0:
                continue
            prob += p_a * (p_i / rem_a)
            if top_k == 3:
                # 3着: sum_{a != i} sum_{b != i, a} p_a * (p_b / (1-p_a)) * (p_i / (1-p_a-p_b))
                for num_b, p_b in items:
                    if num_b == num_i or num_b == num_a or p_b <= 0.0:
                        continue
                    rem_ab = rem_a - p_b
                    if rem_ab <= 0.0:
                        continue
                    prob += p_a * (p_b / rem_a) * (p_i / rem_ab)
        out[num_i] = min(1.0, prob)
    return out


def pl_wide_probability(probs: dict[int, float], horse_a: int, horse_b: int) -> float:
    """厳密な Plackett-Luce 確率で 2 頭 {horse_a, horse_b} が両方 3 着以内に入る確率を返す。"""
    if horse_a == horse_b:
        raise ValueError("ワイドの馬番は異なる2頭を指定してください。")
    if horse_a not in probs or horse_b not in probs:
        raise ValueError("指定された馬番が確率データに存在しません。")

    p_i = probs[horse_a]
    p_j = probs[horse_b]
    if p_i <= 0.0 or p_j <= 0.0:
        return 0.0

    others = [(n, p) for n, p in probs.items() if n not in (horse_a, horse_b) and p > 0.0]
    total = 0.0

    # (i, j, *): sum_k P(i, j, k) = P(i, j) = p_i * p_j / (1 - p_i) （他馬が1頭以上いるとき）
    if others:
        rem_i = 1.0 - p_i
        if rem_i > 0.0:
            total += p_i * (p_j / rem_i)
        rem_j = 1.0 - p_j
        if rem_j > 0.0:
            total += p_j * (p_i / rem_j)

        for _k, p_k in others:
            # (i, k, j)
            if rem_i > 0.0 and (rem_i - p_k) > 0.0:
                total += p_i * (p_k / rem_i) * (p_j / (rem_i - p_k))
            # (j, k, i)
            if rem_j > 0.0 and (rem_j - p_k) > 0.0:
                total += p_j * (p_k / rem_j) * (p_i / (rem_j - p_k))
            # (k, i, j) and (k, j, i)
            rem_k = 1.0 - p_k
            if rem_k > 0.0:
                if (rem_k - p_i) > 0.0:
                    total += p_k * (p_i / rem_k) * (p_j / (rem_k - p_i))
                if (rem_k - p_j) > 0.0:
                    total += p_k * (p_j / rem_k) * (p_i / (rem_k - p_j))
    else:
        # 2頭立ての理論値（JRA ワイドは4頭以上発売だが、数学関数としては2頭とも3着内=1.0）
        total = 1.0

    return min(1.0, total)


def _validate_place_d_probs(
    win_probs: dict[int, float],
    place_probs: dict[int, float | None] | None,
) -> dict[int, float] | None:
    """CSV 全馬の複勝 D 値が有限かつ 0〜1 の有効値かを検証し、有効なら float 辞書を返す。"""
    if place_probs is None:
        return None
    if set(place_probs.keys()) != set(win_probs.keys()):
        return None
    validated: dict[int, float] = {}
    for num, p in place_probs.items():
        if p is None or not isinstance(p, (int, float)) or isinstance(p, bool):
            return None
        val = float(p)
        if not math.isfinite(val) or val < 0.0 or val > 1.0:
            return None
        validated[int(num)] = val
    return validated


def evaluate_bet_ev(
    *,
    win_probs: dict[int, float],
    bet_type: str | BetType,
    horses: list[int] | tuple[int, ...],
    odds: float | None = None,
    odds_max: float | None = None,
    scratched_horses: list[int] | set[int] | None = None,
    initial_field_size: int | None = None,
    place_probs: dict[int, float | None] | None = None,
    place_prob_format: str | None = None,
) -> dict[str, Any]:
    """複勝・ワイドの的中確率・損益分岐オッズ・期待値を計算する。

    複勝（place）は `place_prob_format == "D"` かつ全馬の `place_probs` が有効・CSV 後取消なし・
    `|sum(D) - k| <= 0.01` の全条件を満たすときのみ校正済み D 値を使い、それ以外は勝率 `win_probs` からの
    Plackett-Luce 近似にフォールバックする。引数 `place_probs` / `place_prob_format` 省略時は従来どおり
    PL 計算となる。
    ワイド（wide）は常に Plackett-Luce 近似で算出する。

    払戻頭数・発売有無は JRA ルールに従い発売開始時頭数（``initial_field_size``、未指定時は
    取消除外前の ``len(win_probs)``）で判定し、PL 確率自体は取消除外後の実出走馬（``runner_count``）で計算する。
    """
    bt = bet_type if isinstance(bet_type, BetType) else parse_bet_type(str(bet_type))
    if bt not in SUPPORTED_EV_BET_TYPES:
        raise ValueError("期待値計算（get_bet_ev）で対応している券種は place（複勝）と wide（ワイド）のみです。")

    if not isinstance(horses, (list, tuple)) or not all(isinstance(h, int) and not isinstance(h, bool) for h in horses):
        raise ValueError("horses は馬番（整数）の配列で指定してください。")
    if len(horses) != bt.size:
        raise ValueError(f"{bt.label} は馬番を {bt.size} 頭指定してください（現在: {len(horses)} 頭）。")
    if len(set(horses)) != len(horses):
        raise ValueError("horses に同じ馬番が重複しています。")

    if odds is not None:
        if not isinstance(odds, (int, float)) or isinstance(odds, bool) or math.isnan(odds) or math.isinf(odds) or odds <= 0:
            raise ValueError("odds は正の数で指定してください。")
        odds = float(odds)
    if odds_max is not None:
        if odds is None:
            raise ValueError("odds_max を指定する場合は odds（下限オッズ）も指定してください。")
        if not isinstance(odds_max, (int, float)) or isinstance(odds_max, bool) or math.isnan(odds_max) or math.isinf(odds_max) or odds_max < odds:
            raise ValueError("odds_max は odds 以上の数で指定してください。")
        odds_max = float(odds_max)

    if initial_field_size is not None:
        if not isinstance(initial_field_size, int) or isinstance(initial_field_size, bool) or initial_field_size <= 0:
            raise ValueError("initial_field_size は正の整数で指定してください。")

    scratched_set = set(scratched_horses or ())
    for h in horses:
        if h in scratched_set:
            raise ValueError(f"指定された馬番 {h} は取消・除外馬に含まれています。")

    norm_probs, normalized, raw_sum = normalize_win_probs(win_probs, scratched=scratched_set)
    for h in horses:
        if h not in norm_probs:
            raise ValueError(f"指定された馬番 {h} は対象レースの予測データに存在しません。")

    runner_count = len(norm_probs)
    if initial_field_size is not None:
        if initial_field_size < runner_count:
            raise ValueError(
                f"initial_field_size（{initial_field_size}）は実出走頭数（{runner_count}）以上で指定してください。"
            )
        payout_field_size = initial_field_size
        payout_field_size_source = "explicit"
    else:
        # 発売開始時頭数が明示されない場合は、取消除外前の総頭数（予測 CSV の全馬数）を発売開始時頭数とみなす
        payout_field_size = len(win_probs)
        payout_field_size_source = "win_probs_total"

    norm_horses = list(normalize_horses(bt, horses))
    combo = combination_key(bt, norm_horses)
    scratched_excluded = sorted(scratched_set & set(win_probs))

    base: dict[str, Any] = {
        "bet_type": bt.code,
        "bet_type_label": bt.label,
        "horses": norm_horses,
        "combination": combo,
        "runner_count": runner_count,
        "payout_field_size": payout_field_size,
        "payout_field_size_source": payout_field_size_source,
        "method": "plackett_luce_from_p_win",
        "probability_source": None,
        "probability_source_reason": None,
        "normalized": normalized,
        "raw_p_win_sum": round(raw_sum, 6),
        "scratched_excluded": scratched_excluded,
    }

    if payout_field_size_source == "explicit":
        field_size_note = f"払戻頭数・発売有無は指定された発売開始時頭数（{payout_field_size}頭）基準で判定しています。"
    else:
        field_size_note = (
            f"払戻頭数・発売有無は取消除外前の総頭数（{payout_field_size}頭）を発売開始時頭数とみなして判定しています"
            "（発売開始前の取消がある場合は initial_field_size を明示指定してください）。"
        )

    notes: list[str] = []

    if bt is BetType.PLACE:
        paid = place_paid_slots(payout_field_size)
        base["place_paid_count"] = paid
        if paid == 0:
            base["method"] = None
            base["probability_source"] = None
            base["probability_source_reason"] = "not_sold"
            notes.append(field_size_note)
            notes.append(
                f"発売開始時 {payout_field_size} 頭のため JRA ルール上、複勝は発売対象外（5頭以上で発売）です。"
                "確率計算は行っていません。"
            )
            return {
                **base,
                "sold": False,
                "hit_prob": None,
                "breakeven_odds": None,
                "note": " ".join(notes),
            }

        # 複勝 D 使用の 4 条件を順に検査
        use_d = False
        fallback_reason: str | None = None
        fallback_note = ""
        valid_d: dict[int, float] | None = None
        d_sum: float | None = None

        if place_prob_format != "D":
            if place_prob_format is None:
                fallback_reason = "place_d_not_provided"
                fallback_note = (
                    "校正済み複勝確率 D が渡されていないため、"
                    "各馬のモデル勝率 p_win からの Plackett-Luce（Harville）近似にフォールバックしました。"
                )
            else:
                fallback_reason = "legacy_csv_no_p_place_raw"
                fallback_note = (
                    "旧形式CSV（p_place_raw 列なし）のため CSV の p_place は未校正の生値であり、"
                    "D 値は使わず各馬のモデル勝率 p_win からの Plackett-Luce（Harville）近似にフォールバックしました。"
                )
        else:
            valid_d = _validate_place_d_probs(win_probs, place_probs)
            if valid_d is None:
                fallback_reason = "invalid_d_values"
                fallback_note = (
                    "新形式CSVですが、全馬の p_place（D 値）に欠損・非有限または 0〜1 の範囲外の値が含まれるため、"
                    "D 値は使わず各馬のモデル勝率 p_win からの Plackett-Luce（Harville）近似にフォールバックしました。"
                )
            elif scratched_excluded:
                fallback_reason = "scratched_after_csv"
                scratched_str = ", ".join(str(n) for n in scratched_excluded)
                fallback_note = (
                    f"予測CSV生成後の取消・除外（馬番 {scratched_str}）があり CSV の D 値は取消馬の確率質量を含んだまま古いため、"
                    "D 値は使わず取消除外後の実出走馬の p_win からの Plackett-Luce（Harville）近似にフォールバックしました。"
                )
            else:
                d_sum = sum(valid_d.values())
                if abs(d_sum - paid) > PLACE_D_SUM_TOLERANCE:
                    fallback_reason = "k_mismatch"
                    effective_top_k_preview = min(paid, runner_count)
                    fallback_note = (
                        f"CSV の D 値合計（{d_sum:.4f}）が発売開始時頭数（{payout_field_size}頭）基準の"
                        f"払戻頭数 k={paid} と許容誤差（{PLACE_D_SUM_TOLERANCE}）を超えて不一致のため、"
                        f"D 値は使わず各馬のモデル勝率 p_win からの Plackett-Luce（Harville）近似（{effective_top_k_preview}着払い）にフォールバックしました。"
                    )
                else:
                    use_d = True

        if use_d:
            assert valid_d is not None
            base["method"] = "model_place_D_from_csv"
            base["probability_source"] = "model_D"
            base["probability_source_reason"] = "d_format_csv"
            prob = valid_d[norm_horses[0]]
            notes.append(PLACE_D_NOTE)
            notes.append(NEWCOMER_UNCERTAINTY_NOTE)
            notes.append(field_size_note)
            if paid == 2:
                notes.append(f"発売開始時 {payout_field_size} 頭（5〜7頭）のため JRA ルールに従い 2 着払いとして評価しました。")
            elif payout_field_size != runner_count:
                notes.append(
                    f"取消後の実出走は {runner_count} 頭ですが、発売開始時 {payout_field_size} 頭基準のため"
                    f" {paid} 着払いとして評価しました。"
                )
        else:
            assert fallback_reason is not None
            base["method"] = "plackett_luce_from_p_win"
            base["probability_source"] = "plackett_luce_fallback"
            base["probability_source_reason"] = fallback_reason
            effective_top_k = min(paid, runner_count)
            prob = pl_place_probabilities(norm_probs, top_k=effective_top_k)[norm_horses[0]]
            notes.append(fallback_note)
            notes.append(PL_PLACE_BIAS_NOTE)
            notes.append(NEWCOMER_UNCERTAINTY_NOTE)
            notes.append(field_size_note)
            if normalized:
                notes.append(f"有効馬の勝率合計が {raw_sum:.6f} だったため合計 1.0 に正規化して計算しました。")
            if paid == 2:
                notes.append(f"発売開始時 {payout_field_size} 頭（5〜7頭）のため JRA ルールに従い 2 着払いとして計算しました。")
            elif payout_field_size != runner_count:
                notes.append(
                    f"取消後の実出走は {runner_count} 頭ですが、発売開始時 {payout_field_size} 頭基準のため"
                    f" {paid} 着払いのまま出走 {runner_count} 頭で確率を算出しました。"
                )
    else:
        if payout_field_size < 4:
            base["method"] = None
            base["probability_source"] = None
            base["probability_source_reason"] = "not_sold"
            notes.append(field_size_note)
            notes.append(
                f"発売開始時 {payout_field_size} 頭のため JRA ルール上、ワイドは発売対象外（4頭以上で発売）です。"
                "確率計算は行っていません。"
            )
            return {
                **base,
                "sold": False,
                "hit_prob": None,
                "breakeven_odds": None,
                "note": " ".join(notes),
            }
        base["method"] = "plackett_luce_from_p_win"
        base["probability_source"] = "plackett_luce"
        base["probability_source_reason"] = "wide_pl_only"
        prob = pl_wide_probability(norm_probs, norm_horses[0], norm_horses[1])
        notes.append(WIDE_PL_NOTE)
        notes.append(NEWCOMER_UNCERTAINTY_NOTE)
        notes.append(field_size_note)
        if normalized:
            notes.append(f"有効馬の勝率合計が {raw_sum:.6f} だったため合計 1.0 に正規化して計算しました。")
        if payout_field_size != runner_count:
            notes.append(
                f"取消後の実出走は {runner_count} 頭ですが、発売開始時 {payout_field_size} 頭基準で発売ありとし、"
                f"出走 {runner_count} 頭で確率を算出しました。"
            )

    breakeven = round(1.0 / prob, 3) if prob > 0.0 else None
    if prob == 0.0:
        if base["probability_source"] == "model_D":
            notes.append("対象馬の校正済み複勝確率 D が 0 のため、的中確率は 0・損益分岐オッズは算出不可です。")
        else:
            notes.append("対象馬のモデル勝率が 0 のため、PL 的中確率は 0・損益分岐オッズは算出不可です。")

    result: dict[str, Any] = {
        **base,
        "sold": True,
        "hit_prob": round(prob, 6),
        "breakeven_odds": breakeven,
    }

    if odds is not None:
        ev_low = round(prob * odds, 4)
        if odds_max is not None:
            ev_high = round(prob * odds_max, 4)
            result["odds_min"] = odds
            result["odds_max"] = odds_max
            result["expected_value"] = ev_low
            result["expected_value_min"] = ev_low
            result["expected_value_max"] = ev_high
            result["positive_ev"] = ev_low > 1.0
            notes.append("幅オッズが指定されたため、下限オッズ基準の期待値を expected_value（および min/max）に返しています。")
        else:
            result["odds"] = odds
            result["expected_value"] = ev_low
            result["positive_ev"] = ev_low > 1.0

    result["note"] = " ".join(notes)
    return result
