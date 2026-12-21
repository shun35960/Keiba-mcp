#!/usr/bin/env python3
"""本番 JRA HTTP キャッシュ（読み取り専用 mode=ro）＋実 DB（SELECT 専用）で
複数レース経路の today_diff（馬場状態・騎手変更）をネットワーク無しで再確認するスクリプト。

- 本番キャッシュには ``mode=ro`` で接続し、一切書き込まない。
- HTTP 層はメモリ上の ``httpx.MockTransport`` に差し替えるため、JRA サイトへの実アクセスは 0 回。
- 秘密値・個人パス・ホスト別名は一切埋め込まない（すべて CLI 引数または ``--config`` で渡す）。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import AppConfig, GuardConfig, JvDbConfig, ModelConfig, load_config  # noqa: E402
from data.jv_db import JvDbReader  # noqa: E402
from data.scraper import JraDataSource, JraFetcher  # noqa: E402
from db import Database  # noqa: E402
from models import JST  # noqa: E402
from server import KeibaService  # noqa: E402
from voter.dry_run import DryRunVoter  # noqa: E402

_DRL00_KEY_RE = re.compile(r"^/JRADB/accessD\.html\?(pw01drl00\d{2}\d{4}\d{2}\d{2}(\d{8})/[0-9A-F]{2})$")


def _load_readonly_cache(cache_path: Path) -> dict[str, str]:
    """cache.sqlite を読み取り専用（mode=ro）で開き、全キーをメモリ辞書へ読み込む。"""
    uri = f"file:{cache_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute("SELECT key, body FROM http_cache WHERE key LIKE '/JRADB/accessD.html?%'").fetchall()
    finally:
        conn.close()
    return {k: body for k, body in rows}


def _build_index_html_for_dates(cache_pages: dict[str, str], target_ymds: set[str]) -> str:
    """対象日の当日レース一覧（pw01drl00...）リンクを束ねた開催選択ページ HTML を組み立てる。"""
    links: list[str] = []
    for key in sorted(cache_pages):
        m = _DRL00_KEY_RE.match(key)
        if m and m.group(2) in target_ymds:
            cname = m.group(1)
            links.append(f"<a onclick=\"doAction('/JRADB/accessD.html', '{cname}')\">{cname}</a>")
    return "<html><body>" + "\n".join(links) + "</body></html>"


def _build_jv_config(args: argparse.Namespace) -> JvDbConfig:
    jv = load_config(args.config).jv_db if args.config else JvDbConfig(enabled=True)
    return JvDbConfig(
        enabled=True,
        host=args.host or jv.host,
        port=args.port or jv.port,
        connect_timeout_sec=jv.connect_timeout_sec,
        tunnel_script=Path(args.tunnel_script).expanduser() if args.tunnel_script else jv.tunnel_script,
        ssh_host=args.ssh_host or jv.ssh_host,
        ssh_config=Path(args.ssh_config).expanduser() if args.ssh_config else jv.ssh_config,
        remote_env_path=args.remote_env_path or jv.remote_env_path,
    )


def _make_cache_data_source(
    cache_pages: dict[str, str], target_ymds: set[str]
) -> tuple[JraDataSource, JraFetcher, list[str]]:
    index_html = _build_index_html_for_dates(cache_pages, target_ymds)
    served_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(request.content.decode("utf-8"))
        cname = qs.get("cname", [""])[0]
        key = f"{request.url.path}?{cname}"
        served_keys.append(key)
        if key == "/JRADB/accessD.html?pw01dli00/F3":
            body = index_html
        elif key in cache_pages:
            body = cache_pages[key]
        else:
            raise AssertionError(f"キャッシュに存在しないページへのアクセスが発生しました: {key}")
        return httpx.Response(
            200,
            content=body.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
        )

    fetcher = JraFetcher(
        ":memory:",
        min_interval=0.0,
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    return JraDataSource(fetcher), fetcher, served_keys


def main() -> int:
    parser = argparse.ArgumentParser(description="読み取り専用キャッシュ＋実DBで today_diff 複数レース経路を再現検証")
    parser.add_argument("--cache-path", type=str, required=True, help="読み取り専用で開く cache.sqlite のパス")
    parser.add_argument("--dates", type=str, default="2026-12-19,2026-12-20", help="検証対象日（カンマ区切り YYYY-MM-DD）")
    parser.add_argument("--config", type=str, default="", help="設定ファイルパス（任意）")
    parser.add_argument("--host", type=str, default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--tunnel-script", type=str, default="")
    parser.add_argument("--ssh-host", type=str, default="")
    parser.add_argument("--ssh-config", type=str, default="")
    parser.add_argument("--remote-env-path", type=str, default="")
    args = parser.parse_args()

    target_dates = [date.fromisoformat(s.strip()) for s in args.dates.split(",") if s.strip()]
    target_ymds = {f"{d:%Y%m%d}" for d in target_dates}

    cache_pages = _load_readonly_cache(Path(args.cache_path).expanduser())
    jra_ds, fetcher, served_keys = _make_cache_data_source(cache_pages, target_ymds)

    jv_cfg = _build_jv_config(args)
    jv_reader = JvDbReader(jv_cfg)
    app_cfg = AppConfig(
        guard=GuardConfig(500, 1000, 3000, 100, frozenset({11})),
        data_source="jra",
        dummy_instant_results=False,
        voter_mode="dry_run",
        db_path=Path(":memory:"),
        jv_db=jv_cfg,
        model=ModelConfig(),
    )

    current_day = [target_dates[0]]
    svc = KeibaService(
        config=app_cfg,
        data=jra_ds,
        voter=DryRunVoter(),
        db=Database(":memory:"),
        clock=lambda: datetime.combine(current_day[0], time(14, 0), tzinfo=JST),
        jv_db=jv_reader,
    )

    report: dict[str, Any] = {
        "real_jra_network_requests": 0,
        "cache_mode": "ro",
        "dates": [d.isoformat() for d in target_dates],
        "multi_race_all": {},
        "multi_race_11r_batch": {},
        "hanshin_11r_check": {},
    }

    try:
        total_races = 0
        total_with_cond = 0
        total_jockey_changes = 0
        total_notation_diffs = 0
        course_surface_table: dict[str, dict[str, Any]] = {}

        for d in target_dates:
            current_day[0] = d
            before_n = len(served_keys)
            card = svc.get_race_card(d.isoformat(), today_diff=True)
            used_keys = served_keys[before_n:]
            td = card["today_diff"]
            races = card["races"]

            with_cond = sum(1 for r in races if r.get("track_condition"))
            total_races += len(races)
            total_with_cond += with_cond

            source_counts: dict[str, int] = defaultdict(int)
            day_jockey_changes: list[dict[str, Any]] = []
            day_notation_diffs = 0
            for r in races:
                rid = r["race_id"]
                diff = td["diffs"].get(rid, {})
                source_counts[diff.get("track_condition_source", "none")] += 1
                for jc in diff.get("jockey_changes", []):
                    day_jockey_changes.append({"race_id": rid, **jc})
                day_notation_diffs += len(diff.get("jockey_notation_diffs", []))

                cs_key = f"{d.isoformat()} {r['course_name']} {r['surface']}"
                entry = course_surface_table.setdefault(cs_key, {"races": 0, "conditions": set()})
                entry["races"] += 1
                entry["conditions"].add(r.get("track_condition", ""))

            total_jockey_changes += len(day_jockey_changes)
            total_notation_diffs += day_notation_diffs

            report["multi_race_all"][d.isoformat()] = {
                "status": td["status"],
                "races_total": len(races),
                "track_condition_obtained": with_cond,
                "track_condition_missing": td["track_condition_missing"],
                "track_condition_sources": dict(source_counts),
                "jockey_changes_count": len(day_jockey_changes),
                "jockey_notation_diffs_count": day_notation_diffs,
                "cache_pages_read": len(used_keys),
                "detail_pages_read": sum(1 for k in used_keys if "pw01dde" in k),
            }

            # 全場11R一括（週次ジョブ想定）
            before_11 = len(served_keys)
            card11 = svc.get_race_card(d.isoformat(), race_number=11, today_diff=True)
            used_11 = served_keys[before_11:]
            td11 = card11["today_diff"]
            report["multi_race_11r_batch"][d.isoformat()] = {
                "status": td11["status"],
                "races": [
                    {
                        "race_id": r["race_id"],
                        "course_name": r["course_name"],
                        "surface": r["surface"],
                        "track_condition": r.get("track_condition", ""),
                        "source": td11["diffs"][r["race_id"]]["track_condition_source"],
                    }
                    for r in card11["races"]
                ],
                "cache_pages_read": len(used_11),
            }

            # 12/20 阪神 11R の詳細確認（複数レース経路＋単一レース詳細経路）
            if d == date(2026, 12, 20):
                rid_h11 = "20261220-HANSHIN-11"
                multi_h11_diff = td["diffs"].get(rid_h11, {})
                single_h11 = svc.get_race_card("2026-12-20", "HANSHIN", 11, today_diff=True)
                single_h11_diff = single_h11["today_diff"]["diffs"].get(rid_h11, {})
                report["hanshin_11r_check"] = {
                    "race_id": rid_h11,
                    "multi_race_path": {
                        "track_condition": multi_h11_diff.get("track_condition"),
                        "track_condition_source": multi_h11_diff.get("track_condition_source"),
                        "jockey_changes_count": len(multi_h11_diff.get("jockey_changes", [])),
                        "jockey_changes": multi_h11_diff.get("jockey_changes", []),
                        "jockey_notation_diffs_count": len(multi_h11_diff.get("jockey_notation_diffs", [])),
                        "jockey_notation_diffs": multi_h11_diff.get("jockey_notation_diffs", []),
                    },
                    "single_race_detail_path": {
                        "track_condition": single_h11_diff.get("track_condition"),
                        "track_condition_source": single_h11_diff.get("track_condition_source"),
                        "jockey_changes_count": len(single_h11_diff.get("jockey_changes", [])),
                        "jockey_changes": single_h11_diff.get("jockey_changes", []),
                        "jockey_notation_diffs_count": len(single_h11_diff.get("jockey_notation_diffs", [])),
                        "jockey_notation_diffs": single_h11_diff.get("jockey_notation_diffs", []),
                    },
                }

        report["summary"] = {
            "races_total": total_races,
            "track_condition_obtained": total_with_cond,
            "jockey_changes_total": total_jockey_changes,
            "jockey_notation_diffs_total": total_notation_diffs,
            "course_surface_conditions": {
                k: {"races": v["races"], "conditions": sorted(v["conditions"])}
                for k, v in sorted(course_surface_table.items())
            },
        }
    finally:
        fetcher.close()
        jv_reader.close()
        svc.db.close()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
