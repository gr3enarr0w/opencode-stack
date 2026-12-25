"""Pure OpenCode v2 config limit/compaction normalizer."""

from collections.abc import Mapping
import copy

CTX, OUT = 256000, 32000


def _ok(v):
    return type(v) is int and v > 0


def _route(d):
    if not isinstance(d, Mapping):
        raise ValueError("deployment limit must be a mapping")
    if not all(k in d and _ok(d[k]) for k in ("context", "output")):
        raise ValueError("invalid context/output limit")
    if "input" in d and not _ok(d["input"]):
        raise ValueError("invalid input limit")
    return d["context"], d.get("input", d["context"]), d["output"]


def _buf(models):
    """Reserve reply space after OpenCode's 15% prompt estimate margin."""
    if not models:
        raise ValueError("missing gateway models")
    pct = 30
    for model in models.values():
        limit = model["limit"]
        if limit["input"] < 180000:
            pct = max(pct, 40)
        # 1.15 * estimated input + reply must fit within 99% of context.
        available = 99 * limit["context"] - 100 * limit["output"]
        usable_pct = (100 * available) // (115 * limit["input"])
        if usable_pct < 1:
            raise ValueError("route too small for its reply limit")
        pct = max(pct, 100 - usable_pct)
    return f"{pct}%"


def apply(client, limits):
    cfg = copy.deepcopy(client)
    if not isinstance(cfg, Mapping) or not isinstance(limits, Mapping):
        raise ValueError("config and limits must be mappings")
    prov = cfg.get("providers", cfg.get("provider"))
    try:
        models = prov["local-gateway"]["models"]
    except (KeyError, TypeError) as exc:
        raise ValueError("missing local-gateway models") from exc
    if not isinstance(models, Mapping):
        raise ValueError("invalid models")
    checked = {}
    for alias, ds in limits.items():
        if not isinstance(ds, (list, tuple)) or not ds:
            raise ValueError(f"empty deployments for alias {alias}")
        checked[alias] = [_route(d) for d in ds]
    for alias, model in models.items():
        if alias not in checked:
            raise ValueError(f"missing alias {alias}")
        if not isinstance(model, Mapping):
            raise ValueError(f"invalid model {alias}")
        rs = checked[alias]
        old = model.get("limit") if isinstance(model.get("limit"), Mapping) else {}
        ctx = min(CTX, min(r[0] for r in rs))
        inp = min(ctx, CTX, min(min(r[1], r[0]) for r in rs))
        out = min(OUT, ctx, min(r[2] for r in rs))
        lim = dict(old)
        for k, v in (("context", ctx), ("input", inp), ("output", out)):
            lim[k] = min(old[k], v) if _ok(old.get(k)) else v
        lim["input"] = min(lim["input"], lim["context"])
        lim["output"] = min(lim["output"], lim["context"])
        model["limit"] = lim
    comp = dict(cfg["compaction"]) if isinstance(cfg.get("compaction"), Mapping) else {}
    comp.update(auto=True, buffer=_buf(models))
    cfg["compaction"] = comp
    return cfg
