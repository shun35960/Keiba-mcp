"""自宅サーバの JV-Data PostgreSQL（jvd_ra / jvd_se / jvd_um）から出馬表を読むリーダー。

設計方針:
- 読み取り専用（SELECT のみ、接続に default_transaction_read_only=on と conn.read_only=True を併用）
- パスワード等の秘密値は保存・表示・ログ出力しない（都度 SSH でリモート .env を読み、メモリ上でのみ使う）
- psycopg は接続時にのみ遅延 import し、DB 無効時の起動・投票経路へ影響させない
- 当日差分のマージ（merge_today_diff）は純粋関数として切り出し、単体テスト可能にする
"""

from __future__ import annotations

import logging
import re
import socket
import subprocess
import threading
import time as _time
import unicodedata
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from typing import Any, Callable

from config import JvDbConfig
from models import (
    COURSE_CODES,
    JST,
    Horse,
    PastRace,
    Race,
    course_to_code,
    make_race_id,
)

logger = logging.getLogger("keiba-mcp.jv_db")

# --------------------------------------------------------------------------
# 例外
# --------------------------------------------------------------------------


class JvDbError(Exception):
    """JV-Data DB 読み取りの基底例外。"""


class JvDbConnectionError(JvDbError):
    """DB トンネル・SSH・PostgreSQL 接続またはクエリ実行の失敗。"""


# --------------------------------------------------------------------------
# JV-Data コード変換表（実データ確認済み＋JV-Data 標準の確実な範囲。未知コードは生値を保持）
# --------------------------------------------------------------------------

# 対象日に出馬表として採用する data_kubun:
#   1:出走馬名表〜7:確定成績 に加え、A/B（修正データ等）も採用する。
#   jvd_ra_pk / jvd_se_pk は data_kubun を含まない UNIQUE 制約であり、
#   かつ SQL で keibajo_code BETWEEN '01' AND '10'（JRA 10場）に限定しているため、
#   重複行・確定/速報の混在・地方海外混入は起きない。9:中止 / 0:削除 は除外する。
ENTRY_DATA_KUBUN = ("1", "2", "3", "4", "5", "6", "7", "A", "B")
# 近走として採用する完了レースの data_kubun
PAST_DATA_KUBUN = ("7", "A", "B")

GRADE_CODE_MAP: dict[str, str] = {
    "A": "G1",
    "B": "G2",
    "C": "G3",
    "L": "L",
    "F": "JG1",
    "G": "JG2",
    "H": "JG3",
}

BABA_CODE_MAP: dict[str, str] = {
    "1": "良",
    "2": "稍重",
    "3": "重",
    "4": "不良",
}

WEATHER_CODE_MAP: dict[str, str] = {
    "1": "晴",
    "2": "曇",
    "3": "雨",
    "4": "小雨",
    "5": "雪",
    "6": "小雪",
}

SEX_CODE_MAP: dict[str, str] = {
    "1": "牡",
    "2": "牝",
    "3": "セ",
}

SHUBETSU_CODE_MAP: dict[str, str] = {
    "11": "2歳",
    "12": "3歳",
    "13": "3歳以上",
    "14": "4歳以上",
    "18": "障害3歳以上",
    "19": "障害4歳以上",
}

JOKEN_CODE_MAP: dict[str, str] = {
    "005": "1勝クラス",
    "010": "2勝クラス",
    "016": "3勝クラス",
    "701": "新馬",
    "703": "未勝利",
    "999": "オープン",
}

JURYO_CODE_MAP: dict[str, str] = {
    "1": "ハンデ",
    "2": "別定",
    "3": "馬齢",
    "4": "定量",
}

IJO_SCRATCHED_CODES = frozenset({"1", "2", "3"})  # 1:出走取消, 2:発走除外, 3:競走除外
IJO_PLACE_LABELS: dict[str, str] = {
    "1": "取消",
    "2": "除外",
    "3": "除外",
    "4": "中止",
    "5": "失格",
}

_SURFACE_SHORT: dict[str, str] = {
    "芝": "芝",
    "ダート": "ダ",
    "障害": "障",
}

_SAFE_REMOTE_PATH_RE = re.compile(r"^[A-Za-z0-9_./~-]+$")
_SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]*$")


# --------------------------------------------------------------------------
# 純粋変換ヘルパ
# --------------------------------------------------------------------------


def strip_jv_text(value: Any) -> str:
    """JV-Data 固定長テキストの半角・全角スペースパディングを除去する。"""
    if value is None:
        return ""
    return str(value).strip(" \t\r\n\u3000")


def parse_int(value: Any) -> int | None:
    s = strip_jv_text(value)
    if not s or not re.fullmatch(r"[+-]?\d+", s):
        return None
    return int(s)


def format_ymd(ymd: Any) -> str:
    s = strip_jv_text(ymd)
    if len(s) == 8 and s.isdigit() and s != "00000000":
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def decode_grade(grade_code: Any) -> str:
    """grade_code を models.Race.grade（G1〜G3/L/JG1〜JG3、該当なしは空）へ変換する。"""
    return GRADE_CODE_MAP.get(strip_jv_text(grade_code).upper(), "")


def decode_surface(track_code: Any) -> str:
    """track_code（10〜22:芝, 23〜29:ダート, 51〜59:障害）を馬場種別へ変換する。未知は生値保持。"""
    s = strip_jv_text(track_code)
    if not s or s == "00":
        return ""
    n = parse_int(s)
    if n is not None:
        if 10 <= n <= 22:
            return "芝"
        if 23 <= n <= 29:
            return "ダート"
        if 51 <= n <= 59:
            return "障害"
    return f"不明({s})"


