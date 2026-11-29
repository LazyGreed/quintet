"""runtime.json v1: validation, global/project merge, routing, cwd guard."""
import json
import os

from . import policy

HARNESSES = ("pi", "claude", "codex", "agy")
ROLES = ("felix", "vera", "iris", "nora")
ACCESS = {"felix": "write", "vera": "read", "iris": "read", "nora": "read"}  # fixed, not configurable
EFFORTS = ("low", "medium", "high", "xhigh", "max")
KEYS = ("harness", "model", "effort", "account")


class ConfigError(ValueError):
    pass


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
        if not isinstance(account, str) or not os.path.isabs(account) or "\0" in account \
                or ".." in account.split(os.sep):
            raise ConfigError("%s: account must be an absolute directory path without '..'" % where)
    return {"harness": harness, "model": model, "effort": effort, "account": account}


def validate(obj, where="config"):
    """Validate one runtime.json document; returns a normalized (possibly partial) dict."""
    if not isinstance(obj, dict):
        raise ConfigError("%s: must be an object" % where)
    extra = sorted(set(obj) - {"version", "main", "agents"})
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
    return out


def merge(*parts):
    """Merge validated documents in increasing precedence, per agent. Absent agents default to native."""
    main, agents = None, {}
    for p in parts:
        main = p.get("main", main)
        agents.update(p.get("agents", {}))
    if main is None:
        raise ConfigError("a 'main' binding is required in the global or project config")
    full = {r: agents.get(r) or dict(main, model=None, effort=None, account=None) for r in ROLES}
    return {"version": 1, "main": main, "agents": full}


def config_paths(project, env=None):
    env = os.environ if env is None else env
    xdg = env.get("XDG_CONFIG_HOME") or ""
    if not os.path.isabs(xdg):
        xdg = os.path.join(os.path.expanduser("~"), ".config")
    return [os.path.join(xdg, "quintet", "runtime.json"),
            os.path.join(project, ".quintet", "runtime.json")]  # project last = highest precedence


def load(project, env=None):
    """Returns (config|None, [source paths]). None means native-only."""
    parts, used = [], []
    for path in config_paths(project, env):
        if not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                parts.append(validate(json.load(f), path))
        except (OSError, ValueError) as e:
            if isinstance(e, ConfigError):
                raise
            raise ConfigError("%s: %s" % (path, e))
        used.append(path)
    return (merge(*parts) if parts else None), used


def guard_cwd(project, cwd, access, env=None):
    """Config is operator-owned: refuse when a config file lies inside the worker cwd.
    Existing files are refused for every role; not-yet-existing candidates only for write roles."""
    for path in config_paths(project, env):
        if policy.inside(path, cwd) and (os.path.exists(path) or access == "write"):
            raise ConfigError("config path %s is inside the worker cwd %s; configs are operator-owned" % (path, cwd))


def route(cfg, role):
    """'native' = use the host's own subagents; 'runtime' = dispatch through quintet-rt."""
    if cfg is None:
        return "native"
    b = cfg["agents"][role]
    same = b["harness"] == cfg["main"]["harness"]
    return "native" if same and b["model"] is None and b["effort"] is None and b["account"] is None else "runtime"
