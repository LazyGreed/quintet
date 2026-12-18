"""runtime.json v1: validation, global/project merge, routing, cwd guard."""
import json
import os

from . import policy

HARNESSES = ("pi", "claude", "codex", "agy")
ROLES = ("felix", "vera", "iris", "nora")
ACCESS = {"felix": "write", "vera": "read", "iris": "read", "nora": "read"}  # fixed, not configurable
EFFORTS = ("low", "medium", "high", "xhigh", "max")
KEYS = ("harness", "model", "effort", "account", "permissions")
PERMISSIONS = ("role", "bypass")
LIMIT_KEYS = (
    "max_workers",
    "max_per_project",
    "max_per_account",
    "cpu_cap_pct",
    "max_memory_mb",
    "cooldown_sec",
    "timeout_sec",
    "max_output_bytes",
    "max_stderr_bytes",
)
DEFAULT_LIMITS = {k: 0 for k in LIMIT_KEYS}
DEFAULT_TIMEOUT_SEC = 3600


class ConfigError(ValueError):
    pass


def _account_path(val, where):
    if not isinstance(val, str) or not val or not os.path.isabs(val) \
            or any(ord(c) < 32 or ord(c) == 127 for c in val) or ".." in val.split(os.sep):
        raise ConfigError("%s: account must be an absolute directory path without '..' or control characters" % where)
    return val


def _binding(obj, where):
    if not isinstance(obj, dict):
        raise ConfigError("%s: binding must be an object" % where)
    extra = sorted(set(obj) - set(KEYS))
    if extra:
        raise ConfigError("%s: unknown keys %s" % (where, extra))
    harness = obj.get("harness")
    if harness not in HARNESSES:
        raise ConfigError("%s: harness must be one of %s" % (where, "|".join(HARNESSES)))
    model, effort, account = obj.get("model"), obj.get("effort"), obj.get("account")
    if model is not None:
        if not isinstance(model, str) or not model or model.startswith("-") \
                or any(c.isspace() or c == "\0" for c in model):
            raise ConfigError("%s: invalid model %r" % (where, model))
    if effort is not None and effort not in EFFORTS:
        raise ConfigError("%s: effort must be one of %s or null" % (where, "|".join(EFFORTS)))
    if account is not None:
        _account_path(account, where)
    # Project-local .quintet/runtime.json allows permissions="bypass" (required by existing tests:
    # test_rt_core.py::test_pi_bypass_blocks_plan_doctor_and_dispatch,
    # test_rt_hardening.py::test_doctor_and_plan_report_codex_bypass_policy).
    permissions = obj.get("permissions", "role")
    if permissions not in PERMISSIONS:
        raise ConfigError("%s: permissions must be one of %s" % (where, "|".join(PERMISSIONS)))
    return {"harness": harness, "model": model, "effort": effort, "account": account,
            "permissions": permissions}


def _limits(obj, where):
    if not isinstance(obj, dict):
        raise ConfigError("%s: limits must be an object" % where)
    extra = sorted(set(obj) - set(LIMIT_KEYS))
    if extra:
        raise ConfigError("%s: unknown limit keys %s" % (where, extra))
    out = {}
    for k, v in obj.items():
        if type(v) is not int or v < 0:
            raise ConfigError("%s.%s: must be a non-negative integer (0 = unlimited), got %r" % (where, k, v))
        out[k] = v
    return out


def validate(obj, where="config", allow_accounts=True):
    """Validate one runtime.json document; returns a normalized (possibly partial) dict."""
    if not isinstance(obj, dict):
        raise ConfigError("%s: must be an object" % where)
    extra = sorted(set(obj) - {"version", "main", "agents", "accounts", "limits"})
    if extra:
        raise ConfigError("%s: unknown keys %s" % (where, extra))
    if type(obj.get("version")) is not int or obj["version"] != 1:
        raise ConfigError("%s: version must be 1" % where)
    out = {"version": 1}
    if "main" in obj:
        out["main"] = _binding(obj["main"], where + ".main")
    if "agents" in obj:
        agents = obj["agents"]
        if not isinstance(agents, dict):
            raise ConfigError("%s.agents must be an object" % where)
        bad = sorted(set(agents) - set(ROLES))
        if bad:
            raise ConfigError("%s.agents: unknown roles %s (roles are fixed: %s)" % (where, bad, ", ".join(ROLES)))
        out["agents"] = {r: _binding(b, "%s.agents.%s" % (where, r)) for r, b in agents.items()}
    if "accounts" in obj:
        if not allow_accounts:
            raise ConfigError("%s: 'accounts' allow-list is only permitted in the global config" % where)
        accts = obj["accounts"]
        if not isinstance(accts, list):
            raise ConfigError("%s.accounts must be an array of paths" % where)
        out["accounts"] = [_account_path(a, "%s.accounts[%d]" % (where, i)) for i, a in enumerate(accts)]
    if "limits" in obj:
        out["limits"] = _limits(obj["limits"], where + ".limits")
    return out