def decode_baba(code: Any) -> str:
    s = strip_jv_text(code)
    if not s or s == "0":
        return ""
    return BABA_CODE_MAP.get(s, f"不明({s})")


def pick_track_condition(track_code: Any, baba_shiba: Any, baba_dirt: Any) -> str:
    surface = decode_surface(track_code)
    shiba = decode_baba(baba_shiba)
    dirt = decode_baba(baba_dirt)
    if surface == "ダート":
        return dirt
    if surface == "芝":
        return shiba
    if surface == "障害":
        return shiba or dirt
    return shiba or dirt


def decode_weather(code: Any) -> str:
    s = strip_jv_text(code)
    if not s or s == "0":
        return ""
    return WEATHER_CODE_MAP.get(s, f"不明({s})")


def decode_sex_age(seibetsu_code: Any, barei: Any) -> str:
    sex_raw = strip_jv_text(seibetsu_code)
    sex = "" if sex_raw in ("", "0") else SEX_CODE_MAP.get(sex_raw, sex_raw)
    age = parse_int(barei)
    age_s = str(age) if age is not None and age > 0 else ""
    return f"{sex}{age_s}"


def decode_race_class(
    shubetsu_code: Any,
    joken_code: Any,
    juryo_code: Any,
    joken_meisho: Any = "",
) -> tuple[str, str]:
    """(race_class, 競走名空欄時のフォールバックレース名) を返す。"""
    sh_raw = strip_jv_text(shubetsu_code)
    jk_raw = strip_jv_text(joken_code)
    jr_raw = strip_jv_text(juryo_code)
    meisho = strip_jv_text(joken_meisho)

    sh = "" if sh_raw in ("", "00") else SHUBETSU_CODE_MAP.get(sh_raw, f"種別{sh_raw}")
    jk = "" if jk_raw in ("", "000") else JOKEN_CODE_MAP.get(jk_raw, f"条件{jk_raw}")
    jr = "" if jr_raw in ("", "0") else JURYO_CODE_MAP.get(jr_raw, f"重量{jr_raw}")

    if meisho:
        parts = [p for p in (sh, meisho, jr) if p]
    else:
        parts = [p for p in (sh, jk, jr) if p]
    race_class = " ".join(parts)
    fallback_name = f"{sh}{meisho or jk}".strip()
    return race_class, fallback_name


def parse_post_time(race_date: date, hasso_jikoku: Any) -> datetime:
    s = strip_jv_text(hasso_jikoku)
    if len(s) == 4 and s.isdigit():
        hh, mm = int(s[:2]), int(s[2:])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return datetime.combine(race_date, time(hh, mm), tzinfo=JST)
    return datetime.combine(race_date, time(0, 0), tzinfo=JST)


def decode_horse_weight(bataiju: Any, zogen_fugo: Any, zogen_sa: Any) -> tuple[int | None, int | None]:
    """馬体重（kg）と増減を返す。未計量・計不（000 / 999 / 空）は (None, None)。"""
    w = parse_int(bataiju)
    if w is None or w <= 0 or w >= 999:
        return None, None
    fugo = strip_jv_text(zogen_fugo)
    sa = parse_int(zogen_sa)
    if sa is None or sa >= 999:
        return w, None
    diff = -sa if fugo == "-" else sa
    return w, diff


def decode_past_place(kakutei_chakujun: Any, ijo_kubun_code: Any) -> str:
    ijo = strip_jv_text(ijo_kubun_code)
    if ijo in IJO_PLACE_LABELS:
        return IJO_PLACE_LABELS[ijo]
    n = parse_int(kakutei_chakujun)
    if n is not None and n > 0:
        return f"{n}着"
    return f"異常({ijo})" if ijo and ijo != "0" else ""


def format_soha_time(soha_time: Any) -> str:
    """JV-Data 走破タイム '1595' -> '1:59.5', '0584' -> '58.4'。無効値は空。"""
    s = strip_jv_text(soha_time)
    if len(s) != 4 or not s.isdigit() or s == "0000":
        return ""
    m = int(s[0])
    sec = int(s[1:3])
    tenth = int(s[3])
    return f"{m}:{sec:02d}.{tenth}" if m > 0 else f"{sec}.{tenth}"


def format_kohan_3f(kohan_3f: Any) -> str:
    """JV-Data 上がり3F '341' -> '34.1'。無効値（000/999）は空。"""
    s = strip_jv_text(kohan_3f)
    if len(s) != 3 or not s.isdigit() or s in ("000", "999"):
        return ""
    return f"{int(s[:2])}.{s[2]}"


def format_time_sa(time_sa: Any) -> str:
    """JV-Data タイム差 '+010' -> '+1.0', '-004' -> '-0.4'。無効値は空。"""
    s = strip_jv_text(time_sa)
    if not s or not re.fullmatch(r"[+-]?\d{3,4}", s):
        return ""
    sign = s[0] if s[0] in "+-" else "+"
    digits = s[1:] if s[0] in "+-" else s
    val = int(digits)
    if val >= 999:
        return ""
    if val == 0:
        return "0.0"
    return f"{sign}{val / 10:.1f}"


def format_winner_or_second(aiteuma_joho_1: Any, time_sa: Any) -> str:
    raw = str(aiteuma_joho_1 or "")
    opp = strip_jv_text(raw[10:]) if len(raw) > 10 else ""
    diff = format_time_sa(time_sa)
    if opp and diff:
        return f"{opp}({diff})"
    return opp or diff


