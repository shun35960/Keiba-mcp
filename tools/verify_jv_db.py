#!/usr/bin/env python3
"""JV-Data PostgreSQL 読み取り・予測CSV・期待値ツールの実データ検証スクリプト（SELECT 専用）。

リポジトリには個人パスやホスト別名を持たず、CLI 引数または config.toml（--config）から設定を受ける。
投票系・書き込み系には一切触れない。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

# リポジトリルートを import パスに追加
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import AppConfig, GuardConfig, JvDbConfig, ModelConfig, load_config  # noqa: E402
from data.base import DataSource  # noqa: E402
from data.jv_db import JvDbReader  # noqa: E402
from data.model_predictions import ModelPredictionSource  # noqa: E402
from db import Database  # noqa: E402
from models import JST, BetType, Race, RaceResult  # noqa: E402
from server import KeibaService  # noqa: E402
from voter.dry_run import DryRunVoter  # noqa: E402


class _NoCallDataSource(DataSource):
    """検証中に意図しない JRA アクセスが発生しないことを保証するガード。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_races(self, race_date: date, course: str | None = None) -> list[Race]:
        self.calls.append(f"get_races({race_date}, {course})")
        raise AssertionError("意図しない JRA アクセスが発生しました")

    def get_race(self, race_id: str) -> Race | None:
        self.calls.append(f"get_race({race_id})")
        raise AssertionError("意図しない JRA アクセスが発生しました")

    def get_odds(self, race_id: str, bet_type: BetType) -> dict[str, float]:
        raise AssertionError("意図しない JRA アクセスが発生しました")

    def get_result(self, race_id: str) -> RaceResult | None:
        raise AssertionError("意図しない JRA アクセスが発生しました")


def _build_configs(args: argparse.Namespace) -> tuple[JvDbConfig, ModelConfig]:
    if args.config:
        app = load_config(args.config)
        jv = app.jv_db
        mc = app.model
    else:
        jv = JvDbConfig(enabled=True)
        mc = ModelConfig()

    jv = JvDbConfig(
        enabled=True,
        host=args.host or jv.host,
        port=args.port or jv.port,
        connect_timeout_sec=jv.connect_timeout_sec,
        tunnel_script=Path(args.tunnel_script).expanduser() if args.tunnel_script else jv.tunnel_script,
        ssh_host=args.ssh_host or jv.ssh_host,
        ssh_config=Path(args.ssh_config).expanduser() if args.ssh_config else jv.ssh_config,
        remote_env_path=args.remote_env_path or jv.remote_env_path,
    )
    mc = ModelConfig(
        predictions_dir=Path(args.predictions_dir).expanduser() if args.predictions_dir else mc.predictions_dir,
        infer_command_hint=mc.infer_command_hint,
    )
    return jv, mc