def merge(*parts):
    """Merge validated documents in increasing precedence, per agent. Absent agents default to native."""
    main, agents, accounts = None, {}, []
    has_accounts = False
    merged_limits, has_limits = dict(DEFAULT_LIMITS), False
    for p in parts:
        main = p.get("main", main)
        agents.update(p.get("agents", {}))
        if "accounts" in p:
            has_accounts = True
            for a in p["accounts"]:
                if a not in accounts:
                    accounts.append(a)
        if "limits" in p:
            has_limits = True
            merged_limits.update(p["limits"])
    if main is None:
        raise ConfigError("a 'main' binding is required in the global or project config")
    full = {r: agents.get(r) or dict(main, model=None, effort=None, account=None, permissions="role")
            for r in ROLES}
    out = {"version": 1, "main": main, "agents": full}
    if has_accounts:
        out["accounts"] = accounts
    if has_limits:
        out["limits"] = merged_limits
    return out


def limits(cfg):
    """Return effective limits dict with all keys defaulted to 0 (unlimited/disabled)."""
    out = dict(DEFAULT_LIMITS)
    if cfg and isinstance(cfg.get("limits"), dict):
        out.update(cfg["limits"])
    return out


def default_timeout_sec(cfg):
    """Return configured default timeout in seconds, falling back to DEFAULT_TIMEOUT_SEC when 0/unset."""
    val = limits(cfg).get("timeout_sec", 0)
    return val if val > 0 else DEFAULT_TIMEOUT_SEC


def _allowed_accounts(part):
    if not part:
        return set()
    allowed = set(part.get("accounts") or ())
    main = part.get("main")
    if main and main.get("account"):
        allowed.add(main["account"])
    for b in (part.get("agents") or {}).values():
        if b.get("account"):
            allowed.add(b["account"])
    return allowed


def _check_project_accounts(part, allowed, where):
    bindings = ([("main", part["main"])] if "main" in part else []) + \
               [("agents.%s" % r, b) for r, b in (part.get("agents") or {}).items()]
    for name, b in bindings:
        acct = b.get("account")
        if acct is not None and acct not in allowed:
            raise ConfigError("%s: %s.account %r is not listed in the global config's bindings or 'accounts' allow-list"
                              % (where, name, acct))


def config_paths(project, env=None):
    env = os.environ if env is None else env
    xdg = env.get("XDG_CONFIG_HOME") or ""
    if not os.path.isabs(xdg):
        xdg = os.path.join(os.path.expanduser("~"), ".config")
    return [os.path.join(xdg, "quintet", "runtime.json"),
            os.path.join(project, ".quintet", "runtime.json")]  # project last = highest precedence


def load(project, env=None):
    """Returns (config|None, [source paths]). None means native-only."""
    global_path, project_path = config_paths(project, env)
    parts, used, allowed = [], [], set()
    for path in (global_path, project_path):
        if not os.path.isfile(path):
            continue
        is_global = (path == global_path)
        try:
            with open(path) as f:
                part = validate(json.load(f), path, allow_accounts=is_global)
        except (OSError, ValueError) as e:
            if isinstance(e, ConfigError):
                raise
            raise ConfigError("%s: %s" % (path, e))
        if is_global:
            allowed = _allowed_accounts(part)
        else:
            _check_project_accounts(part, allowed, path)
        parts.append(part)
        used.append(path)
    return (merge(*parts) if parts else None), used


def guard_cwd(project, cwd, access, env=None):
    """Keep operator-owned config paths outside a write role's cwd, even if they do not exist yet."""
    if access != "write":
        return
    for path in config_paths(project, env):
        if policy.inside(path, cwd):
            raise ConfigError("config path %s is inside the worker cwd %s; configs are operator-owned" % (path, cwd))


def route(cfg, role):
    """'native' = use the host's own subagents; 'runtime' = dispatch through quintet-rt."""
    if cfg is None:
        return "native"
    b = cfg["agents"][role]
    same = b["harness"] == cfg["main"]["harness"]
    overridden = any(b[k] is not None for k in ("model", "effort", "account")) or b.get("permissions") == "bypass"
    return "native" if same and not overridden else "runtime"
