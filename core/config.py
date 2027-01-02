import hashlib
import json
import os
import re
from copy import deepcopy
from pathlib import Path

import yaml

from utils.scrapling_profiles import is_scrapling_feed_config, validate_scrapling_config

# 支持本地开发、Docker bind-mount 或显式环境变量覆盖
_DEFAULT_CONFIG_CANDIDATES = (
    "/app/config.yaml",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml"),
    "/root/ai-rss-filter/config.yaml",
)
CONFIG_PATH = os.environ.get("AI_FILTER_CONFIG_PATH") or next(
    (path for path in _DEFAULT_CONFIG_CANDIDATES if os.path.exists(path)),
    _DEFAULT_CONFIG_CANDIDATES[-1],
)

DEFAULTS = {
    "threshold": {"pass": 7, "notify": 9, "similarity": 0.42},
    "max_entries": 15,
    "max_workers": 5,
    "cache_ttl": 600,
    # 0 表示关闭；Dashboard 页面自动重载间隔（秒）
    "dashboard_auto_refresh_seconds": 0,
    "similarity_window_hours": 72,
    # 单次 HTTP 拉取总时间预算（秒）；连接、TLS、响应头、正文与重试退避共享。
    # 多请求发布方适配器按每次请求分别计时，不承诺整个适配器的总耗时上限。
    "rss_timeout": 10,
    # 单源 HTTP 拉取最大尝试次数（含首次，在总预算内）；连接抖动时有效；>=2
    "rss_max_fetch_attempts": 3,
    # RSS/Atom 可被正常解析但连续无可用条目时，标记数据质量退化；不影响容器健康。
    "feed_health": {"empty_degraded_after": 3},
    # 0=自动：约 2*cache_ttl；>0 为「距上次全量拉源超此秒数则标 stale」
    "staleness_warn_seconds": 0,
    "blacklist": [
        "新股申购", "中签结果", "分红派息", "股权登记",
        "限售解禁", "股东减持", "回购进度", "业绩快报",
        "业绩预告", "中报预告", "年报预告", "季报预告",
        "股票期权", "股票激励", "增发上市", "IPO",
        "转债申购", "可转债", "配股配息", "除权除息",
        "停牌复牌", "风险提示", "交易异动"
    ],
    "prompts": {},
    "prompt_matchers": [],
    "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
    "security": {
        "api_key": "",
        "allow_query_api_key": False,
        # SSRF: production accepts only exact configured feed endpoints.
        "allow_unconfigured_feed_urls": False,
        # Host-published non-loopback web ingress. Default false: Compose binds
        # loopback only. Setting true on the *merged* config also requires
        # dashboard authentication (api_key + session secret).
        "allow_public_web_ingress": False,
        "cors_allowed_origins": "*",
    },
    "highlight_keywords": [],
    "output": {"max_items": 10},
    "local_scoring": {"enabled": True, "rules": [], "default_score": 5, "default_tag": "未知"},
    "multi_max_workers": 3,
    # 未过线条目是否写入 news_cache，避免同一条反复调用 LLM（仅按 link 去重）
    "cache_rejected_entries": True,
    # 仅当 local_scoring 有规则命中且该规则分数 <= 此值时跳过 LLM（0=关闭快筛）
    "local_fast_reject_max_rule_score": 0,
    # HTTP 成功但严格内容校验失败时，默认不追加模型重试；生产配置可显式开启。
    "llm_semantic_repair": {"enabled": False},
    # 低于此分数不生成 AI 摘要（少一次 API）；0=与关闭摘要相同效果由 generate_summary 控制
    "summary_min_score": 7.0,
    "backtest": {"signal_retention_days": 400},
    # One shared default for the dashboard, public card and /briefing route.
    # Explicit ?hours= remains supported for historical/extended views.
    "briefing": {"default_hours": 24},
    # Briefing assembly is a read-side presentation policy.  It deliberately
    # stays outside the scoring strategy fingerprint so changing quotas never
    # creates a new score cohort.
    "briefing_assembly": {
        "enabled": False,
        "candidate_multiplier": 4,
        "max_themes": 4,
        "max_articles_per_theme": 3,
        "max_share_ratio": 0.4,
        "reserved_non_head_slots": 1,
        "grounding": {
            "enabled": False,
            "min_distinct_hits": 2,
            "require_strong_hit": True,
            "validate_direction": True,
            "on_fail": "deterministic_fallback",
        },
    },
    "scoring_strategy_version": "",
    "feeds": [],
}