def format_past_distance(kyori: int | None, surface: str) -> str:
    if kyori is None or kyori <= 0:
        return surface
    suffix = _SURFACE_SHORT.get(surface, surface)
    return f"{kyori}{suffix}"


def decode_course_name(keibajo_code: Any) -> str:
    code = strip_jv_text(keibajo_code)
    if code in COURSE_CODES:
        return COURSE_CODES[code][1]
    return f"場{code}" if code else ""


def build_past_race(row: tuple[Any, ...]) -> PastRace:
    """Query 3 の1行から PastRace を組み立てる。"""
    (
        _ketto,
        kaisai_nen,
        kaisai_tsukihi,
        keibajo_code,
        _race_bango,
        kyosomei_hondai,
        kyoso_shubetsu_code,
        kyoso_joken_code,
        kyoso_joken_meisho,
        kyori,
        track_code,
        baba_shiba,
        baba_dirt,
        shusso_tosu,
        toroku_tosu,
        kakutei_chakujun,
        ijo_kubun_code,
        tansho_ninkijun,
        kishumei_ryakusho,
        futan_juryo,
        soha_time,
        time_sa,
        bataiju,
        c1,
        c2,
        c3,
        c4,
        kohan_3f,
        aiteuma_joho_1,
    ) = row

    race_date_s = format_ymd(f"{strip_jv_text(kaisai_nen)}{strip_jv_text(kaisai_tsukihi)}")
    surface = decode_surface(track_code)
    dist_n = parse_int(kyori)
    _, fallback_name = decode_race_class(kyoso_shubetsu_code, kyoso_joken_code, "", kyoso_joken_meisho)
    race_name = strip_jv_text(kyosomei_hondai) or fallback_name

    tosu = parse_int(shusso_tosu)
    if tosu is None or tosu <= 0:
        tosu = parse_int(toroku_tosu)
        if tosu is not None and tosu <= 0:
            tosu = None

    pop = parse_int(tansho_ninkijun)
    if pop is not None and pop <= 0:
        pop = None

    futan = parse_int(futan_juryo)
    weight = round(futan / 10.0, 1) if futan is not None and futan > 0 else None

    hw, _ = decode_horse_weight(bataiju, "", "")
    corners = tuple(n for n in (parse_int(c) for c in (c1, c2, c3, c4)) if n is not None and n > 0)

    return PastRace(
        date=race_date_s,
        course=decode_course_name(keibajo_code),
        race_name=race_name,
        place=decode_past_place(kakutei_chakujun, ijo_kubun_code),
        field_size=tosu,
        popularity=pop,
        jockey=strip_jv_text(kishumei_ryakusho),
        weight=weight,
        distance=format_past_distance(dist_n, surface),
        time=format_soha_time(soha_time),
        condition=pick_track_condition(track_code, baba_shiba, baba_dirt),
        horse_weight=hw,
        corners=corners,
        last_3f=format_kohan_3f(kohan_3f),
        winner_or_second=format_winner_or_second(aiteuma_joho_1, time_sa),
    )


def build_horse(row: tuple[Any, ...], past_races: tuple[PastRace, ...] = ()) -> Horse:
    """Query 2 の1行から Horse を組み立てる。"""
    (
        _keibajo_code,
        _race_bango,
        _data_kubun,
        _data_sakusei_nengappi,
        wakuban,
        umaban,
        _ketto,
        bamei,
        seibetsu_code,
        barei,
        futan_juryo,
        kishumei_ryakusho,
        chokyoshimei_ryakusho,
        bataiju,
        zogen_fugo,
        zogen_sa,
        ijo_kubun_code,
        tansho_odds,
        tansho_ninkijun,
        sire,
        dam,
        dam_sire,
    ) = row

    num = parse_int(umaban)
    number = num if num is not None and num > 0 else 0
    waku = parse_int(wakuban)
    frame = waku if waku is not None and waku > 0 else None

    futan = parse_int(futan_juryo)
    weight = round(futan / 10.0, 1) if futan is not None and futan > 0 else None

    hw, hw_diff = decode_horse_weight(bataiju, zogen_fugo, zogen_sa)
    scratched = strip_jv_text(ijo_kubun_code) in IJO_SCRATCHED_CODES

    odds_raw = parse_int(tansho_odds)
    win_odds = None if scratched or odds_raw is None or odds_raw <= 0 else round(odds_raw / 10.0, 1)

    pop_raw = parse_int(tansho_ninkijun)
    popularity = None if scratched or pop_raw is None or pop_raw <= 0 else pop_raw

    return Horse(
        number=number,
        name=strip_jv_text(bamei),
        jockey=strip_jv_text(kishumei_ryakusho),
        scratched=scratched,
        frame=frame,
        sex_age=decode_sex_age(seibetsu_code, barei),
        weight=weight,
        trainer=strip_jv_text(chokyoshimei_ryakusho),
        horse_weight=hw,
        horse_weight_diff=hw_diff,
        win_odds=win_odds,
        popularity=popularity,
        sire=strip_jv_text(sire),
        dam=strip_jv_text(dam),
        dam_sire=strip_jv_text(dam_sire),
        past_races=past_races,
    )


