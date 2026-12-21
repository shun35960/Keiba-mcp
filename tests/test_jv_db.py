"""JV-Data PostgreSQL 出馬表リーダー・race_id 対応・当日差分マージの単体テスト（ネットワーク無し）。"""

from __future__ import annotations

import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from config import JvDbConfig, load_config
from data.base import DataSource
from data.jv_db import (
    ENTRY_DATA_KUBUN,
    JvDbConnectionError,
    JvDbReader,
    SQL_ENTRIES_FOR_RACES,
    SQL_RACES_BY_DATE,
    build_horse,
    build_past_race,
    build_race,
    classify_jockey_diff,
    decode_baba,
    decode_grade,
    decode_horse_weight,
    decode_past_place,
    decode_race_class,
    decode_sex_age,
    decode_surface,
    decode_weather,
    format_kohan_3f,
    format_soha_time,
    format_time_sa,
    format_winner_or_second,
    merge_today_diff,
    pick_track_condition,
    strip_jv_text,
)
from data.jra_parse import parse_meeting_track_conditions, parse_race_cards, pick_meeting_track_condition
from data.scraper import FetchError, JraDataSource, JraFetcher
from db import Database
from mcp.client.client import Client
from models import (
    COURSE_BY_ALPHA,
    COURSE_CODES,
    JST,
    BetType,
    Horse,
    PastRace,
    Race,
    RaceResult,
    course_to_code,
    jv_id_to_race_id,
    normalize_course_alpha,
    race_id_to_jv_id,
)
from server import INSTRUCTIONS, KeibaService, create_server
from tests.conftest import Clock, make_config
from voter.dry_run import DryRunVoter


# ------------------------------------------------------------------
# 1. 競馬場コード・race_id 対応表（1か所管理の検証）
# ------------------------------------------------------------------


def test_course_code_round_trip_all_10_jra_courses():
    assert len(COURSE_CODES) == 10
    for code, (alpha, jp_name) in COURSE_CODES.items():
        assert normalize_course_alpha(code) == alpha
        assert normalize_course_alpha(str(int(code))) == alpha
        assert normalize_course_alpha(alpha.lower()) == alpha
        assert normalize_course_alpha(jp_name) == alpha
        assert normalize_course_alpha(jp_name + "競馬場") == alpha
        assert course_to_code(jp_name) == code
        assert course_to_code(alpha) == code
        rid = f"20261220-{alpha}-11"
        jv = race_id_to_jv_id(rid)
        assert jv == f"20261220{code}11"
        assert jv_id_to_race_id(jv) == rid


def test_course_code_unknown_and_invalid_ids():
    assert normalize_course_alpha("UNKNOWN") is None
    assert course_to_code("架空場") is None
    with pytest.raises(ValueError):
        race_id_to_jv_id("20261220-UNKNOWN-11")
    with pytest.raises(ValueError):
        jv_id_to_race_id("202612209911")
    with pytest.raises(ValueError):
        jv_id_to_race_id("202612200999")
    with pytest.raises(ValueError):
        jv_id_to_race_id("bad")


# ------------------------------------------------------------------
# 2. JV-Data コード変換・パディング除去
# ------------------------------------------------------------------


def test_jv_decoders_and_unknown_code_preservation():
    assert strip_jv_text("  ニシノテスト\u3000\u3000  ") == "ニシノテスト"
    assert decode_grade("A") == "G1"
    assert decode_grade("B") == "G2"
    assert decode_grade("C") == "G3"
    assert decode_grade("L") == "L"
    assert decode_grade("F") == "JG1"
    assert decode_grade("G") == "JG2"
    assert decode_grade("H") == "JG3"
    assert decode_grade("E") == ""
    assert decode_grade(" ") == ""

    assert decode_surface("18") == "芝"
    assert decode_surface("23") == "ダート"
    assert decode_surface("54") == "障害"
    assert decode_surface("99") == "不明(99)"  # 未知コードは生値を失わない

    assert decode_baba("1") == "良"
    assert decode_baba("2") == "稍重"
    assert decode_baba("3") == "重"
    assert decode_baba("4") == "不良"
    assert decode_baba("0") == ""
    assert decode_baba("9") == "不明(9)"

    assert pick_track_condition("18", "1", "3") == "良"
    assert pick_track_condition("23", "1", "3") == "重"
    assert pick_track_condition("54", "2", "0") == "稍重"
    assert pick_track_condition("54", "0", "4") == "不良"

    assert decode_weather("1") == "晴"
    assert decode_weather("0") == ""
    assert decode_weather("8") == "不明(8)"

    assert decode_sex_age("1", "02") == "牡2"
    assert decode_sex_age("2", "04") == "牝4"
    assert decode_sex_age("3", "06") == "セ6"
    assert decode_sex_age("9", "03") == "93"  # 未知性別コードは生値保持

    rc, fb = decode_race_class("11", "701", "3", "")
    assert rc == "2歳 新馬 馬齢"
    assert fb == "2歳新馬"
    rc2, fb2 = decode_race_class("13", "999", "1", "")
    assert rc2 == "3歳以上 オープン ハンデ"
    assert fb2 == "3歳以上オープン"

    assert decode_horse_weight("480", "+", "004") == (480, 4)
    assert decode_horse_weight("480", "-", "006") == (480, -6)
    assert decode_horse_weight("480", " ", "000") == (480, 0)
    assert decode_horse_weight("   ", " ", "   ") == (None, None)
    assert decode_horse_weight("999", " ", "   ") == (None, None)

    assert decode_past_place("02", "0") == "2着"
    assert decode_past_place("00", "4") == "中止"
    assert decode_past_place("00", "5") == "失格"
    assert format_soha_time("1595") == "1:59.5"
    assert format_soha_time("0584") == "58.4"
    assert format_soha_time("0000") == ""
    assert format_kohan_3f("341") == "34.1"
    assert format_kohan_3f("000") == ""
    assert format_time_sa("+010") == "+1.0"
    assert format_time_sa("-004") == "-0.4"
    assert format_time_sa("+000") == "0.0"
    assert format_winner_or_second("2024100001テスト勝馬\u3000\u3000", "+004") == "テスト勝馬(+0.4)"


# ------------------------------------------------------------------
# 3. フェイク接続での DB リーダー（N+1回避・未来リーク防止・近走件数・エラー区別）
# ------------------------------------------------------------------


