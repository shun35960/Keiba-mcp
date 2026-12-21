"""予測モデル（LightGBM v2.3 等）の出力 CSV と run.json を読むモジュール。

推論の自動実行は一切行わない（ファイルが無い場合は無い旨と推論コマンド案内を返す）。
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from models import COURSE_BY_ALPHA, canonical_race_id, parse_race_id, race_id_to_jv_id

DEFAULT_INFER_HINT_TEMPLATE = (
    "予測スクリプトで対象日の推論を実行してから再度取得してください（例: predict.py --date {date}）。"
)


def _parse_int_field(value: str | None) -> int | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_float_field(value: str | None) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    return v


def _parse_flag(value: str | None) -> bool:
    n = _parse_int_field(value)
    if n is not None:
        return n != 0
    return str(value or "").strip().lower() in ("true", "yes", "1")


def _format_infer_hint(template: str, date_str: str) -> str:
    tpl = template.strip() or DEFAULT_INFER_HINT_TEMPLATE
    if "{date}" in tpl:
        return tpl.replace("{date}", date_str)
    return f"{tpl}（対象日: {date_str}）"


def _read_model_version(run_json_path: Path) -> str:
    if not run_json_path.is_file():
        return "unknown"
    try:
        meta = json.loads(run_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(meta, dict):
        return "unknown"
    ver = meta.get("model_version")
    if isinstance(ver, str) and ver.strip():
        return ver.strip()
    model = meta.get("model")
    if isinstance(model, dict) and isinstance(model.get("model_version"), str) and model["model_version"].strip():
        return model["model_version"].strip()
    return "unknown"


@dataclass(frozen=True)
class ModelPredictionSource:
    """予測 CSV ディレクトリからレース単位のモデル予測を読み取る。"""

    predictions_dir: Path | None
    infer_command_hint: str = ""

    def get_race_predictions(self, race_id: str) -> dict[str, Any]:
        rid = canonical_race_id(race_id)  # 形式不正は ValueError
        k = parse_race_id(rid)
        if k.course not in COURSE_BY_ALPHA:
            raise ValueError(f"race_id '{race_id}' の競馬場コード '{k.course}' は JRA 10場に対応していません。")
        jv_rid = race_id_to_jv_id(rid)
        date_str = k.date.isoformat()
        course_name = COURSE_BY_ALPHA[k.course][1]
        hint = _format_infer_hint(self.infer_command_hint, date_str)

        if self.predictions_dir is None:
            return {
                "race_id": rid,
                "jv_race_id": jv_rid,
                "date": date_str,
                "available": False,
                "reason": "not_configured",
                "horses": [],
                "infer_command_hint": hint,
                "note": "モデル予測ディレクトリ（model.predictions_dir）が設定されていません。",
            }

        csv_path = self.predictions_dir / f"{date_str}_predictions.csv"
        run_json_path = self.predictions_dir / f"{date_str}_run.json"

        if not csv_path.is_file():
            return {
                "race_id": rid,
                "jv_race_id": jv_rid,
                "date": date_str,
                "available": False,
                "reason": "csv_not_found",
                "horses": [],
                "infer_command_hint": hint,
                "note": f"{date_str} の予測CSVが存在しません（推論は自動実行しません）。{hint}",
            }

        model_version = _read_model_version(run_json_path)
        matched_rows: list[dict[str, str]] = []
        target_ymd = f"{k.date:%Y%m%d}"

        with csv_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or ())
            has_p_place_raw_col = "p_place_raw" in fieldnames
            for row in reader:
                row_rid = (row.get("race_id") or "").strip()
                if row_rid == jv_rid:
                    matched_rows.append(row)
                    continue
                # race_id 列が空・形式違いの場合のフォールバック（date + course + R）
                if (
                    not row_rid
                    and (row.get("date") or "").strip() == target_ymd
                    and (row.get("course") or "").strip() == course_name
                    and _parse_int_field(row.get("R")) == k.number
                ):
                    matched_rows.append(row)

        if not matched_rows:
            return {
                "race_id": rid,
                "jv_race_id": jv_rid,
                "date": date_str,
                "available": False,
                "reason": "race_not_in_csv",
                "model_version": model_version,
                "horses": [],
                "note": (
                    f"{date_str} の予測CSVは存在しますが、レース {rid} は含まれていません"
                    "（障害レース等のモデル対象外、または該当レースなし）。"
                ),
            }

        place_probability_format = "D" if has_p_place_raw_col else "legacy_raw"
        horses: list[dict[str, Any]] = []
        for row in matched_rows:
            num = _parse_int_field(row.get("umaban"))
            p_win = _parse_float_field(row.get("p_win"))
            p_place = _parse_float_field(row.get("p_place"))
            p_place_raw = _parse_float_field(row.get("p_place_raw")) if has_p_place_raw_col else None
            rank_win = _parse_int_field(row.get("rank_win"))
            rank_place = _parse_int_field(row.get("rank_place"))
            horses.append(
                {
                    "number": num,
                    "name": (row.get("bamei") or "").strip(" \u3000"),
                    "horse_id": (row.get("horse") or "").strip(),
                    "p_win": p_win,
                    "p_place": p_place,
                    "p_place_raw": p_place_raw,
                    "rank_win": rank_win,
                    "rank_place": rank_place,
                    "bataiju_missing": _parse_flag(row.get("bataiju_missing")),
                    "baba_missing": _parse_flag(row.get("baba_missing")),
                }
            )

        horses.sort(key=lambda h: (h["number"] is None, h["number"] or 0))
        first = matched_rows[0]
        bataiju_missing_count = sum(1 for h in horses if h["bataiju_missing"])
        bataiju_missing = bataiju_missing_count > 0
        baba_missing = any(h["baba_missing"] for h in horses)
        data_kubun = (first.get("data_kubun") or "").strip()
        shusso_tosu = _parse_int_field(first.get("shusso_tosu"))
        distance = _parse_int_field(first.get("kyori"))
        surface = (first.get("surface") or "").strip()

        notes: list[str] = []
        if bataiju_missing:
            notes.append(f"馬体重欠損あり（{bataiju_missing_count}/{len(horses)}頭。事前推論時の値）。")
        if baba_missing:
            notes.append("馬場状態欠損あり（推論時点で未発表）。")
        if place_probability_format == "D":
            notes.append(
                "p_win はレース内勝率（合計≒1）、p_place は校正済みD（PLと再正規化別モデルの単純平均、"
                "レース内合計≒払戻頭数k）、p_place_raw は未校正の生値のため額面どおり読まないでください。"
            )
        else:
            notes.append(
                "p_win はレース内勝率（合計≒1）、p_place は未校正の生値のため額面どおり読まないでください。"
                "複勝EVはPLフォールバックになります。"
            )

        return {
            "race_id": rid,
            "jv_race_id": jv_rid,
            "date": date_str,
            "course": k.course,
            "course_name": course_name,
            "race_number": k.number,
            "surface": surface,
            "distance": distance,
            "shusso_tosu": shusso_tosu,
            "horse_count": len(horses),
            "model_version": model_version,
            "data_kubun": data_kubun,
            "place_probability_format": place_probability_format,
            "bataiju_missing": bataiju_missing,
            "bataiju_missing_count": bataiju_missing_count,
            "baba_missing": baba_missing,
            "available": True,
            "horses": horses,
            "note": " ".join(notes),
        }
