"""Plackett-Luce（Harville）近似による複勝・ワイドの的中確率・損益分岐オッズ・期待値計算。

純粋関数で構成し、DB やファイルに依存せず単体テストできる。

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

PL_APPROX_NOTE = (
    "Plackett-Luce（Harville）近似で各馬のモデル勝率 p_win から算出した確率です"
    "（モデルの直接出力である複勝率 p_place とは別計算）。"
    "新馬戦など過去走の無いレースでは予測の不確実性・幅が大きくなります。"
)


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


def evaluate_bet_ev(
    *,
    win_probs: dict[int, float],
    bet_type: str | BetType,
    horses: list[int] | tuple[int, ...],
    odds: float | None = None,
    odds_max: float | None = None,
    scratched_horses: list[int] | set[int] | None = None,
    initial_field_size: int | None = None,
) -> dict[str, Any]:
    """勝率辞書から複勝・ワイドの PL 的中確率・損益分岐オッズ・期待値を計算する。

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

    base: dict[str, Any] = {
        "bet_type": bt.code,
        "bet_type_label": bt.label,
        "horses": norm_horses,
        "combination": combo,
        "runner_count": runner_count,
        "payout_field_size": payout_field_size,
        "payout_field_size_source": payout_field_size_source,
        "method": "plackett_luce_from_p_win",
        "normalized": normalized,
        "raw_p_win_sum": round(raw_sum, 6),
        "scratched_excluded": sorted(scratched_set & set(win_probs)),
    }

    notes: list[str] = [PL_APPROX_NOTE]
    if payout_field_size_source == "explicit":
        notes.append(f"払戻頭数・発売有無は指定された発売開始時頭数（{payout_field_size}頭）基準で判定しています。")
    else:
        notes.append(
            f"払戻頭数・発売有無は取消除外前の総頭数（{payout_field_size}頭）を発売開始時頭数とみなして判定しています"
            "（発売開始前の取消がある場合は initial_field_size を明示指定してください）。"
        )
    if normalized:
        notes.append(f"有効馬の勝率合計が {raw_sum:.6f} だったため合計 1.0 に正規化して計算しました。")

    if bt is BetType.PLACE:
        paid = place_paid_slots(payout_field_size)
        base["place_paid_count"] = paid
        if paid == 0:
            notes.append(f"発売開始時 {payout_field_size} 頭のため JRA ルール上、複勝は発売対象外（5頭以上で発売）です。")
            return {
                **base,
                "sold": False,
                "hit_prob": None,
                "breakeven_odds": None,
                "note": " ".join(notes),
            }
        effective_top_k = min(paid, runner_count)
        prob = pl_place_probabilities(norm_probs, top_k=effective_top_k)[norm_horses[0]]
        if paid == 2:
            notes.append(f"発売開始時 {payout_field_size} 頭（5〜7頭）のため JRA ルールに従い 2 着払いとして計算しました。")
        elif payout_field_size != runner_count:
            notes.append(
                f"取消後の実出走は {runner_count} 頭ですが、発売開始時 {payout_field_size} 頭基準のため"
                f" {paid} 着払いのまま出走 {runner_count} 頭で確率を算出しました。"
            )
    else:
        if payout_field_size < 4:
            notes.append(f"発売開始時 {payout_field_size} 頭のため JRA ルール上、ワイドは発売対象外（4頭以上で発売）です。")
            return {
                **base,
                "sold": False,
                "hit_prob": None,
                "breakeven_odds": None,
                "note": " ".join(notes),
            }
        prob = pl_wide_probability(norm_probs, norm_horses[0], norm_horses[1])
        if payout_field_size != runner_count:
            notes.append(
                f"取消後の実出走は {runner_count} 頭ですが、発売開始時 {payout_field_size} 頭基準で発売ありとし、"
                f"出走 {runner_count} 頭で確率を算出しました。"
            )

    breakeven = round(1.0 / prob, 3) if prob > 0.0 else None
    if prob == 0.0:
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