def build_race(
    ra_row: tuple[Any, ...],
    horses: tuple[Horse, ...],
) -> tuple[Race, dict[str, Any]]:
    """Query 1 の1行と出走馬一覧から (Race, メタ辞書) を組み立てる。"""
    (
        kaisai_nen,
        kaisai_tsukihi,
        keibajo_code,
        race_bango,
        data_kubun,
        data_sakusei_nengappi,
        kyosomei_hondai,
        _kyosomei_ryakusho_10,
        grade_code,
        kyoso_shubetsu_code,
        kyoso_joken_code,
        kyoso_joken_meisho,
        juryo_shubetsu_code,
        kyori,
        track_code,
        hasso_jikoku,
        toroku_tosu,
        shusso_tosu,
        tenko_code,
        baba_shiba,
        baba_dirt,
    ) = ra_row

    code = strip_jv_text(keibajo_code)
    alpha, course_name = COURSE_CODES[code]
    rnum = int(strip_jv_text(race_bango))
    d = datetime.strptime(f"{strip_jv_text(kaisai_nen)}{strip_jv_text(kaisai_tsukihi)}", "%Y%m%d").date()
    race_id = make_race_id(d, alpha, rnum)

    race_class, fallback_name = decode_race_class(
        kyoso_shubetsu_code, kyoso_joken_code, juryo_shubetsu_code, kyoso_joken_meisho
    )
    name = strip_jv_text(kyosomei_hondai) or fallback_name
    surface = decode_surface(track_code)
    dist = parse_int(kyori) or 0
    track_condition = pick_track_condition(track_code, baba_shiba, baba_dirt)

    race = Race(
        race_id=race_id,
        date=d,
        course=alpha,
        course_name=course_name,
        number=rnum,
        name=name,
        surface=surface,
        distance=dist,
        post_time=parse_post_time(d, hasso_jikoku),
        horses=horses,
        race_class=race_class,
        grade=decode_grade(grade_code),
        track_condition=track_condition,
    )
    meta = {
        "data_created_date": format_ymd(data_sakusei_nengappi),
        "data_kubun": strip_jv_text(data_kubun),
        "weather": decode_weather(tenko_code),
        "toroku_tosu": parse_int(toroku_tosu),
        "shusso_tosu": parse_int(shusso_tosu),
    }
    return race, meta


# --------------------------------------------------------------------------
# 当日差分の純粋マージ関数
# --------------------------------------------------------------------------


# JRA 出馬表の騎手名に付く減量記号（★4kg, ▲3kg, ◇2kg, △2kg, ☆1kg）
_JOCKEY_ALLOWANCE_RE = re.compile(r"[▲△◇★☆]")
_JOCKEY_INITIAL_RE = re.compile(r"^([A-Z]+)\.(.*)$")


def _norm_person(name: str) -> str:
    """騎手名の比較用正規化（NFKC・減量記号除去・空白除去・中点→ピリオド・英字大文字化）。"""
    s = unicodedata.normalize("NFKC", name or "")
    s = _JOCKEY_ALLOWANCE_RE.sub("", s)
    s = re.sub(r"[\s\u3000]+", "", s)
    s = re.sub(r"[・･]+", ".", s)
    return s.upper()


def _split_jockey_initial(norm: str) -> tuple[str, str]:
    m = _JOCKEY_INITIAL_RE.match(norm)
    if m:
        return m.group(1), m.group(2)
    return "", norm


def classify_jockey_diff(base_jockey: str, jra_jockey: str) -> tuple[str, str]:
    """DB（JV略称）と JRA 出馬表の騎手名差を分類する純粋関数。

    Returns:
        (classification, reason)
        - ``"same"``: 記号・空白・全半角差のみで同一人物（変更なし）
        - ``"notation_diff"``: JV 4文字略称・外国人イニシャル省略など明白な表記差（変更なし扱い、別リストに記録）
        - ``"ambiguous_change"``: 3文字以上の包含はあるが明白ルール外（迷うケースは安全側＝変更として残し表記差可能性を付与）
        - ``"change"``: 明確な騎手変更

    判定ルールと限界:
      - 両者にラテン文字イニシャルがあり不一致（例: M.デム vs C.デムーロ）の場合は必ず ``"change"``（兄弟別人の誤同一視防止）。
      - 2文字以下の部分一致（同姓別人・1文字一致など）は一切同一視しない。
      - 完全な騎手コード名寄せは行わないため、カタカナ表記ゆれ・旧姓等は ``"change"`` 側に残る場合がある。
    """
    a = _norm_person(base_jockey)
    b = _norm_person(jra_jockey)
    if not a or not b or a == b:
        return "same", "exact_after_normalize"

    init_a, body_a = _split_jockey_initial(a)
    init_b, body_b = _split_jockey_initial(b)

    # 両方にイニシャルがあり不一致なら別人（例: M.デム vs C.デムーロ）
    if init_a and init_b and init_a != init_b:
        return "change", "initial_mismatch"

    # 1. 正規化文字列での JV 4文字切り詰め接頭辞一致（例: 吉村誠之 / 吉村誠之助, M.デム / M.デムーロ）
    short_full, long_full = (a, b) if len(a) < len(b) else (b, a)
    if len(short_full) == 4 and long_full.startswith(short_full):
        return "notation_diff", "jv_4char_prefix"

    # 2. 片方のみイニシャル付き（例: ルメール / C.ルメール, マーカン / T.マーカンド, プーシャ / A.プーシャン）
    if bool(init_a) != bool(init_b) and body_a and body_b:
        if body_a == body_b and len(body_a) >= 3:
            return "notation_diff", "initial_omitted"
        short_body, long_body = (body_a, body_b) if len(body_a) < len(body_b) else (body_b, body_a)
        if len(short_body) == 4 and long_body.startswith(short_body):
            return "notation_diff", "initial_omitted_4char_prefix"

    # 3. 迷うケース: 3文字以上の包含関係があるが明白な JV 4文字ルール外 → 変更として残し表記差可能性を付与
    if body_a and body_b:
        short_body, long_body = (body_a, body_b) if len(body_a) < len(body_b) else (body_b, body_a)
        if len(short_body) >= 3 and short_body in long_body:
            return "ambiguous_change", "partial_substring_3plus"

    return "change", "different_jockey"