class ConfigError(ValueError):
    """配置结构非法：启动或热重载时立即失败，而不是在业务路径深处崩溃。"""


# DEFAULTS 是形状的唯一定义来源；下列键在既有用法里接受多个形状。
_SHAPE_EXCEPTIONS = {
    # null 表示"不启用 CORS"，routes/shared.py 按 falsy 处理。
    ("security", "cors_allowed_origins"): (str, list, type(None)),
    # Telegram Bot API 的 chat_id 既接受字符串也接受整数。
    ("telegram", "chat_id"): (str, int),
    # 这两个列表只被 `if value:` 消费，null 等价于空列表。
    ("blacklist",): (list, type(None)),
    ("highlight_keywords",): (list, type(None)),
}

# 列表项必须是字符串的段；feeds / prompt_matchers 的项另按 mapping 校验。
_STRING_LIST_KEYS = ("blacklist", "highlight_keywords")


def _shape_name(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "mapping"
    if isinstance(value, list):
        return "list"
    if value is None:
        return "null"
    return type(value).__name__


def _type_shape_name(value: type) -> str:
    return {
        bool: "bool",
        int: "int",
        float: "float",
        str: "str",
        dict: "mapping",
        list: "list",
    }.get(value, value.__name__)


def _matches_shape(expected, actual, allowed=None) -> bool:
    for wanted in allowed or (expected,):
        if isinstance(wanted, type):
            if wanted is bool:
                if isinstance(actual, bool):
                    return True
            elif wanted in (int, float):
                if isinstance(actual, (int, float)) and not isinstance(actual, bool):
                    return True
            elif isinstance(actual, wanted):
                return True
        elif isinstance(wanted, bool):
            if isinstance(actual, bool):
                return True
        elif isinstance(wanted, (int, float)):
            # int 与 float 在阈值/间隔类配置里可互换，bool 不算数值。
            if isinstance(actual, (int, float)) and not isinstance(actual, bool):
                return True
        elif isinstance(wanted, (dict, list, str)):
            if isinstance(actual, type(wanted)):
                return True
        elif actual is wanted:
            return True
    return False


def _shape_label(expected, allowed=None) -> str:
    def label(value) -> str:
        if isinstance(value, type):
            return _type_shape_name(value)
        return _shape_name(value)

    if not allowed:
        return label(expected)
    return " 或 ".join(label(item) for item in allowed)


def _collect_shape_errors(expected, actual, segments, errors, allowed=None) -> None:
    path = ".".join(segments) or "<root>"
    if not _matches_shape(expected, actual, allowed):
        errors.append(
            f"{path} 期望 {_shape_label(expected, allowed)}，实际 {_shape_name(actual)}"
        )
        return
    if not isinstance(actual, dict):
        return
    for key, default_value in expected.items():
        if key not in actual:
            continue
        child_segments = segments + (key,)
        _collect_shape_errors(
            default_value,
            actual[key],
            child_segments,
            errors,
            _SHAPE_EXCEPTIONS.get(child_segments),
        )


def _list_section(cfg: dict, key: str) -> list:
    value = cfg.get(key)
    return value if isinstance(value, list) else []


def _collect_item_errors(cfg: dict, errors: list) -> None:
    for key in _STRING_LIST_KEYS:
        for index, item in enumerate(_list_section(cfg, key)):
            if not isinstance(item, str):
                errors.append(f"{key}[{index}] 期望 str，实际 {_shape_name(item)}")
    for index, matcher in enumerate(_list_section(cfg, "prompt_matchers")):
        if not isinstance(matcher, dict):
            errors.append(
                f"prompt_matchers[{index}] 期望 mapping，实际 {_shape_name(matcher)}"
            )
    for index, feed in enumerate(_list_section(cfg, "feeds")):
        if not isinstance(feed, dict):
            errors.append(f"feeds[{index}] 期望 mapping，实际 {_shape_name(feed)}")
            continue
        if "url" in feed and not isinstance(feed["url"], str):
            errors.append(
                f"feeds[{index}].url 期望 str，实际 {_shape_name(feed['url'])}"
            )


def _validate_config_shape(cfg: dict) -> None:
    """一次性列出所有形状错误，避免修一个报一个。"""
    errors: list = []
    _collect_shape_errors(DEFAULTS, cfg, (), errors)
    _collect_item_errors(cfg, errors)
    try:
        validate_scrapling_config(cfg)
    except ValueError as exc:
        errors.append(str(exc))
    if errors:
        raise ConfigError("配置结构非法：" + "；".join(errors))


def _merge(base, override):
    for k, v in override.items():
        if isinstance(v, dict) and k in base and isinstance(base[k], dict):
            _merge(base[k], v)
        else:
            base[k] = v


_INCLUDE_KEY = "include"
_MAX_INCLUDE_DEPTH = 8


def _read_yaml_mapping(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise TypeError("配置文件顶层必须是 YAML mapping")
    return data


def _include_target(base_dir: Path, value) -> Path:
    """Resolve one include, refusing absolute paths, traversal and symlink escapes."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"include 必须是非空相对路径，实际 {_shape_name(value)}")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ConfigError(f"include 必须是配置目录内的相对路径：{value}")
    target = (base_dir / relative).resolve()
    try:
        target.relative_to(base_dir)
    except ValueError as exc:
        raise ConfigError(f"include 越出配置目录：{value}") from exc
    if not target.is_file():
        raise ConfigError(f"include 文件不存在：{value}")
    return target


def _merge_config_file(path: Path, stack: tuple[Path, ...]) -> dict:
    resolved = path.resolve()
    if resolved in stack:
        raise ConfigError(f"include 循环引用：{resolved}")
    if len(stack) >= _MAX_INCLUDE_DEPTH:
        raise ConfigError(f"include 嵌套超过 {_MAX_INCLUDE_DEPTH} 层")
    data = _read_yaml_mapping(resolved)
    includes = data.pop(_INCLUDE_KEY, [])
    if includes is None:
        includes = []
    if not isinstance(includes, list):
        raise ConfigError("include 必须是字符串列表")
    merged: dict = {}
    for item in includes:
        included = _merge_config_file(_include_target(resolved.parent, item), stack + (resolved,))
        _merge(merged, included)
    # The including file always wins over what it includes.
    _merge(merged, data)
    return merged


def load_config_file(path) -> dict:
    """读取配置并展开 include，返回未补默认值、未应用环境变量的原始 mapping。

    Include paths are relative to the including file's directory. Later entries
    override earlier ones; the including file overrides every include. The
    directive itself never reaches the runtime config or the strategy
    fingerprint.
    """
    return _merge_config_file(Path(path), ())


def _strategy_file_content(rel_path: str, content: bytes) -> bytes:
    # Capacity limits bound retained evidence, not scoring inputs or outputs.
    # Freeze them at the audited baseline so a capacity change cannot
    # invalidate cached scores or continuation identities.
    if rel_path == "services/natural_score_continuations.py":
        content = re.sub(rb"(?m)^MAX_ACTIVE_RECORDS = [0-9]+$",
                         b"MAX_ACTIVE_RECORDS = 128", content)
        content = re.sub(rb"(?m)^MAX_RECORDS = [0-9]+$",
                         b"MAX_RECORDS = 4096", content)
    return content


def _strategy_code_digest() -> str:
    """Hash the source files that determine the scoring strategy."""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rel_paths = [
        "core/processor.py",
        "core/relevance.py",
        "services/natural_scoring.py",
        "services/natural_score_continuations.py",
        "services/publisher_feeds.py",
        "core/scorer.py",
        "core/score_evidence.py",
        "scoring_provenance.py",
        "core/prompts.py",
        "core/user_feedback.py",
    ]
    h = hashlib.sha256()
    for rel_path in rel_paths:
        path = os.path.join(base_dir, rel_path)
        try:
            with open(path, "rb") as f:
                h.update(rel_path.encode("utf-8"))
                h.update(_strategy_file_content(rel_path, f.read()))
        except OSError:
            continue
    return h.hexdigest()


def _strategy_code_fingerprint() -> str:
    """Keep audited scoring-neutral code changes on the existing strategy."""
    digest = _strategy_code_digest()
    # Post-deploy P0-A/P0-B verification-only reconciliation and missing-title
    # isolation leave normal scoring inputs, routing, normalization, thresholds
    # and outputs unchanged. Keep the audited baseline fingerprint only for the
    # exact full digest; any source edit falls through to its own prefix.
    if digest == "537f00bc6320bfc0f0ec720c04608896cf643d9669c0b3229b15f34e24f95e15":
        return "23367c0cabf5"
    # Phase 1C adds durable Scrapling worker handoff, read-side publication
    # precision metadata and natural continuation metadata fields. Those paths
    # never alter prompts, thresholds, normalization, scoring or outputs for
    # existing sources; match the exact audited full digests only. The second
    # digest is the R1 revision adding durable terminal decisions/observations,
    # per-link proof audit and pause-aware continuation isolation with identical
    # existing-source scoring semantics; later digests preserve legacy
    # ledger/mock compatibility, ordinary-source metadata fallback and
    # R2-Lite source-bound pause / drained-journal/read-side compatibility.
    if digest in {
        "b7da148077c1d06613f16b0ee1d83ebb929d283782f7c3d06b45b23c30609681",
        "d5f79f5ff865030f0293730859568e3fc4e78ce3c3de76a66b288c03619203c8",
        "3bfb07eab49beb40a727b3e4a1faa2064e52ea494be4e61a07b807ea7d841bdf",
        "b69af3316a7960b065c01f45f6e985d73ce10d6ed4373586048fbf40bd962637",
        "2f18ab668b832cdf2f0281b153b82a51e13b835f32e2cf92fb65960479edef2f",
        # Batch B R1/R2/R3: complete rendering, strict public alias/masking
        # and detached public response copies; scoring inputs and outputs stay
        # unchanged for all existing sources.
        "3f53da69cbff33ddb81acee7291df507021460d748eb7bc054c2df8ab6a8e466",
    }:
        return "23367c0cabf5"
    # Ingestion/SQLite recovery hardening preserves the exact scoring contract:
    # same prompts, routing, normalization, thresholds, scores and verdict reuse.
    # Match only the complete audited digest; any source edit falls through.
    if digest == "791acb752f4a8bb3bfe0fd7e606043024c26e118355f69d96926de319158d0ee":
        return "23367c0cabf5"
    # Decision-time title-evidence binding, legacy recovery and strict
    # overflow reason bookkeeping leave model inputs, routing, normalization,
    # thresholds, scores and selection unchanged. Match all 256 bits; any
    # other source edit falls through to its own prefix.
    if digest == "b8abbf77946a450d74d6c3377a404c6d2a79de9a53f3b29004334a32c0722667":
        return "23367c0cabf5"
    # Rejected-score extraction and the display of an already frozen verdict
    # leave model inputs and scoring unchanged. Match all 256 bits.
    if digest == "186b75606b5fc2deff542bc07dbde2055a218f02c60cb6004ccf5a2260f00904":
        return "ce4eae8dbd9a"
    # These source-only digests preserve cached verdicts across bookkeeping
    # and display changes. Any other source change gets its own fingerprint.
    if digest in {
        "67d30998ea693b91ad80b3217d5cd09a87ca34c222ca6a2fa73337cd251c54ff",
        "a014e59568d6ac532ef6512adc81eb09d25d946ba1a80ee616bc8ae6808972ee",
        "3a623484ef69b4289a8b01fad3013b3caa4a01bcab3636574ab4c3d2bfecb635",
        "234611549c04d2971765a7ea4fed5de9099843be4a230998889112acb02c15d2",
        "5c2fb1c38cb76a07e077cf64c0e92dace0f099966c14cb6934f8adf43c00e24b",
        "3e317dcdb597ffcc4cc1c85b715323565afca2e940fdeeae15d8941f499062d7",
    }:
        return "c31cba59e76e"
    return digest[:12]


def _strategy_fingerprint(cfg: dict) -> str:
    """根据影响评分/过滤输出的配置和代码自动生成短指纹。"""
    keys = [
        "threshold",
        "blacklist",
        "fast_pass",
        "two_stage_scoring",
        "local_reject_rules",
        "local_fast_reject_max_rule_score",
        "local_scoring",
        # Caps an explicitly irrelevant model verdict to a source-specific
        # floor, so changing it changes the persisted score.
        "irrelevance_policy",
        "similarity_window_hours",
        "similarity_rescore_keywords",
        "prompts",
        "prompt_matchers",
        "llm",
        "llm_routing",
        "llm_semantic_repair",
        "llm_score_cache",
        "few_shot_feedback",
        "quiet_mode",
        "time_weight",
        "summary_min_score",
        "generate_summary",
        "feeds",
    ]
    payload = {key: cfg.get(key) for key in keys if key in cfg}
    # Skipping optional reviews can select the first verdict. Keep those
    # caches and historical evaluations separate from unconditional review.
    control = cfg.get("cost_control")
    if isinstance(control, dict):
        for name in ("summary_until_ratio", "review_until_ratio"):
            if name in control and control[name] != 1:
                payload[name] = control[name]
    feeds = payload.get("feeds")
    if isinstance(feeds, list):
        # Fixed Scrapling sources are additive feed registrations. They do not
        # change the scoring contract for existing sources, so their presence
        # or enabled flags must not invalidate legacy caches/continuations.
        payload["feeds"] = [
            feed for feed in feeds
            if not (isinstance(feed, dict) and is_scrapling_feed_config(feed))
        ]
    payload["strategy_code"] = _strategy_code_fingerprint()
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def load_config():
    # Every load starts from an independent tree. A shallow copy lets nested
    # YAML overrides mutate DEFAULTS and makes removed keys survive reloads.
    cfg = deepcopy(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        _merge(cfg, load_config_file(CONFIG_PATH))
    # 留空的字符串占位（如 ``api_key:``）先归一为空值：它们的空态就是 DEFAULTS
    # 里的空字符串，直接交给校验会把一直合法的部署判死。
    _normalize_null_placeholders(cfg)
    # 环境变量先行：YAML 里的空占位由 env 补上后才是最终生效值。env 派生值由
    # 本模块保证类型。
    _apply_secrets_from_env(cfg)
    _validate_config_shape(cfg)
    manual_version = str(cfg.get("scoring_strategy_version") or "").strip()
    # Runtime-only host rewrites must not change the strategy identity. Compute
    # from the canonical YAML URLs first, then expose container-reachable URLs.
    auto_version = _strategy_fingerprint(cfg)
    # Split identity into the stable contract bucket and the code/config patch.
    # Read models compare buckets so a patch-only change keeps the posterior
    # series; caches and provenance keep the full version and stay exact.
    cfg["scoring_strategy_fingerprint"] = auto_version
    cfg["scoring_rule_patch"] = auto_version
    cfg["scoring_contract_version"] = manual_version or auto_version
    cfg["scoring_strategy_version"] = f"{manual_version}:{auto_version}" if manual_version else auto_version
    _apply_rsshub_base_url_from_env(cfg)
    return cfg


def _apply_feed_base_url_from_env(
    cfg: dict,
    env_name: str,
    local_bases: tuple[str, ...],
) -> None:
    base_url = (os.environ.get(env_name) or "").strip().rstrip("/")
    if not base_url:
        return

    for feed in cfg.get("feeds") or []:
        url = str(feed.get("url") or "")
        for local_base in local_bases:
            if url != local_base and not url.startswith(local_base + "/"):
                continue
            rewritten = base_url + url[len(local_base):]
            if rewritten != url:
                aliases = cfg.setdefault("_runtime_feed_url_aliases", {})
                originals = aliases.setdefault(rewritten, [])
                if url not in originals:
                    originals.append(url)
            feed["url"] = rewritten
            break


def _apply_rsshub_base_url_from_env(cfg: dict) -> None:
    """Docker 部署时将本地服务地址改写为容器内服务名。"""
    # This map is generated from exact rewrites on every load.  Keeping it out
    # of the YAML and outside the strategy fingerprint lets database queries
    # find rows written before/after a container-host rewrite without guessing
    # that unrelated hosts with the same path are equivalent.
    cfg["_runtime_feed_url_aliases"] = {}
    _apply_feed_base_url_from_env(
        cfg,
        "AI_FILTER_RSSHUB_BASE_URL",
        ("http://127.0.0.1:1200", "http://localhost:1200"),
    )
    _apply_feed_base_url_from_env(
        cfg,
        "AI_FILTER_WEB_BASE_URL",
        ("http://127.0.0.1:5000", "http://localhost:5000"),
    )


# YAML 里留空的字符串占位等同于"未配置"，DEFAULTS 中的空字符串就是它们的合法
# 空值：消费方只在真值分支使用这些字段，``scoring_strategy_version`` 本身也按
# ``or ""`` 归一。数字/布尔字段不在此列——写 null 从来不是有效配置。
_NULL_AS_EMPTY = (
    ("security", "api_key"),
    ("telegram", "bot_token"),
    ("telegram", "chat_id"),
    ("scoring_strategy_version",),
)


def _normalize_null_placeholders(cfg: dict) -> None:
    """把留空的字符串占位归一为空串，避免形状校验把它们判成非法形状。"""
    for path in _NULL_AS_EMPTY:
        section = cfg
        for key in path[:-1]:
            section = section.get(key)
            if not isinstance(section, dict):
                section = None
                break
        if isinstance(section, dict) and section.get(path[-1]) is None:
            section[path[-1]] = ""


def _apply_secrets_from_env(cfg: dict) -> None:
    """环境变量覆盖敏感项（不写入文件，优先于 config.yaml）。"""
    # env 在校验之前应用，形状错误的整段不能被这里当成 mapping 使用；
    # 直接跳过，交给 _validate_config_shape 报出准确路径。
    se = cfg.get("security")
    if not isinstance(se, dict):
        se = {}
    for env_name in ("AI_FILTER_API_KEY", "API_KEY"):
        v = (os.environ.get(env_name) or "").strip()
        if v:
            se["api_key"] = v
            break
    v = (os.environ.get("AI_FILTER_ALLOW_QUERY_API_KEY") or "").strip().lower()
    if v:
        se["allow_query_api_key"] = v in ("1", "true", "yes", "on")
    v = (os.environ.get("AI_FILTER_ALLOW_UNCONFIGURED_FEED_URLS") or "").strip().lower()
    if v:
        se["allow_unconfigured_feed_urls"] = v in ("1", "true", "yes", "on")
    v = (os.environ.get("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS") or "").strip().lower()
    if v:
        se["allow_public_web_ingress"] = v in ("1", "true", "yes", "on")
    v = (os.environ.get("AI_FILTER_CORS_ALLOWED_ORIGINS") or "").strip()
    if v:
        se["cors_allowed_origins"] = "*" if v == "*" else [x.strip() for x in v.split(",") if x.strip()]
    tg = cfg.get("telegram")
    if not isinstance(tg, dict):
        tg = {}
    if (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip():
        tg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if (os.environ.get("TELEGRAM_CHAT_ID") or "").strip():
        tg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


class ConfigHolder:
    """持有运行时配置，支持热重载"""
    def __init__(self):
        self._cfg = load_config()
        self._blacklist_re = re.compile("|".join(self._cfg["blacklist"])) if self._cfg["blacklist"] else re.compile("$^")

    @property
    def cfg(self):
        return self._cfg

    @property
    def blacklist_re(self):
        return self._blacklist_re

    def reload(self, new_cfg=None):
        # Publish the configuration and its derived regex as one validated pair.
        # An exception leaves the previous runtime state untouched.  Callers may
        # pass an already validated candidate so the published config is exactly
        # the one that was gated (e.g. against undrained scoring work).
        new_cfg = load_config() if new_cfg is None else new_cfg
        new_regex = re.compile("|".join(new_cfg["blacklist"])) if new_cfg["blacklist"] else re.compile("$^")
        self._cfg, self._blacklist_re = new_cfg, new_regex
        return new_cfg


# 全局单例
config = ConfigHolder()


def cfg():
    """Return the current runtime configuration mapping."""
    return config.cfg


def security_cfg():
    """Return the current security section mapping without coercing values."""
    return (cfg().get("security", {}) or {})