def _sample_ra_row(
    nen: str = "2026",
    tsukihi: str = "1220",
    keibajo: str = "09",
    rnum: str = "11",
    *,
    kubun: str = "2",
    created: str = "20261219",
    name: str = "架空フューチュリティＳ\u3000\u3000",
    grade: str = "A",
    track: str = "18",
    kyori: str = "1600",
    hasso: str = "1540",
    baba_shiba: str = "0",
    baba_dirt: str = "0",
):
    return (
        nen, tsukihi, keibajo, rnum, kubun, created,
        name, "架空ＦＳ", grade,
        "11", "999", "\u3000", "3",
        kyori, track, hasso,
        "18", "00", "0", baba_shiba, baba_dirt,
    )


def _sample_se_row(
    keibajo: str = "09",
    rnum: str = "11",
    umaban: str = "01",
    ketto: str = "2024100001",
    bamei: str = "テストホースワン\u3000\u3000",
    *,
    jockey: str = "架空太郎\u3000",
    trainer: str = "架空調教\u3000",
    futan: str = "560",
    bataiju: str = "   ",
    fugo: str = " ",
    sa: str = "   ",
    ijo: str = "0",
):
    return (
        keibajo, rnum, "2", "20261219",
        "1", umaban, ketto, bamei,
        "1", "02", futan, jockey, trainer,
        bataiju, fugo, sa, ijo, "0000", "00",
        "テスト父\u3000", "テスト母\u3000", "テスト母父\u3000",
    )


def _sample_past_row(ketto: str, nen: str, tsukihi: str, chakujun: str = "02", keibajo: str = "05"):
    return (
        ketto, nen, tsukihi, keibajo, "09",
        f"前走テスト{tsukihi}\u3000", "11", "005", "",
        "1800", "17", "1", "0",
        "12", "12",
        chakujun, "0", "03", "架空太郎\u3000", "550",
        "1475", "+002", "460",
        "00", "04", "04", "03",
        "342", "2024199999テスト勝馬\u3000",
    )


class FakeCursor:
    def __init__(self, responses: list[list[tuple[Any, ...]]], log: list[tuple[str, tuple[Any, ...]]]):
        self._responses = responses
        self._log = log
        self._current: list[tuple[Any, ...]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        # 読み取り専用チェック: SELECT 以外の SQL が来たら即失敗させる
        assert sql.lstrip().upper().startswith("SELECT "), f"Non-SELECT SQL detected: {sql}"
        self._log.append((sql, params))
        self._current = self._responses.pop(0) if self._responses else []

    def fetchall(self):
        return list(self._current)


class FakeConn:
    def __init__(self, responses: list[list[tuple[Any, ...]]]):
        self._responses = list(responses)
        self.queries: list[tuple[str, tuple[Any, ...]]] = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return FakeCursor(self._responses, self.queries)

    def close(self):
        self.closed = True


def test_jv_db_reader_fetches_card_with_past_and_blocks_future_leak():
    # 対象日 2026-12-20。近走には 2026-12-20 当日分・2026-12-27 未来分も混ぜてリーク防止を検証
    pasts = [
        _sample_past_row("2024100001", "2026", "1227", "01"),  # 未来 → 除外されるべき
        _sample_past_row("2024100001", "2026", "1220", "01"),  # 当日 → 除外されるべき
        _sample_past_row("2024100001", "2026", "1108", "02"),
        _sample_past_row("2024100001", "2026", "1010", "01"),
        _sample_past_row("2024100001", "2026", "0905", "04"),
        _sample_past_row("2024100001", "2026", "0801", "03"),
        _sample_past_row("2024100001", "2026", "0701", "05"),
    ]
    conn = FakeConn([
        [_sample_ra_row()],
        [_sample_se_row("09", "11", "01", "2024100001"), _sample_se_row("09", "11", "02", "2024100002", "テストホースツー")],
        pasts,
    ])
    reader = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn)

    res = reader.get_race_cards(date(2026, 12, 20), "阪神", 11, past_count=4)
    assert res.in_db is True
    assert res.data_created_date == "2026-12-19"
    assert res.data_kubun == ("2",)
    assert len(conn.queries) == 3  # N+1 ではなく最大3クエリ（RA, SE+UM, 過去走まとめ1回）
    assert conn.closed is True

    (race,) = res.races
    assert race.race_id == "20261220-HANSHIN-11"
    assert (race.course, race.course_name, race.grade, race.surface, race.distance) == ("HANSHIN", "阪神", "G1", "芝", 1600)
    assert race.post_time == datetime(2026, 12, 20, 15, 40, tzinfo=JST)
    assert len(race.horses) == 2

    h1 = race.horses[0]
    assert (h1.number, h1.name, h1.jockey, h1.trainer, h1.weight, h1.sex_age) == (1, "テストホースワン", "架空太郎", "架空調教", 56.0, "牡2")
    assert (h1.sire, h1.dam, h1.dam_sire) == ("テスト父", "テスト母", "テスト母父")
    # 未来走・当日走は除外され、新しい順に4件だけ返る
    assert [p.date for p in h1.past_races] == ["2026-11-08", "2026-10-10", "2026-09-05", "2026-08-01"]
    p0 = h1.past_races[0]
    assert (p0.course, p0.distance, p0.condition, p0.place, p0.corners, p0.last_3f, p0.popularity) == (
        "東京", "1800芝", "良", "2着", (4, 4, 3), "34.2", 3
    )

    # past_count = -1 で全走（未来/当日除く全5走）が返る
    conn_all = FakeConn([[_sample_ra_row()], [_sample_se_row()], pasts])
    reader_all = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn_all)
    res_all = reader_all.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=-1)
    assert len(res_all.races[0].horses[0].past_races) == 5

    # past_count = 0 なら過去走クエリ自体を実行しない（2クエリのみ）
    conn_zero = FakeConn([[_sample_ra_row()], [_sample_se_row()]])
    reader_zero = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn_zero)
    res_zero = reader_zero.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    assert len(conn_zero.queries) == 2
    assert res_zero.races[0].horses[0].past_races == ()