def merge_today_diff(
    base_race: Race,
    jra_race: Race,
    *,
    track_condition_source: str = "",
    track_condition_from_race: str = "",
) -> tuple[Race, dict[str, Any]]:
    """DB 版の Race を土台に、JRA 版から当日差分5項目だけを重ねる純粋関数。

    重ねる項目:
      1. 馬場状態 (Race.track_condition)
      2. 馬体重 (Horse.horse_weight)
      3. 馬体重増減 (Horse.horse_weight_diff)
      4. 取消/除外 (Horse.scratched)
      5. 騎手変更 (Horse.jockey — 減量記号・JV4文字略称等の明白な表記差は別リストに分離)

    土台（馬名・枠番・性齢・斤量・調教師・血統・近走・レース名・距離・発走時刻等）は DB の値を維持する。
    """
    jra_by_num = {h.number: h for h in jra_race.horses}
    weights_updated = 0
    scratched_added: list[int] = []
    jockey_changes: list[dict[str, Any]] = []
    jockey_notation_diffs: list[dict[str, Any]] = []
    merged_horses: list[Horse] = []

    for h in base_race.horses:
        jh = jra_by_num.get(h.number)
        if jh is None:
            merged_horses.append(h)
            continue

        new_hw = jh.horse_weight if jh.horse_weight is not None else h.horse_weight
        new_hwd = jh.horse_weight_diff if jh.horse_weight_diff is not None else h.horse_weight_diff
        if (new_hw != h.horse_weight) or (new_hwd != h.horse_weight_diff):
            weights_updated += 1

        new_scratched = h.scratched or jh.scratched
        if new_scratched and not h.scratched:
            scratched_added.append(h.number)

        new_jockey = h.jockey
        if jh.jockey:
            kind, reason = classify_jockey_diff(h.jockey, jh.jockey)
            if kind == "change":
                jockey_changes.append({"number": h.number, "from": h.jockey, "to": jh.jockey})
                new_jockey = jh.jockey
            elif kind == "ambiguous_change":
                jockey_changes.append(
                    {
                        "number": h.number,
                        "from": h.jockey,
                        "to": jh.jockey,
                        "possible_notation_diff": True,
                    }
                )
                new_jockey = jh.jockey
            elif kind == "notation_diff":
                jockey_notation_diffs.append(
                    {"number": h.number, "from": h.jockey, "to": jh.jockey, "reason": reason}
                )

        merged_horses.append(
            replace(
                h,
                horse_weight=new_hw,
                horse_weight_diff=new_hwd,
                scratched=new_scratched,
                jockey=new_jockey,
            )
        )

    new_cond = jra_race.track_condition or base_race.track_condition
    track_cond_updated = bool(jra_race.track_condition and jra_race.track_condition != base_race.track_condition)
    if jra_race.track_condition:
        resolved_source = track_condition_source or "jra"
    elif base_race.track_condition:
        resolved_source = "db"
    else:
        resolved_source = "missing"
    merged = replace(base_race, horses=tuple(merged_horses), track_condition=new_cond)
    summary: dict[str, Any] = {
        "track_condition": new_cond,
        "track_condition_updated": track_cond_updated,
        "track_condition_status": "obtained" if new_cond else "missing",
        "track_condition_source": resolved_source,
        "weights_updated": weights_updated,
        "scratched_added": scratched_added,
        "jockey_changes": jockey_changes,
        "jockey_notation_diffs": jockey_notation_diffs,
    }
    if track_condition_from_race and resolved_source == "course_surface_detail":
        summary["track_condition_from_race"] = track_condition_from_race
    return merged, summary


# --------------------------------------------------------------------------
# SQL（すべて SELECT のみ）
# --------------------------------------------------------------------------

SQL_RACES_BY_DATE = """
SELECT kaisai_nen, kaisai_tsukihi, keibajo_code, race_bango,
       data_kubun, data_sakusei_nengappi,
       kyosomei_hondai, kyosomei_ryakusho_10, grade_code,
       kyoso_shubetsu_code, kyoso_joken_code, kyoso_joken_meisho, juryo_shubetsu_code,
       kyori, track_code, hasso_jikoku,
       toroku_tosu, shusso_tosu, tenko_code,
       babajotai_code_shiba, babajotai_code_dirt
FROM jvd_ra
WHERE kaisai_nen = %s
  AND kaisai_tsukihi = %s
  AND keibajo_code BETWEEN '01' AND '10'
  AND data_kubun IN ('1','2','3','4','5','6','7','A','B')
ORDER BY keibajo_code, race_bango
"""

SQL_ENTRIES_FOR_RACES = """
SELECT se.keibajo_code, se.race_bango, se.data_kubun, se.data_sakusei_nengappi,
       se.wakuban, se.umaban, se.ketto_toroku_bango, se.bamei,
       se.seibetsu_code, se.barei, se.futan_juryo,
       se.kishumei_ryakusho, se.chokyoshimei_ryakusho,
       se.bataiju, se.zogen_fugo, se.zogen_sa,
       se.ijo_kubun_code, se.tansho_odds, se.tansho_ninkijun,
       um.ketto_joho_01b, um.ketto_joho_02b, um.ketto_joho_05b
FROM jvd_se se
LEFT JOIN jvd_um um
  ON um.ketto_toroku_bango = se.ketto_toroku_bango
WHERE se.kaisai_nen = %s
  AND se.kaisai_tsukihi = %s
  AND se.keibajo_code = ANY(%s)
  AND se.race_bango = ANY(%s)
  AND se.data_kubun IN ('1','2','3','4','5','6','7','A','B')
ORDER BY se.keibajo_code, se.race_bango, se.umaban, se.ketto_toroku_bango
"""