def main() -> int:
    parser = argparse.ArgumentParser(description="JV-Data DB・予測CSV・期待値ツールの実データ読み取り検証")
    parser.add_argument("--config", type=str, default="", help="設定ファイルパス（任意）")
    parser.add_argument("--host", type=str, default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--tunnel-script", type=str, default="")
    parser.add_argument("--ssh-host", type=str, default="")
    parser.add_argument("--ssh-config", type=str, default="")
    parser.add_argument("--remote-env-path", type=str, default="")
    parser.add_argument("--predictions-dir", type=str, default="")
    parser.add_argument("--date", type=str, default="2026-12-20", help="実在確認する開催日（YYYY-MM-DD）")
    parser.add_argument("--course", type=str, default="HANSHIN", help="競馬場コードまたは日本語名")
    parser.add_argument("--race-number", type=int, default=11, help="レース番号（1〜12）")
    parser.add_argument("--future-date", type=str, default="2026-12-27", help="DB未登録確認する未来日")
    parser.add_argument("--place-odds", type=float, default=1.8, help="複勝EV検証用の仮オッズ")
    parser.add_argument("--wide-odds", type=float, default=4.5, help="ワイドEV検証用の仮オッズ")
    parser.add_argument("--wide-odds-max", type=float, default=5.2, help="ワイドEV検証用の仮上限オッズ")
    args = parser.parse_args()

    jv_cfg, model_cfg = _build_configs(args)
    no_jra = _NoCallDataSource()
    dummy_cfg = AppConfig(
        guard=GuardConfig(500, 1000, 3000, 100, frozenset({11})),
        data_source="jra",
        dummy_instant_results=False,
        voter_mode="dry_run",
        db_path=Path(":memory:"),
        jv_db=jv_cfg,
        model=model_cfg,
    )
    svc = KeibaService(
        config=dummy_cfg,
        data=no_jra,
        voter=DryRunVoter(),
        db=Database(":memory:"),
        clock=lambda: datetime.now(JST),
        jv_db=JvDbReader(jv_cfg),
        model_predictions=ModelPredictionSource(model_cfg.predictions_dir, infer_command_hint=model_cfg.infer_command_hint),
    )

    report: dict[str, Any] = {}
    try:
        # 1. 実在レース（近走4件）
        t0 = time.perf_counter()
        card4 = svc.get_race_card(args.date, args.course, args.race_number)
        t_card4 = round(time.perf_counter() - t0, 3)

        # 2. 同レース全走（past_count=-1）
        t0 = time.perf_counter()
        card_all = svc.get_race_card(args.date, args.course, args.race_number, past_count=-1)
        t_card_all = round(time.perf_counter() - t0, 3)

        race_dict = card4["races"][0] if card4["races"] else None
        race_id = race_dict["race_id"] if race_dict else ""

        report["race_card_4past"] = {
            "elapsed_sec": t_card4,
            "source": card4.get("source"),
            "in_db": card4.get("in_db"),
            "data_created_date": card4.get("data_created_date"),
            "data_kubun": card4.get("data_kubun"),
            "race_id": race_id,
            "name": race_dict["name"] if race_dict else "",
            "grade": race_dict.get("grade", "") if race_dict else "",
            "surface": race_dict["surface"] if race_dict else "",
            "distance": race_dict["distance"] if race_dict else 0,
            "post_time": race_dict["post_time"] if race_dict else "",
            "horse_count": len(race_dict["horses"]) if race_dict else 0,
            "sample_horses": [
                {
                    "number": h["number"],
                    "name": h["name"],
                    "jockey": h.get("jockey", ""),
                    "trainer": h.get("trainer", ""),
                    "sex_age": h.get("sex_age", ""),
                    "weight": h.get("weight"),
                    "past_count": len(h.get("past_races", [])),
                    "latest_past": h["past_races"][0] if h.get("past_races") else None,
                }
                for h in (race_dict["horses"][:3] if race_dict else [])
            ],
            "all_past_elapsed_sec": t_card_all,
            "max_past_runs_in_all_mode": max(
                (len(h.get("past_races", [])) for h in (card_all["races"][0]["horses"] if card_all["races"] else [])),
                default=0,
            ),
        }

        # 3. 未来日（DB不在確認＋JRA非アクセス確認）
        t0 = time.perf_counter()
        future_card = svc.get_race_card(args.future_date)
        t_future = round(time.perf_counter() - t0, 3)
        report["future_date_check"] = {
            "date": args.future_date,
            "elapsed_sec": t_future,
            "source": future_card.get("source"),
            "in_db": future_card.get("in_db"),
            "race_count": len(future_card.get("races", [])),
            "note": future_card.get("note", ""),
            "jra_calls": list(no_jra.calls),
        }

        # 4. モデル予測（存在する日＋存在しない日）＋ DB との馬番・馬名突き合わせ
        if race_id:
            pred = svc.get_model_predictions(race_id)
            report["model_predictions"] = {
                "race_id": race_id,
                "available": pred.get("available"),
                "model_version": pred.get("model_version"),
                "horse_count": pred.get("horse_count"),
                "bataiju_missing": pred.get("bataiju_missing"),
                "baba_missing": pred.get("baba_missing"),
                "top3": sorted(pred.get("horses", []), key=lambda h: h.get("rank_win") or 999)[:3],
            }

            if pred.get("available") and race_dict:
                db_pairs = [(h["number"], h["name"]) for h in race_dict["horses"]]
                csv_pairs = [(h["number"], h["name"]) for h in pred["horses"]]
                report["db_vs_csv_match"] = {
                    "db_count": len(db_pairs),
                    "csv_count": len(csv_pairs),
                    "exact_match": db_pairs == csv_pairs,
                    "db_only": sorted(set(db_pairs) - set(csv_pairs)),
                    "csv_only": sorted(set(csv_pairs) - set(db_pairs)),
                }

                # 5. EVツール実例（勝率1位の複勝、1位-2位のワイド）
                top_horses = sorted(pred["horses"], key=lambda h: h["rank_win"])
                h1_num = top_horses[0]["number"]
                h2_num = top_horses[1]["number"]
                report["ev_place_example"] = svc.get_bet_ev(
                    race_id, "place", [h1_num], odds=args.place_odds
                )
                report["ev_wide_example"] = svc.get_bet_ev(
                    race_id, "wide", [h1_num, h2_num], odds=args.wide_odds, odds_max=args.wide_odds_max
                )

            future_rid = f"{args.future_date.replace('-', '')}-NAKAYAMA-11"
            pred_missing = svc.get_model_predictions(future_rid)
            report["model_predictions_missing_day"] = {
                "race_id": future_rid,
                "available": pred_missing.get("available"),
                "reason": pred_missing.get("reason"),
                "infer_command_hint": pred_missing.get("infer_command_hint"),
                "note": pred_missing.get("note"),
            }
    finally:
        if svc.jv_db is not None:
            svc.jv_db.close()
        svc.db.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