def test_jv_db_tunnel_and_ssh_errors_are_explicit_and_never_leak_secrets(tmp_path):
    # トンネル未起動＋tunnel_script 未設定 → JvDbConnectionError
    reader_no_script = JvDbReader(JvDbConfig(enabled=True), port_open_fn=lambda h, p: False)
    with pytest.raises(JvDbConnectionError, match="tunnel_script"):
        reader_no_script.get_race_cards(date(2026, 12, 20))

    # トンネル未起動 → スクリプトを起動してから接続へ進む
    script = tmp_path / "tunnel.sh"
    script.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    port_state = {"open": False}
    ran_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        ran_cmds.append(cmd)
        if cmd[0] == "bash":
            port_state["open"] = True
            return subprocess.CompletedProcess(cmd, 0, stdout="tunnel up\n", stderr="")
        # SSH 失敗（stderr に秘密が混ざるケースでも例外メッセージに出さない）
        return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="SUPER_SECRET_SHOULD_NOT_LEAK")

    reader = JvDbReader(
        JvDbConfig(
            enabled=True,
            tunnel_script=script,
            ssh_host="example-host",
            remote_env_path="~/keiba-db/.env",
        ),
        port_open_fn=lambda h, p: port_state["open"],
        run_fn=fake_run,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(JvDbConnectionError) as exc_info:
        reader.get_race_cards(date(2026, 12, 20))
    assert "SUPER_SECRET_SHOULD_NOT_LEAK" not in str(exc_info.value)
    assert ran_cmds[0][:2] == ["bash", str(script)]
    assert ran_cmds[1][0] == "ssh"


def test_jv_db_reuses_connection_and_reconnects_once_on_drop(monkeypatch):
    # 1回目の接続でクエリ成功 → 2回目は同じ接続を再利用 → 3回目で切断エラーが起きたら1回だけ再接続して成功
    conns: list[Any] = []

    class DroppingConn(FakeConn):
        def __init__(self, responses, *, fail_on_call: int | None = None):
            super().__init__(responses)
            self.call_count = 0
            self.fail_on_call = fail_on_call

        def cursor(self):
            self.call_count += 1
            if self.fail_on_call is not None and self.call_count == self.fail_on_call:
                raise RuntimeError("server closed the connection unexpectedly")
            return super().cursor()

    c1 = DroppingConn([[_sample_ra_row()], [_sample_se_row()], [_sample_ra_row()], [_sample_se_row()]], fail_on_call=3)
    c2 = DroppingConn([[_sample_ra_row()], [_sample_se_row()]])
    pool = [c1, c2]

    reader = JvDbReader(JvDbConfig(enabled=True))
    monkeypatch.setattr(reader, "_open_connection", lambda: (conns.append(pool[0]), pool.pop(0))[1])

    r1 = reader.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    r2 = reader.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    assert len(conns) == 1  # 2回目は再利用
    assert len(r1.races) == 1 and len(r2.races) == 1

    r3 = reader.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    assert len(conns) == 2  # 切断を検知して1回だけ再接続
    assert c1.closed is True
    assert len(r3.races) == 1
    reader.close()
    assert c2.closed is True


def test_config_rejects_password_in_jv_db(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        """
[guard]
per_race_limit = 500
weekly_limit = 1000
loss_stop_threshold = 3000
bet_unit = 100
allowed_race_numbers = [11]

[data.jv_db]
enabled = true
password = "nope"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="パスワードは書けません"):
        load_config(cfg_file)


# ------------------------------------------------------------------
# 4. 当日差分の純粋マージ関数テスト & JRA HTML 馬場状態パース
# ------------------------------------------------------------------


def test_merge_today_diff_overlays_only_the_5_allowed_fields():
    base = Race(
        race_id="20261220-HANSHIN-11",
        date=date(2026, 12, 20),
        course="HANSHIN",
        course_name="阪神",
        number=11,
        name="DB版レース名",
        surface="芝",
        distance=1600,
        post_time=datetime(2026, 12, 20, 15, 40, tzinfo=JST),
        race_class="2歳 オープン 馬齢",
        grade="G1",
        track_condition="",
        horses=(
            Horse(
                number=1, name="DB馬名1", jockey="幸英明", frame=1, sex_age="牡2", weight=56.0,
                trainer="DB厩舎1", sire="DB父1", dam="DB母1", dam_sire="DB母父1",
                past_races=(PastRace("2026-11-08", "東京", "前走", "1着", 12, 1, "幸英明", 55.0, "1600芝", "1:34.0", "良", 470, (2, 2), "34.0", "相手(-0.2)"),),
            ),
            Horse(number=2, name="DB馬名2", jockey="ルメール", frame=1, sex_age="牡2", weight=56.0, trainer="DB厩舎2"),
            Horse(number=3, name="DB馬名3", jockey="川田将雅", frame=2, sex_age="牡2", weight=56.0, trainer="DB厩舎3"),
        ),
    )
    jra = Race(
        race_id="20261220-HANSHIN-11",
        date=date(2026, 12, 20),
        course="HANSHIN",
        course_name="阪神",
        number=11,
        name="JRA側別表記レース名",  # ← 上書きしてはいけない
        surface="ダート",  # ← 上書きしてはいけない
        distance=1800,  # ← 上書きしてはいけない
        post_time=datetime(2026, 12, 20, 15, 45, tzinfo=JST),  # ← 上書きしてはいけない
        race_class="JRA別クラス",
        grade="",
        track_condition="稍重",  # ← 重ねる
        horses=(
            # 1番: 空白差のみの騎手名は「変更なし」、馬体重+増減だけ重なる
            Horse(number=1, name="JRA別表記1", jockey="幸 英明", trainer="JRA厩舎1", weight=58.0, horse_weight=476, horse_weight_diff=6),
            # 2番: 騎手変更 + 馬体重
            Horse(number=2, name="JRA別表記2", jockey="戸崎圭太", horse_weight=488, horse_weight_diff=-2),
            # 3番: 当日取消
            Horse(number=3, name="JRA別表記3", jockey="川田将雅", scratched=True),
        ),
    )

    merged, summary = merge_today_diff(base, jra)

    # 土台は DB のまま不変
    assert merged.name == "DB版レース名"
    assert (merged.surface, merged.distance, merged.grade, merged.race_class) == ("芝", 1600, "G1", "2歳 オープン 馬齢")
    assert merged.post_time == base.post_time
    # 馬場状態は重なる
    assert merged.track_condition == "稍重"
    assert summary["track_condition_updated"] is True

    h1, h2, h3 = merged.horses
    # 1番: 土台維持・馬体重更新・空白差のみなので騎手変更扱いしない
    assert (h1.name, h1.trainer, h1.weight, h1.sire) == ("DB馬名1", "DB厩舎1", 56.0, "DB父1")
    assert len(h1.past_races) == 1
    assert (h1.horse_weight, h1.horse_weight_diff) == (476, 6)
    assert h1.jockey == "幸英明"

    # 2番: 騎手変更が重なる
    assert h2.jockey == "戸崎圭太"
    assert (h2.horse_weight, h2.horse_weight_diff) == (488, -2)
    assert summary["jockey_changes"] == [{"number": 2, "from": "ルメール", "to": "戸崎圭太"}]

    # 3番: 取消が重なる
    assert h3.scratched is True
    assert summary["scratched_added"] == [3]
    assert summary["weights_updated"] == 2


def test_jra_parse_extracts_track_condition_when_present():
    html = """
    <html><body><table class="basic"><caption><div class="race_header">
      <div class="date_line"><div class="inner">
        <div class="cell date">2026年12月20日（日曜） 5回阪神6日</div>
        <div class="cell time">発走時刻：<strong>15時40分</strong></div>
        <div class="cell baba"><ul><li class="turf">芝：稍重</li><li class="dirt">ダート：不良</li></ul></div>
      </div></div>
      <div class="race_title"><div class="num"><div class="race_number"><img alt="11レース"></div></div>
      <div class="txt"><h2><span class="race_name">架空テストＳ</span></h2>
      <div class="type"><div class="cell course">1,600<span class="detail">（芝・右）</span></div></div></div></div>
    </div></caption><tbody></tbody></table></body></html>
    """
    (r,) = parse_race_cards(html)
    assert r.track_condition == "稍重"


# ------------------------------------------------------------------
# 5. KeibaService.get_race_card 統合テスト（取得元選択・フォールバック禁止・当日差分・互換性）
# ------------------------------------------------------------------


class SpyDataSource(DataSource):
    """JRA へのアクセス回数・失敗を検証するためのスパイ。"""

    def __init__(self, *, race_map: dict[str, Race] | None = None, fail: bool = False):
        self.race_map = race_map or {}
        self.fail = fail
        self.calls: list[tuple[str, Any]] = []

    def get_races(self, race_date: date, course: str | None = None) -> list[Race]:
        self.calls.append(("get_races", (race_date, course)))
        if self.fail:
            raise FetchError("JRA 403")
        return [r for r in self.race_map.values() if r.date == race_date]

    def get_race(self, race_id: str) -> Race | None:
        self.calls.append(("get_race", race_id))
        if self.fail:
            raise FetchError("JRA 403")
        return self.race_map.get(race_id)

    def get_odds(self, race_id: str, bet_type: BetType) -> dict[str, float]:
        return {}

    def get_result(self, race_id: str) -> RaceResult | None:
        return None


def _make_jra_configured_service(
    tmp_path: Path,
    *,
    spy: SpyDataSource,
    jv_db: JvDbReader | None,
    now: datetime,
) -> KeibaService:
    cfg = make_config(tmp_path)
    cfg = type(cfg)(**{**cfg.__dict__, "data_source": "jra"})
    return KeibaService(
        config=cfg,
        data=spy,
        voter=DryRunVoter(),
        db=Database(cfg.db_path),
        clock=Clock(now),
        jv_db=jv_db,
    )


def test_get_race_card_uses_jv_db_by_default_without_touching_jra(tmp_path):
    spy = SpyDataSource()
    conn = FakeConn([[_sample_ra_row()], [_sample_se_row()], [_sample_past_row("2024100001", "2026", "1108")]])
    reader = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn)
    svc = _make_jra_configured_service(
        tmp_path, spy=spy, jv_db=reader, now=datetime(2026, 12, 20, 10, 0, tzinfo=JST)
    )
    try:
        card = svc.get_race_card("2026-12-20", "HANSHIN", 11)
        assert spy.calls == []  # JRA へ一切アクセスしない
        assert card["source"] == "jv_db"
        assert card["data_created_date"] == "2026-12-19"
        assert card["in_db"] is True
        assert card["date"] == "2026-12-20"
        (r,) = card["races"]
        # 既存フィールド名・型の互換性確認
        for key in ("race_id", "course", "course_name", "race_number", "name", "race_class", "surface", "distance", "post_time", "horses"):
            assert key in r
        h = r["horses"][0]
        for key in ("number", "name", "scratched", "frame", "sex_age", "weight", "jockey", "trainer", "sire", "dam", "dam_sire", "past_races"):
            assert key in h
    finally:
        svc.db.close()


def test_get_race_card_missing_date_in_db_does_not_fallback_to_jra(tmp_path):
    spy = SpyDataSource()
    conn = FakeConn([[]])  # jvd_ra が 0 件
    reader = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn)
    svc = _make_jra_configured_service(
        tmp_path, spy=spy, jv_db=reader, now=datetime(2026, 12, 21, 10, 0, tzinfo=JST)
    )
    try:
        card = svc.get_race_card("2026-12-27")
        assert spy.calls == []  # 勝手に JRA へフォールバックしない
        assert card["source"] == "jv_db"
        assert card["in_db"] is False
        assert card["races"] == []
        assert "DB" in card["note"] and "開催前日の昼頃" in card["note"]

        # 明示的に source="jra" を渡したときだけ JRA を呼ぶ
        jra_card = svc.get_race_card("2026-12-27", source="jra")
        assert len(spy.calls) == 1
        assert jra_card["source"] == "jra"
    finally:
        svc.db.close()


def test_get_race_card_db_connection_error_is_not_masked_as_empty_races(tmp_path):
    spy = SpyDataSource()
    reader = JvDbReader(JvDbConfig(enabled=True), port_open_fn=lambda h, p: False)
    svc = _make_jra_configured_service(
        tmp_path, spy=spy, jv_db=reader, now=datetime(2026, 12, 20, 10, 0, tzinfo=JST)
    )
    try:
        with pytest.raises(JvDbConnectionError):
            svc.get_race_card("2026-12-20")
        assert spy.calls == []
    finally:
        svc.db.close()


def test_get_race_card_today_diff_same_day_past_day_and_jra_failure(tmp_path):
    jra_race = Race(
        race_id="20261220-HANSHIN-11",
        date=date(2026, 12, 20),
        course="HANSHIN",
        course_name="阪神",
        number=11,
        name="JRA側名",
        surface="芝",
        distance=1600,
        post_time=datetime(2026, 12, 20, 15, 40, tzinfo=JST),
        track_condition="重",
        horses=(
            Horse(number=1, name="JRA名", jockey="乗替騎手", horse_weight=482, horse_weight_diff=4),
        ),
    )

    # 1. 当日: JRA から差分だけ重なる
    spy_ok = SpyDataSource(race_map={jra_race.race_id: jra_race})
    conn_ok = FakeConn([[_sample_ra_row()], [_sample_se_row()], []])
    svc_ok = _make_jra_configured_service(
        tmp_path, spy=spy_ok, jv_db=JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn_ok),
        now=datetime(2026, 12, 20, 14, 0, tzinfo=JST),
    )
    try:
        card = svc_ok.get_race_card("2026-12-20", "HANSHIN", 11, today_diff=True)
        assert len(spy_ok.calls) == 1
        assert card["today_diff"]["applied"] is True
        assert card["races"][0]["track_condition"] == "重"
        assert card["races"][0]["name"] == "架空フューチュリティＳ"  # DB 土台維持
        h1 = card["races"][0]["horses"][0]
        assert (h1["horse_weight"], h1["horse_weight_diff"], h1["jockey"]) == (482, 4, "乗替騎手")
    finally:
        svc_ok.db.close()

    # 2. 当日だが JRA 失敗: 差分なし DB 版＋失敗明記
    spy_fail = SpyDataSource(fail=True)
    conn_fail = FakeConn([[_sample_ra_row()], [_sample_se_row()], []])
    svc_fail = _make_jra_configured_service(
        tmp_path, spy=spy_fail, jv_db=JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn_fail),
        now=datetime(2026, 12, 20, 14, 0, tzinfo=JST),
    )
    try:
        card = svc_fail.get_race_card("2026-12-20", "HANSHIN", 11, today_diff=True)
        assert card["today_diff"]["applied"] is False
        assert card["today_diff"]["status"] == "failed"
        assert "失敗" in card["note"]
        assert card["races"][0]["horses"][0]["jockey"] == "架空太郎"
    finally:
        svc_fail.db.close()

    # 3. 過去日に today_diff=True: JRA を叩かずスキップして DB 版を返す
    spy_past = SpyDataSource(race_map={jra_race.race_id: jra_race})
    conn_past = FakeConn([[_sample_ra_row()], [_sample_se_row()], []])
    svc_past = _make_jra_configured_service(
        tmp_path, spy=spy_past, jv_db=JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn_past),
        now=datetime(2026, 12, 21, 10, 0, tzinfo=JST),  # 翌日（2026-12-20 は過去日）
    )
    try:
        card = svc_past.get_race_card("2026-12-20", "HANSHIN", 11, today_diff=True)
        assert spy_past.calls == []
        assert card["today_diff"]["applied"] is False
        assert card["today_diff"]["status"] == "skipped_past_date"
        assert "過去日" in card["note"]
    finally:
        svc_past.db.close()


@pytest.mark.anyio
async def test_mcp_get_race_card_surfaces_db_connection_error_as_tool_error(tmp_path):
    spy = SpyDataSource()
    reader = JvDbReader(JvDbConfig(enabled=True), port_open_fn=lambda h, p: False)
    svc = _make_jra_configured_service(
        tmp_path, spy=spy, jv_db=reader, now=datetime(2026, 12, 20, 10, 0, tzinfo=JST)
    )
    try:
        server = create_server(svc)
        async with Client(server) as client:
            res = await client.call_tool("get_race_card", {"date": "2026-12-20"})
            assert res.is_error is True
    finally:
        svc.db.close()


# ------------------------------------------------------------------
# 6. 第2ラウンド回帰テスト（欠陥1: 複数レース馬場 / 欠陥3: 騎手偽陽性 / 欠陥4 / 検討1・2）
# ------------------------------------------------------------------


def test_jra_parse_meeting_track_conditions_and_no_surface_cross_contamination():
    # 実 HTML 構造（ダートは li.durt）の最小断片で芝=良・ダート=稍重を正確に分離できること
    rlist_html = """
    <html><body>
      <div class="opt"><ul>
        <li class="weather"><span class="inner"><span class="cap">天候</span><span class="txt">晴</span></span></li>
        <li class="turf"><span class="inner"><span class="cap">芝</span><span class="txt">良</span></span></li>
        <li class="durt"><span class="inner"><span class="cap">ダート</span><span class="txt">稍重</span></span></li>
      </ul></div>
    </body></html>
    """
    conds = parse_meeting_track_conditions(rlist_html)
    assert conds == {"芝": "良", "ダート": "稍重"}
    assert pick_meeting_track_condition(conds, "芝") == "良"
    assert pick_meeting_track_condition(conds, "ダート") == "稍重"
    assert pick_meeting_track_condition(conds, "芝→ダート") == "良"
    # 芝しか取れていないときにダートへ流用しないこと
    assert pick_meeting_track_condition({"芝": "良"}, "ダート") == ""
    assert pick_meeting_track_condition({"ダート": "重"}, "芝") == ""

    # 詳細見出しで芝表記しかない HTML をダートレースに流用しないこと／ダート（li.durt）も取れること
    turf_only_for_dirt = """
    <html><body><table class="basic"><caption><div class="race_header">
      <div class="date_line"><div class="inner">
        <div class="cell date">2026年12月19日（土曜） 5回中山5日</div>
        <div class="cell time">発走時刻：<strong>13時55分</strong></div>
        <div class="cell baba"><ul><li class="turf"><span class="cap">芝</span><span class="txt">良</span></li></ul></div>
      </div></div>
      <div class="race_title"><div class="num"><div class="race_number"><img alt="8レース"></div></div>
      <div class="txt"><h2><span class="race_name">ダートテスト</span></h2>
      <div class="type"><div class="cell course">1,200<span class="detail">（ダート・右）</span></div></div></div></div>
    </div></caption><tbody></tbody></table></body></html>
    """
    (r_dirt_mismatch,) = parse_race_cards(turf_only_for_dirt)
    assert r_dirt_mismatch.track_condition == ""

    durt_html = turf_only_for_dirt.replace(
        '<li class="turf"><span class="cap">芝</span><span class="txt">良</span></li>',
        '<li class="durt"><span class="cap">ダート</span><span class="txt">稍重</span></li>',
    )
    (r_dirt_ok,) = parse_race_cards(durt_html)
    assert r_dirt_ok.track_condition == "稍重"


def test_jra_data_source_get_races_fills_track_condition_from_race_list_without_extra_requests(tmp_path):
    """pw01des（一覧ページ）に馬場要素が無くても、取得済みの pw01drl から芝・ダート別に補完され追加アクセスしない。"""
    import httpx

    index_html = """
    <a onclick="doAction('/JRADB/accessD.html', 'pw01drl00092026050520261219/7D')">阪神</a>
    """
    rlist_html = """
    <html><body>
      <div class="opt"><ul>
        <li class="turf"><span class="cap">芝</span><span class="txt">良</span></li>
        <li class="durt"><span class="cap">ダート</span><span class="txt">稍重</span></li>
      </ul></div>
      <a onclick="doAction('/JRADB/accessD.html', 'pw01des01092026050520261219/8E')">全レース</a>
      <table><tr><td><a onclick="doAction('/JRADB/accessD.html', 'pw01dde0109202605050120261219/AA')">1R</a></td></tr>
      <tr><td><a onclick="doAction('/JRADB/accessD.html', 'pw01dde0109202605051120261219/BB')">11R</a></td></tr></table>
    </body></html>
    """
    # pw01des には .baba 要素が存在しない（実サイトと同じ構造）
    des_html = """
    <html><body>
      <table><caption><div class="race_header">
        <div class="date_line"><div class="cell date">2026年12月19日（土曜） 5回阪神5日</div>
        <div class="cell time">発走時刻：<strong>10時00分</strong></div></div>
        <div class="race_title"><div class="race_number"><img alt="1レース"></div>
        <h2><span class="race_name">ダート1R</span></h2>
        <div class="type"><div class="cell course">1,400<span class="detail">（ダート・右）</span></div></div></div>
      </div></caption><tbody></tbody></table>
      <table><caption><div class="race_header">
        <div class="date_line"><div class="cell date">2026年12月19日（土曜） 5回阪神5日</div>
        <div class="cell time">発走時刻：<strong>15時30分</strong></div></div>
        <div class="race_title"><div class="race_number"><img alt="11レース"></div>
        <h2><span class="race_name">芝11R</span></h2>
        <div class="type"><div class="cell course">1,600<span class="detail">（芝・右）</span></div></div></div>
      </div></caption><tbody></tbody></table>
    </body></html>
    """
    pages = {
        "pw01dli00/F3": index_html,
        "pw01drl00092026050520261219/7D": rlist_html,
        "pw01des01092026050520261219/8E": des_html,
    }
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        cname = body.split("cname=", 1)[1].replace("%2F", "/")
        requested.append(cname)
        return httpx.Response(200, content=pages[cname].encode("utf-8"), headers={"content-type": "text/html; charset=utf-8"})

    fetcher = JraFetcher(tmp_path / "cache.sqlite", min_interval=0.0, transport=httpx.MockTransport(handler), sleep=lambda _: None)
    try:
        ds = JraDataSource(fetcher)
        races = ds.get_races(date(2026, 12, 19), "HANSHIN")
        assert [(r.number, r.surface, r.track_condition) for r in races] == [
            (1, "ダート", "稍重"),
            (11, "芝", "良"),
        ]
        # 詳細ページ（pw01dde）への追加アクセスは 0 回（index + rlist + des の3回のみ）
        assert requested == [
            "pw01dli00/F3",
            "pw01drl00092026050520261219/7D",
            "pw01des01092026050520261219/8E",
        ]
    finally:
        fetcher.close()


def test_today_diff_multi_race_fills_track_condition_per_course_surface_and_marks_missing(tmp_path):
    """複数レース today_diff の回帰テスト:
    1) get_races が馬場空でも場×芝ダ単位で代表詳細から補完し、芝ダを取り違えない
    2) どうしても取れないレースが残る場合は status='partial' かつ欠損リスト・出所が明記される
    """
    # DB 側: 阪神 1R(ダート)・2R(ダート)・11R(芝)・12R(芝) + 中山 11R(芝)
    ra_rows = [
        _sample_ra_row("2026", "1219", "09", "01", name="阪神ダート1R", track="23", hasso="1000"),
        _sample_ra_row("2026", "1219", "09", "02", name="阪神ダート2R", track="23", hasso="1030"),
        _sample_ra_row("2026", "1219", "09", "11", name="阪神芝11R", track="18", hasso="1530"),
        _sample_ra_row("2026", "1219", "09", "12", name="阪神芝12R", track="18", hasso="1610"),
        _sample_ra_row("2026", "1219", "06", "11", name="中山芝11R", track="18", hasso="1545"),
    ]
    se_rows = [
        _sample_se_row("09", "01", "01", "2024100001"),
        _sample_se_row("09", "02", "01", "2024100002"),
        _sample_se_row("09", "11", "01", "2024100003"),
        _sample_se_row("09", "12", "01", "2024100004"),
        _sample_se_row("06", "11", "01", "2024100005"),
    ]

    def _mk_jra(rid: str, course: str, num: int, surface: str, cond: str) -> Race:
        return Race(
            race_id=rid,
            date=date(2026, 12, 19),
            course=course,
            course_name="阪神" if course == "HANSHIN" else "中山",
            number=num,
            name="JRA名",
            surface=surface,
            distance=1600,
            post_time=datetime(2026, 12, 19, 15, 0, tzinfo=JST),
            track_condition=cond,
            horses=(Horse(number=1, name="テスト馬", jockey="架空太郎", horse_weight=480, horse_weight_diff=2),),
        )

    # ケースA: get_races は全レース track_condition=""（一覧ページに馬場なし）、get_race 詳細で場×芝ダごとに異なる馬場が取れる
    list_races = [
        _mk_jra("20261219-HANSHIN-01", "HANSHIN", 1, "ダート", ""),
        _mk_jra("20261219-HANSHIN-02", "HANSHIN", 2, "ダート", ""),
        _mk_jra("20261219-HANSHIN-11", "HANSHIN", 11, "芝", ""),
        _mk_jra("20261219-HANSHIN-12", "HANSHIN", 12, "芝", ""),
        _mk_jra("20261219-NAKAYAMA-11", "NAKAYAMA", 11, "芝", ""),
    ]
    detail_map = {
        "20261219-HANSHIN-02": _mk_jra("20261219-HANSHIN-02", "HANSHIN", 2, "ダート", "稍重"),
        "20261219-HANSHIN-12": _mk_jra("20261219-HANSHIN-12", "HANSHIN", 12, "芝", "良"),
        "20261219-NAKAYAMA-11": _mk_jra("20261219-NAKAYAMA-11", "NAKAYAMA", 11, "芝", "重"),
    }

    class ListAndDetailSpy(SpyDataSource):
        def get_races(self, race_date: date, course: str | None = None) -> list[Race]:
            self.calls.append(("get_races", (race_date, course)))
            return list(list_races)

        def get_race(self, race_id: str) -> Race | None:
            self.calls.append(("get_race", race_id))
            return detail_map.get(race_id)

    spy = ListAndDetailSpy()
    conn = FakeConn([ra_rows, se_rows])
    svc = _make_jra_configured_service(
        tmp_path, spy=spy, jv_db=JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn),
        now=datetime(2026, 12, 19, 14, 0, tzinfo=JST),
    )
    try:
        card = svc.get_race_card("2026-12-19", today_diff=True)
        td = card["today_diff"]
        assert td["applied"] is True
        assert td["status"] == "applied"
        assert td["track_condition_obtained"] == 5
        assert td["track_condition_missing"] == 0

        by_id = {r["race_id"]: r for r in card["races"]}
        # 芝とダートの取り違えがないこと
        assert by_id["20261219-HANSHIN-01"]["track_condition"] == "稍重"
        assert by_id["20261219-HANSHIN-02"]["track_condition"] == "稍重"
        assert by_id["20261219-HANSHIN-11"]["track_condition"] == "良"
        assert by_id["20261219-HANSHIN-12"]["track_condition"] == "良"
        assert by_id["20261219-NAKAYAMA-11"]["track_condition"] == "重"

        # 出所表記: 代表レースは race_detail、同場同芝ダの他レースは course_surface_detail
        assert td["diffs"]["20261219-HANSHIN-02"]["track_condition_source"] == "race_detail"
        assert td["diffs"]["20261219-HANSHIN-01"]["track_condition_source"] == "course_surface_detail"
        assert td["diffs"]["20261219-HANSHIN-01"]["track_condition_from_race"] == "20261219-HANSHIN-02"
        assert td["diffs"]["20261219-HANSHIN-12"]["track_condition_source"] == "race_detail"
        assert td["diffs"]["20261219-HANSHIN-11"]["track_condition_source"] == "course_surface_detail"
        assert td["diffs"]["20261219-HANSHIN-11"]["track_condition_from_race"] == "20261219-HANSHIN-12"

        # 5レースに対し get_race は (阪神ダ, 阪神芝, 中山芝) の 3回のみ（同一場×芝ダで重複アクセスしない）
        detail_calls = [arg for fn, arg in spy.calls if fn == "get_race"]
        assert len(detail_calls) == 3
    finally:
        svc.db.close()

    # ケースB: 阪神ダートの詳細からも馬場が取れない → 芝の「良」を流用せず status='partial' で明記
    detail_map_missing_dirt = {
        "20261219-HANSHIN-02": _mk_jra("20261219-HANSHIN-02", "HANSHIN", 2, "ダート", ""),
        "20261219-HANSHIN-12": _mk_jra("20261219-HANSHIN-12", "HANSHIN", 12, "芝", "良"),
        "20261219-NAKAYAMA-11": _mk_jra("20261219-NAKAYAMA-11", "NAKAYAMA", 11, "芝", "重"),
    }

    class MissingDirtSpy(SpyDataSource):
        def get_races(self, race_date: date, course: str | None = None) -> list[Race]:
            return list(list_races)

        def get_race(self, race_id: str) -> Race | None:
            return detail_map_missing_dirt.get(race_id)

    conn2 = FakeConn([ra_rows, se_rows])
    svc2 = _make_jra_configured_service(
        tmp_path, spy=MissingDirtSpy(), jv_db=JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn2),
        now=datetime(2026, 12, 19, 14, 0, tzinfo=JST),
    )
    try:
        card2 = svc2.get_race_card("2026-12-19", today_diff=True)
        td2 = card2["today_diff"]
        # 空文字＋status="applied" のままにしない
        assert td2["applied"] is True
        assert td2["status"] == "partial"
        assert td2["track_condition_obtained"] == 3
        assert td2["track_condition_missing"] == 2
        assert td2["missing_track_condition_races"] == ["20261219-HANSHIN-01", "20261219-HANSHIN-02"]
        assert "未取得" in td2["note"]
        assert td2["diffs"]["20261219-HANSHIN-01"]["track_condition_status"] == "missing"
        assert td2["diffs"]["20261219-HANSHIN-01"]["track_condition_source"] == "missing"
        by_id2 = {r["race_id"]: r for r in card2["races"]}
        # ダートに芝の「良」が流用されていないこと
        assert "track_condition" not in by_id2["20261219-HANSHIN-01"]
        assert by_id2["20261219-HANSHIN-11"]["track_condition"] == "良"
    finally:
        svc2.db.close()


def test_jockey_diff_classification_eliminates_false_positives_and_keeps_real_changes():
    # 偽陽性（明白な表記差・減量記号差）は変更扱いしない
    assert classify_jockey_diff("今村聖奈", "◇ 今村 聖奈")[0] == "same"
    assert classify_jockey_diff("井上敏樹", "▲ 井上 敏樹")[0] == "same"
    assert classify_jockey_diff("ルメール", "C.ルメール")[0] == "notation_diff"
    assert classify_jockey_diff("Ｍ．デム", "M.デムーロ")[0] == "notation_diff"
    assert classify_jockey_diff("石川裕紀", "石川 裕紀人")[0] == "notation_diff"
    assert classify_jockey_diff("吉村誠之", "吉村 誠之助")[0] == "notation_diff"
    assert classify_jockey_diff("マーカン", "T.マーカンド")[0] == "notation_diff"
    assert classify_jockey_diff("プーシャ", "A.プーシャン")[0] == "notation_diff"
    assert classify_jockey_diff("永島まな", "◇ 永島 まなみ")[0] == "notation_diff"

    # 本物の変更は絶対に落とさない（同姓別人・兄弟イニシャル違い・1文字一致を含む）
    assert classify_jockey_diff("斎藤新", "川田 将雅")[0] == "change"
    assert classify_jockey_diff("Ｍ．デム", "C.デムーロ")[0] == "change"  # イニシャル不一致
    assert classify_jockey_diff("横山武史", "横山 和生")[0] == "change"    # 同姓別人
    assert classify_jockey_diff("武豊", "武 幸四郎")[0] == "change"        # 同姓別人
    assert classify_jockey_diff("幸", "幸 英明")[0] == "change"            # 1文字だけの一致は同一視しない

    # 迷うケース（3文字包含だが明白な JV 4文字ルール外）は変更として残し表記差可能性フラグ
    assert classify_jockey_diff("デムー", "M.デムーロ")[0] == "ambiguous_change"

    # 12/20 阪神11R 実パターンの再現: 4件中3件が表記差、1件（斎藤新→川田将雅）だけ jockey_changes に残る
    base = Race(
        race_id="20261220-HANSHIN-11",
        date=date(2026, 12, 20),
        course="HANSHIN",
        course_name="阪神",
        number=11,
        name="朝日杯FS",
        surface="芝",
        distance=1600,
        post_time=datetime(2026, 12, 20, 15, 40, tzinfo=JST),
        horses=(
            Horse(number=2, name="馬2", jockey="ルメール"),
            Horse(number=6, name="馬6", jockey="斎藤新"),
            Horse(number=7, name="馬7", jockey="Ｍ．デム"),
            Horse(number=15, name="馬15", jockey="今村聖奈"),
            Horse(number=16, name="馬16", jockey="吉村誠之"),
            Horse(number=17, name="馬17", jockey="デムー"),
        ),
    )
    jra = Race(
        race_id="20261220-HANSHIN-11",
        date=date(2026, 12, 20),
        course="HANSHIN",
        course_name="阪神",
        number=11,
        name="朝日杯FS",
        surface="芝",
        distance=1600,
        post_time=datetime(2026, 12, 20, 15, 40, tzinfo=JST),
        track_condition="稍重",
        horses=(
            Horse(number=2, name="馬2", jockey="C.ルメール"),
            Horse(number=6, name="馬6", jockey="川田 将雅"),
            Horse(number=7, name="馬7", jockey="M.デムーロ"),
            Horse(number=15, name="馬15", jockey="◇ 今村 聖奈"),
            Horse(number=16, name="馬16", jockey="吉村 誠之助"),
            Horse(number=17, name="馬17", jockey="M.デムーロ"),
        ),
    )
    merged, summary = merge_today_diff(base, jra, track_condition_source="race_detail")
    assert summary["jockey_changes"] == [
        {"number": 6, "from": "斎藤新", "to": "川田 将雅"},
        {"number": 17, "from": "デムー", "to": "M.デムーロ", "possible_notation_diff": True},
    ]
    assert [d["number"] for d in summary["jockey_notation_diffs"]] == [2, 7, 16]
    by_num = {h.number: h for h in merged.horses}
    assert by_num[6].jockey == "川田 将雅"  # 本物の変更は反映
    assert by_num[2].jockey == "ルメール"   # 表記差は DB 土台維持
    assert by_num[15].jockey == "今村聖奈"  # 減量記号のみ差は DB 土台維持


def test_jv_db_accepts_kubun_a_and_b_and_instructions_updated():
    assert "A" in ENTRY_DATA_KUBUN and "B" in ENTRY_DATA_KUBUN
    assert "'A','B'" in SQL_RACES_BY_DATE
    assert "'A','B'" in SQL_ENTRIES_FOR_RACES

    # data_kubun='B'（修正データ）でも in_db=True で正常に取得できる
    conn = FakeConn([[_sample_ra_row(kubun="B")], [_sample_se_row()]])
    reader = JvDbReader(JvDbConfig(enabled=True), connect_fn=lambda: conn)
    res = reader.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    assert res.in_db is True
    assert res.data_kubun == ("B",)
    assert len(res.races) == 1

    # 欠陥4: INSTRUCTIONS が現状に合わせて更新され、既存の投票ガード記述・未校正警告・ワイド過大注記が残っていること
    assert "JV-Data" in INSTRUCTIONS
    assert "today_diff" in INSTRUCTIONS
    assert "get_model_predictions" in INSTRUCTIONS
    assert "get_bet_ev" in INSTRUCTIONS
    assert "p_place" in INSTRUCTIONS and "p_place_raw" in INSTRUCTIONS and "未校正" in INSTRUCTIONS
    assert "校正済み D" in INSTRUCTIONS and "フォールバック" in INSTRUCTIONS
    assert "ワイド" in INSTRUCTIONS and "15〜20%" in INSTRUCTIONS and "35.2%" in INSTRUCTIONS and "27.8%" in INSTRUCTIONS
    assert "ガード層" in INSTRUCTIONS


def test_jv_db_prewarm_is_non_blocking_safe_and_disabled_when_off(monkeypatch):
    # 1. DB 無効時はスレッドを立てず一切接続しない
    called = []
    disabled_reader = JvDbReader(JvDbConfig(enabled=False))
    monkeypatch.setattr(disabled_reader, "_open_connection", lambda: called.append(1))
    assert disabled_reader.start_prewarm(delay_sec=0.0) is None
    assert disabled_reader.prewarm() is False
    assert called == []

    # 2. DB 有効だが接続失敗しても例外を外に漏らさない
    failing_reader = JvDbReader(JvDbConfig(enabled=True), port_open_fn=lambda h, p: False)
    t_fail = failing_reader.start_prewarm(delay_sec=0.0)
    assert t_fail is not None
    t_fail.join(timeout=2.0)
    assert not t_fail.is_alive()

    # 3. DB 有効で成功するとバックグラウンドで接続確立し、後続クエリが再利用する
    conn = FakeConn([[_sample_ra_row()], [_sample_se_row()]])
    opens = []
    ok_reader = JvDbReader(JvDbConfig(enabled=True))
    monkeypatch.setattr(ok_reader, "_open_connection", lambda: (opens.append(1), conn)[1])
    t_ok = ok_reader.start_prewarm(delay_sec=0.0)
    assert t_ok is not None
    t_ok.join(timeout=2.0)
    assert len(opens) == 1

    res = ok_reader.get_race_cards(date(2026, 12, 20), "HANSHIN", 11, past_count=0)
    assert len(res.races) == 1
    assert len(opens) == 1  # プリウォーム済み接続を再利用
    ok_reader.close()
    assert conn.closed is True


@pytest.fixture
def anyio_backend():
    return "asyncio"