SQL_PAST_RACES_FOR_HORSES = """
SELECT se.ketto_toroku_bango,
       se.kaisai_nen, se.kaisai_tsukihi, se.keibajo_code, se.race_bango,
       ra.kyosomei_hondai, ra.kyoso_shubetsu_code, ra.kyoso_joken_code, ra.kyoso_joken_meisho,
       ra.kyori, ra.track_code, ra.babajotai_code_shiba, ra.babajotai_code_dirt,
       ra.shusso_tosu, ra.toroku_tosu,
       se.kakutei_chakujun, se.ijo_kubun_code, se.tansho_ninkijun,
       se.kishumei_ryakusho, se.futan_juryo,
       se.soha_time, se.time_sa, se.bataiju,
       se.corner_1, se.corner_2, se.corner_3, se.corner_4,
       se.kohan_3f, se.aiteuma_joho_1
FROM jvd_se se
JOIN jvd_ra ra
  ON ra.kaisai_nen = se.kaisai_nen
 AND ra.kaisai_tsukihi = se.kaisai_tsukihi
 AND ra.keibajo_code = se.keibajo_code
 AND ra.race_bango = se.race_bango
WHERE se.ketto_toroku_bango = ANY(%s)
  AND (se.kaisai_nen || se.kaisai_tsukihi) < %s
  AND se.data_kubun IN ('7', 'A', 'B')
  AND ra.data_kubun IN ('7', 'A', 'B')
  AND se.ijo_kubun_code NOT IN ('1', '2', '3')
ORDER BY se.ketto_toroku_bango, se.kaisai_nen DESC, se.kaisai_tsukihi DESC, se.race_bango DESC
"""


# --------------------------------------------------------------------------
# 接続・結果型・リーダー本体
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class JvRaceCardResult:
    races: list[Race]
    in_db: bool
    data_created_date: str
    data_kubun: tuple[str, ...]
    race_meta: dict[str, dict[str, Any]]


