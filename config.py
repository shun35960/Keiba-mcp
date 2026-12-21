"""config.toml の読み込みと検証。読み込んだ設定は MCP ツールには一切公開しない。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.toml"

# guard.race_scope の値。既定は allowed_race_numbers（11R）だけ
RACE_SCOPE_MAIN = "11r_only"
RACE_SCOPE_GRADED = "11r_and_graded"  # allowed_race_numbers に加えて重賞（G・リステッド・J・G）も許可

# netkeiba のリクエスト間隔の下限（秒）。アカウントの通信制限を避けるため、これより短くできない
NETKEIBA_MIN_INTERVAL = 3.0
# Bitwarden Secrets Manager で netkeiba の認証情報を探すときのキー名（既定）
DEFAULT_SECRET_KEYS = {"netkeiba_id": "SC_NetkeibaId", "netkeiba_password": "SC_NetkeibaPassword"}


@dataclass(frozen=True)
class GuardConfig:
    per_race_limit: int
    weekly_limit: int
    loss_stop_threshold: int
    bet_unit: int
    allowed_race_numbers: frozenset[int]  # 空なら全レース許可
    race_scope: str = RACE_SCOPE_MAIN
    sunday_reserve: int = 0  # 日曜分として週上限から必ず残す額（0 = 無効）
    saturday_limit: int = 0  # 土曜のレースへの1日上限（0 = 無効）
    sunday_limit: int = 0  # 日曜側の上限（monday_limit が 0 ならその週の月曜と共有）（0 = 無効）
    monday_limit: int = 0  # 月曜（祝日開催）の1日上限。0 なら月曜は sunday_limit を日曜と共有


@dataclass(frozen=True)
class JvDbConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 15432
    connect_timeout_sec: int = 10
    tunnel_script: Path | None = None
    ssh_host: str = ""
    ssh_config: Path | None = None
    remote_env_path: str = ""
    local_env_path: Path | None = None


@dataclass(frozen=True)
class ModelConfig:
    predictions_dir: Path | None = None
    infer_command_hint: str = ""


@dataclass(frozen=True)
class AppConfig:
    guard: GuardConfig
    data_source: str
    dummy_instant_results: bool
    voter_mode: str
    db_path: Path
    jra_request_interval: float = 3.0
    jra_cache_path: Path = Path("cache.sqlite")
    jra_user_agent: str = "keiba-mcp (personal use)"
    credentials_provider: str = "bitwarden"
    bws_keychain_service: str = "keiba-mcp"
    bws_keychain_account: str = "bws-access-token"
    bws_path: str = "bws"
    bws_secret_ids: dict[str, str] = field(default_factory=dict)
    bws_token_file: Path | None = None
    browser_confirm: str = "manual"
    browser_manual_confirm_timeout_sec: int = 180
    browser_channel: str | None = "chrome"
    browser_headless: bool = False
    browser_debug_dir: Path | None = None
    browser_external_confirm_timeout_sec: int = 300
    browser_proxy_server: str | None = None
    browser_tls_ca_file: Path | None = None
    browser_ignore_https_errors: bool = False
    bws_secret_keys: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SECRET_KEYS))
    insights_dir: Path = Path("insights")
    netkeiba_cache_path: Path = Path("netkeiba_cache.sqlite")
    netkeiba_request_interval: float = NETKEIBA_MIN_INTERVAL
    netkeiba_user_agent: str = "keiba-mcp (personal use)"
    jv_db: JvDbConfig = field(default_factory=JvDbConfig)
    model: ModelConfig = field(default_factory=ModelConfig)


def _positive_int(section: dict, key: str) -> int:
    v = section.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ValueError(f"config.toml: guard.{key} は正の整数で指定してください（現在: {v!r}）")
    return v


def _relative_to(base: Path, value: object) -> Path:
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else base / path


def load_config(path: str | os.PathLike | None = None) -> AppConfig:
    """設定を読む。path 省略時は環境変数 KEIBA_CONFIG、なければリポジトリ直下の config.toml。"""
    p = Path(path or os.environ.get("KEIBA_CONFIG") or DEFAULT_CONFIG_PATH).resolve()
    with p.open("rb") as f:
        raw = tomllib.load(f)

    g = raw.get("guard", {})
    numbers = g.get("allowed_race_numbers", [])
    if not isinstance(numbers, list) or not all(isinstance(n, int) and 1 <= n <= 12 for n in numbers):
        raise ValueError("config.toml: guard.allowed_race_numbers は 1〜12 の整数の配列で指定してください")
    race_scope = g.get("race_scope", RACE_SCOPE_MAIN)
    if race_scope not in (RACE_SCOPE_MAIN, RACE_SCOPE_GRADED):
        raise ValueError(f"config.toml: guard.race_scope は \"{RACE_SCOPE_MAIN}\" か \"{RACE_SCOPE_GRADED}\" を指定してください")
    sunday_reserve = g.get("sunday_reserve", 0)
    if not isinstance(sunday_reserve, int) or isinstance(sunday_reserve, bool) or sunday_reserve < 0:
        raise ValueError("config.toml: guard.sunday_reserve は 0 以上の整数で指定してください")
    saturday_limit = g.get("saturday_limit", 0)
    if not isinstance(saturday_limit, int) or isinstance(saturday_limit, bool) or saturday_limit < 0:
        raise ValueError("config.toml: guard.saturday_limit は 0 以上の整数で指定してください")
    sunday_limit = g.get("sunday_limit", 0)
    if not isinstance(sunday_limit, int) or isinstance(sunday_limit, bool) or sunday_limit < 0:
        raise ValueError("config.toml: guard.sunday_limit は 0 以上の整数で指定してください")
    monday_limit = g.get("monday_limit", 0)
    if not isinstance(monday_limit, int) or isinstance(monday_limit, bool) or monday_limit < 0:
        raise ValueError("config.toml: guard.monday_limit は 0 以上の整数で指定してください")
    guard = GuardConfig(
        per_race_limit=_positive_int(g, "per_race_limit"),
        weekly_limit=_positive_int(g, "weekly_limit"),
        loss_stop_threshold=_positive_int(g, "loss_stop_threshold"),
        bet_unit=_positive_int(g, "bet_unit"),
        allowed_race_numbers=frozenset(numbers),
        race_scope=race_scope,
        sunday_reserve=sunday_reserve,
        saturday_limit=saturday_limit,
        sunday_limit=sunday_limit,
        monday_limit=monday_limit,
    )

    data = raw.get("data", {})
    voter = raw.get("voter", {})
    db = raw.get("db", {})
    db_path = Path(db.get("path", "db.sqlite"))
    if not db_path.is_absolute():
        db_path = p.parent / db_path

    jra = data.get("jra", {})
    interval = jra.get("request_interval_sec", 3)
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval < 1:
        raise ValueError("config.toml: data.jra.request_interval_sec は 1 秒以上で指定してください（取得元に負荷をかけないため）")
    cache_path = Path(jra.get("cache_path", "cache.sqlite"))
    if not cache_path.is_absolute():
        cache_path = p.parent / cache_path

    nk = data.get("netkeiba", {})
    nk_interval = nk.get("request_interval_sec", NETKEIBA_MIN_INTERVAL)
    if not isinstance(nk_interval, (int, float)) or isinstance(nk_interval, bool) or nk_interval < NETKEIBA_MIN_INTERVAL:
        raise ValueError("config.toml: data.netkeiba.request_interval_sec は 3 秒以上で指定してください（通信制限を避けるため）")

    jv = data.get("jv_db", {})
    if "password" in jv or "postgres_password" in jv:
        raise ValueError(
            "config.toml: data.jv_db にパスワードは書けません。"
            "remote_env_path または local_env_path から都度取得する設定を使ってください"
        )
    jv_port = jv.get("port", 15432)
    if not isinstance(jv_port, int) or isinstance(jv_port, bool) or not 1 <= jv_port <= 65535:
        raise ValueError("config.toml: data.jv_db.port は 1〜65535 の整数で指定してください")
    jv_timeout = jv.get("connect_timeout_sec", 10)
    if not isinstance(jv_timeout, int) or isinstance(jv_timeout, bool) or jv_timeout <= 0:
        raise ValueError("config.toml: data.jv_db.connect_timeout_sec は正の整数で指定してください")
    tunnel_raw = str(jv.get("tunnel_script", "") or "").strip()
    ssh_cfg_raw = str(jv.get("ssh_config", "") or "").strip()
    local_env_raw = str(jv.get("local_env_path", "") or "").strip()
    jv_db_cfg = JvDbConfig(
        enabled=bool(jv.get("enabled", False)),
        host=str(jv.get("host", "127.0.0.1") or "127.0.0.1").strip(),
        port=jv_port,
        connect_timeout_sec=jv_timeout,
        tunnel_script=_relative_to(p.parent, tunnel_raw) if tunnel_raw else None,
        ssh_host=str(jv.get("ssh_host", "") or "").strip(),
        ssh_config=_relative_to(p.parent, ssh_cfg_raw) if ssh_cfg_raw else None,
        remote_env_path=str(jv.get("remote_env_path", "") or "").strip(),
        local_env_path=_relative_to(p.parent, local_env_raw) if local_env_raw else None,
    )

    model_raw = raw.get("model", {})
    pred_dir_raw = str(model_raw.get("predictions_dir", "") or "").strip()
    model_cfg = ModelConfig(
        predictions_dir=_relative_to(p.parent, pred_dir_raw) if pred_dir_raw else None,
        infer_command_hint=str(model_raw.get("infer_command_hint", "") or "").strip(),
    )

    cred = raw.get("credentials", {})
    provider = cred.get("provider", "bitwarden")
    if provider not in ("bitwarden", "env"):
        raise ValueError("config.toml: credentials.provider は \"bitwarden\" か \"env\" を指定してください")
    bw = cred.get("bitwarden", {})
    secret_ids = {str(k): str(v) for k, v in bw.get("secret_ids", {}).items()}
    secret_keys = {**DEFAULT_SECRET_KEYS, **{str(k): str(v) for k, v in bw.get("secret_keys", {}).items()}}
    token_file = str(bw.get("token_file", "") or "").strip()
    token_path = None
    if token_file:
        token_path = Path(token_file).expanduser()
        if not token_path.is_absolute():
            token_path = p.parent / token_path

    vb = voter.get("browser", {})
    confirm = vb.get("confirm", "manual")
    if confirm not in ("manual", "auto", "external"):
        raise ValueError("config.toml: voter.browser.confirm は \"manual\"・\"auto\"・\"external\" のいずれかを指定してください")
    if "proxy_username" in vb or "proxy_password" in vb:
        raise ValueError(
            "config.toml: プロキシのユーザー名・パスワードは config.toml に書かず、"
            "環境変数 KEIBA_PROXY_USERNAME / KEIBA_PROXY_PASSWORD（または HTTPS_PROXY の URL）で渡してください"
        )
    ca = str(vb.get("tls_ca_file", "") or "").strip()
    ca_path = None
    if ca:
        ca_path = Path(ca).expanduser()
        if not ca_path.is_absolute():
            ca_path = p.parent / ca_path
    external_timeout = vb.get("external_confirm_timeout_sec", 300)
    if not isinstance(external_timeout, int) or isinstance(external_timeout, bool) or external_timeout <= 0:
        raise ValueError("config.toml: voter.browser.external_confirm_timeout_sec は正の整数で指定してください")
    if voter.get("mode", "dry_run") not in ("dry_run", "browser"):
        raise ValueError("config.toml: voter.mode は \"dry_run\" か \"browser\" を指定してください")
    debug_dir = vb.get("debug_dir", "captures/voter")
    debug_path = None if not debug_dir else (Path(debug_dir) if Path(debug_dir).is_absolute() else p.parent / debug_dir)

    return AppConfig(
        guard=guard,
        data_source=data.get("source", "dummy"),
        dummy_instant_results=bool(data.get("dummy", {}).get("instant_results", False)),
        voter_mode=voter.get("mode", "dry_run"),
        db_path=db_path,
        jra_request_interval=float(interval),
        jra_cache_path=cache_path,
        jra_user_agent=str(jra.get("user_agent", "keiba-mcp (personal use)")),
        credentials_provider=provider,
        bws_keychain_service=str(bw.get("keychain_service", "keiba-mcp")),
        bws_keychain_account=str(bw.get("keychain_account", "bws-access-token")),
        bws_path=str(bw.get("bws_path", "bws")),
        bws_secret_ids=secret_ids,
        bws_token_file=token_path,
        browser_confirm=confirm,
        browser_manual_confirm_timeout_sec=int(vb.get("manual_confirm_timeout_sec", 180)),
        browser_channel=(vb.get("browser_channel", "chrome") or None),
        # 人間がブラウザで OK を押す manual のときは headless にしない（auto・external は画面が無くてもよい）
        browser_headless=bool(vb.get("headless", False)) and confirm in ("auto", "external"),
        browser_debug_dir=debug_path,
        browser_external_confirm_timeout_sec=external_timeout,
        browser_proxy_server=(str(vb.get("proxy_server", "") or "").strip() or None),
        browser_tls_ca_file=ca_path,
        browser_ignore_https_errors=bool(vb.get("ignore_https_errors", False)),
        bws_secret_keys=secret_keys,
        insights_dir=_relative_to(p.parent, nk.get("insights_dir", "insights")),
        netkeiba_cache_path=_relative_to(p.parent, nk.get("cache_path", "netkeiba_cache.sqlite")),
        netkeiba_request_interval=float(nk_interval),
        netkeiba_user_agent=str(nk.get("user_agent", "keiba-mcp (personal use)")),
        jv_db=jv_db_cfg,
        model=model_cfg,
    )