def _default_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_dotenv(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class JvDbReader:
    """JV-Data PostgreSQL から出馬表のみを読み取る専用リーダー（SELECT 専用）。"""

    def __init__(
        self,
        config: JvDbConfig,
        *,
        connect_fn: Callable[[], Any] | None = None,
        port_open_fn: Callable[[str, int], bool] | None = None,
        run_fn: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        sleep_fn: Callable[[float], None] = _time.sleep,
    ):
        self.config = config
        self._connect_fn = connect_fn
        self._port_open_fn = port_open_fn or _default_port_open
        self._run_fn = run_fn
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._conn: Any = None
        self._prewarm_stop = threading.Event()
        self._prewarm_thread: threading.Thread | None = None

    def close(self) -> None:
        """保持している読み取り専用接続を閉じる。"""
        self._prewarm_stop.set()
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def prewarm(self) -> bool:
        """読み取り専用接続を事前に確立する。失敗しても例外を送出せず False を返す。"""
        if not self.config.enabled or self._prewarm_stop.is_set():
            return False
        with self._lock:
            if self._prewarm_stop.is_set():
                return False
            try:
                self._get_reusable_connection()
                return True
            except Exception as e:
                logger.warning("jv_db prewarm skipped/failed: %s", type(e).__name__)
                self._conn = None
                return False

    def start_prewarm(self, *, delay_sec: float = 0.3) -> threading.Thread | None:
        """常駐サーバ起動を遅らせないようバックグラウンド daemon スレッドでプリウォームを開始する。

        DB 無効設定時はスレッドを立てず一切接続しない。失敗してもプロセスを落とさない。
        短い遅延（既定 0.3 秒）を置くことで list-tools 等の短命プロセスでの不要な SSH 起動も抑える。
        """
        if not self.config.enabled:
            return None
        self._prewarm_stop.clear()

        def _worker() -> None:
            if delay_sec > 0 and self._prewarm_stop.wait(delay_sec):
                return
            self.prewarm()

        t = threading.Thread(target=_worker, name="jv-db-prewarm", daemon=True)
        self._prewarm_thread = t
        t.start()
        return t

    def _ensure_tunnel(self) -> None:
        if self._port_open_fn(self.config.host, self.config.port):
            return
        script = self.config.tunnel_script
        if script is None:
            raise JvDbConnectionError(
                f"DB ポート（{self.config.host}:{self.config.port}）に接続できず、"
                "tunnel_script も設定されていないため接続できません。"
            )
        if not script.is_file():
            raise JvDbConnectionError("設定された DB トンネル起動スクリプトが見つかりません。")
        try:
            proc = self._run_fn(
                ["bash", str(script), "start"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                start_new_session=True,
            )
        except Exception as e:
            raise JvDbConnectionError(f"DB トンネル起動スクリプトの実行に失敗しました: {type(e).__name__}") from e
        if proc.returncode != 0:
            raise JvDbConnectionError(f"DB トンネルの起動に失敗しました（終了コード {proc.returncode}）。")
        # SSH のポートフォワード確立が sleep 2 より僅かに遅れる場合に備え、最大 5 秒待つ
        for _ in range(20):
            if self._port_open_fn(self.config.host, self.config.port):
                return
            self._sleep_fn(0.25)
        raise JvDbConnectionError("DB トンネルを起動しましたが、DB ポートへの接続を確認できませんでした。")

    def _fetch_remote_env(self) -> dict[str, str]:
        ssh_host = self.config.ssh_host
        remote_env = self.config.remote_env_path
        if not ssh_host or not remote_env:
            raise JvDbConnectionError(
                "DB 認証情報の取得先（data.jv_db.ssh_host / remote_env_path）が設定されていません。"
            )
        if not _SAFE_SSH_HOST_RE.fullmatch(ssh_host):
            raise JvDbConnectionError("data.jv_db.ssh_host の形式が不正です。")
        if not _SAFE_REMOTE_PATH_RE.fullmatch(remote_env):
            raise JvDbConnectionError("data.jv_db.remote_env_path の形式が不正です。")

        cmd = ["ssh"]
        if self.config.ssh_config is not None:
            cmd.extend(["-F", str(self.config.ssh_config)])
        cmd.extend(["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host, f"cat {remote_env}"])

        try:
            proc = self._run_fn(cmd, capture_output=True, text=True, timeout=15, check=False)
        except Exception as e:
            raise JvDbConnectionError(f"SSH 経由の DB 認証情報取得に失敗しました: {type(e).__name__}") from e
        if proc.returncode != 0:
            raise JvDbConnectionError(f"SSH 経由の DB 認証情報取得に失敗しました（終了コード {proc.returncode}）。")

        parsed = _parse_dotenv(proc.stdout)
        missing = [k for k in ("POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD") if not parsed.get(k)]
        if missing:
            raise JvDbConnectionError(
                f"リモート .env に必要な接続項目が不足しています: {', '.join(missing)}"
            )
        return parsed

    def _read_local_env(self) -> dict[str, str]:
        path = self.config.local_env_path
        if path is None:
            raise JvDbConnectionError("data.jv_db.local_env_path が設定されていません。")
        if not path.is_file():
            raise JvDbConnectionError("data.jv_db.local_env_path で指定されたローカル .env ファイルが見つかりません。")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            raise JvDbConnectionError(f"ローカル .env ファイルの読み取りに失敗しました: {type(e).__name__}") from e
        parsed = _parse_dotenv(text)
        missing = [k for k in ("POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD") if not parsed.get(k)]
        if missing:
            raise JvDbConnectionError(
                f"ローカル .env に必要な接続項目が不足しています: {', '.join(missing)}"
            )
        return parsed

    def _load_env(self) -> dict[str, str]:
        if self.config.local_env_path is not None:
            return self._read_local_env()
        return self._fetch_remote_env()

    def _open_connection(self) -> Any:
        if self._connect_fn is not None:
            return self._connect_fn()

        self._ensure_tunnel()
        creds = self._load_env()

        try:
            import psycopg  # 遅延 import（DB 有効時のみ必要）
        except ImportError as e:
            raise JvDbConnectionError(
                "PostgreSQL ドライバ（psycopg）がインストールされていません。"
                "uv sync --extra postgres を実行してください。"
            ) from e

        try:
            conn = psycopg.connect(
                host=self.config.host,
                port=self.config.port,
                user=creds["POSTGRES_USER"],
                dbname=creds["POSTGRES_DB"],
                password=creds["POSTGRES_PASSWORD"],
                connect_timeout=self.config.connect_timeout_sec,
                autocommit=True,
                options="-c default_transaction_read_only=on",
            )
            conn.read_only = True
            return conn
        except Exception as e:
            # パスワード等の機密情報がエラー文字列に混ざらないよう例外型名だけ伝える
            raise JvDbConnectionError(f"PostgreSQL への接続に失敗しました: {type(e).__name__}") from e
        finally:
            creds.clear()

    def _get_reusable_connection(self) -> Any:
        if self._conn is not None and not getattr(self._conn, "closed", False):
            return self._conn
        self._conn = self._open_connection()
        return self._conn

    def _run_queries(
        self,
        conn: Any,
        *,
        nen: str,
        tsukihi: str,
        target_ymd: str,
        course: str | None,
        target_course_code: str | None,
        race_number: int | None,
        past_count: int,
    ) -> JvRaceCardResult:
        with conn.cursor() as cur:
            # 1. 対象日の JRA レース一覧（最大36件）
            cur.execute(SQL_RACES_BY_DATE, (nen, tsukihi))
            ra_rows = list(cur.fetchall())
            if not ra_rows:
                return JvRaceCardResult(
                    races=[],
                    in_db=False,
                    data_created_date="",
                    data_kubun=(),
                    race_meta={},
                )

            if course is not None and target_course_code is None:
                return JvRaceCardResult(
                    races=[],
                    in_db=True,
                    data_created_date="",
                    data_kubun=(),
                    race_meta={},
                )

            matched_ra: list[tuple[Any, ...]] = []
            for row in ra_rows:
                rc = strip_jv_text(row[2])
                rn = parse_int(row[3])
                if rc not in COURSE_CODES or rn is None:
                    continue
                if target_course_code is not None and rc != target_course_code:
                    continue
                if race_number is not None and rn != race_number:
                    continue
                matched_ra.append(row)

            if not matched_ra:
                return JvRaceCardResult(
                    races=[],
                    in_db=True,
                    data_created_date="",
                    data_kubun=(),
                    race_meta={},
                )

            matched_keys = {(strip_jv_text(r[2]), strip_jv_text(r[3])) for r in matched_ra}
            course_codes = sorted({k[0] for k in matched_keys})
            race_bangos = sorted({k[1] for k in matched_keys})

            # 2. 出走馬＋血統（まとめて1クエリ）
            cur.execute(SQL_ENTRIES_FOR_RACES, (nen, tsukihi, course_codes, race_bangos))
            se_rows = [
                r for r in cur.fetchall()
                if (strip_jv_text(r[0]), strip_jv_text(r[1])) in matched_keys
            ]

            # 3. 近走（必要なときだけ対象馬まとめて1クエリ・N+1 回避）
            past_by_ketto: dict[str, list[PastRace]] = {}
            if past_count != 0 and se_rows:
                kettos = sorted({strip_jv_text(r[6]) for r in se_rows if strip_jv_text(r[6])})
                if kettos:
                    cur.execute(SQL_PAST_RACES_FOR_HORSES, (kettos, target_ymd))
                    for prow in cur.fetchall():
                        p_ketto = strip_jv_text(prow[0])
                        p_ymd = f"{strip_jv_text(prow[1])}{strip_jv_text(prow[2])}"
                        # 念のため Python 側でも未来リーク防止を再確認
                        if not p_ymd or p_ymd >= target_ymd:
                            continue
                        bucket = past_by_ketto.setdefault(p_ketto, [])
                        if past_count > 0 and len(bucket) >= past_count:
                            continue
                        bucket.append(build_past_race(prow))

        # Race オブジェクトへ組み立て
        entries_by_race: dict[tuple[str, str], list[Horse]] = {}
        created_dates: list[str] = []
        kubuns: set[str] = set()

        for srow in se_rows:
            key = (strip_jv_text(srow[0]), strip_jv_text(srow[1]))
            ketto = strip_jv_text(srow[6])
            pasts = tuple(past_by_ketto.get(ketto, ()))
            entries_by_race.setdefault(key, []).append(build_horse(srow, past_races=pasts))
            sd = format_ymd(srow[3])
            if sd:
                created_dates.append(sd)

        races: list[Race] = []
        race_meta: dict[str, dict[str, Any]] = {}
        for rrow in matched_ra:
            key = (strip_jv_text(rrow[2]), strip_jv_text(rrow[3]))
            horses = tuple(sorted(entries_by_race.get(key, ()), key=lambda h: h.number))
            race, meta = build_race(rrow, horses)
            races.append(race)
            race_meta[race.race_id] = meta
            if meta["data_created_date"]:
                created_dates.append(meta["data_created_date"])
            if meta["data_kubun"]:
                kubuns.add(meta["data_kubun"])

        races.sort(key=lambda r: (r.course, r.number))
        latest_created = max(created_dates) if created_dates else ""
        return JvRaceCardResult(
            races=races,
            in_db=True,
            data_created_date=latest_created,
            data_kubun=tuple(sorted(kubuns)),
            race_meta=race_meta,
        )

    def get_race_cards(
        self,
        race_date: date,
        course: str | None = None,
        race_number: int | None = None,
        *,
        past_count: int = 0,
    ) -> JvRaceCardResult:
        """指定日の出馬表を DB から読み取る。

        Args:
            race_date: 対象日
            course: 競馬場（例: HANSHIN / 阪神 / 09）。省略時は全場
            race_number: レース番号（1〜12）。省略時は全レース
            past_count: 近走件数（0=取得しない、正数=指定件数、-1=全走）
        """
        if past_count < -1:
            raise ValueError("past_count は -1（全走）または 0 以上の整数で指定してください。")

        target_course_code: str | None = None
        if course is not None:
            target_course_code = course_to_code(course)
            # 不明な競馬場名でも、対象日自体が DB にあるかは判定できるようにしておく

        nen = f"{race_date:%Y}"
        tsukihi = f"{race_date:%m%d}"
        target_ymd = f"{race_date:%Y%m%d}"

        # テスト用の注入 connect_fn は都度開閉する
        if self._connect_fn is not None:
            try:
                conn = self._connect_fn()
            except JvDbError:
                raise
            except Exception as e:
                raise JvDbConnectionError(f"DB 接続中に予期しないエラーが発生しました: {type(e).__name__}") from e
            try:
                with conn:
                    return self._run_queries(
                        conn,
                        nen=nen,
                        tsukihi=tsukihi,
                        target_ymd=target_ymd,
                        course=course,
                        target_course_code=target_course_code,
                        race_number=race_number,
                        past_count=past_count,
                    )
            except JvDbError:
                raise
            except Exception as e:
                raise JvDbConnectionError(f"DB クエリ実行に失敗しました: {type(e).__name__}") from e
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        # 実運用: 読み取り専用・autocommit 接続を再利用し、切断時のみ1回再接続する（パスワードは保持しない）
        with self._lock:
            for attempt in range(2):
                reused = self._conn is not None and not getattr(self._conn, "closed", False)
                try:
                    conn = self._get_reusable_connection()
                    return self._run_queries(
                        conn,
                        nen=nen,
                        tsukihi=tsukihi,
                        target_ymd=target_ymd,
                        course=course,
                        target_course_code=target_course_code,
                        race_number=race_number,
                        past_count=past_count,
                    )
                except JvDbError:
                    self._conn = None
                    raise
                except Exception as e:
                    if self._conn is not None:
                        try:
                            self._conn.close()
                        except Exception:
                            pass
                        self._conn = None
                    if reused and attempt == 0:
                        logger.warning("jv_db connection dropped; reconnecting once")
                        continue
                    raise JvDbConnectionError(f"DB クエリ実行に失敗しました: {type(e).__name__}") from e
            raise JvDbConnectionError("DB への再接続に失敗しました。")
