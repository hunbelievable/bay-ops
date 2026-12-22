"""Does every sibling repo agree with the others? Ports and copied files, checked across the suite.

Each service's port is typed into several configs (its own, Ops's, bay-capture's [ports], and every page
that calls it), and a few helpers are copied file for file into the repos that need them. Nothing kept
them equal but care. This reads every sibling checkout it finds next to this one and says where they
differ. It starts nothing, writes nothing, and needs no other repo's code: standard library only.

    python suite_check.py              # every check; exit 1 if any value or copy disagrees
    python suite_check.py --root DIR   # siblings somewhere else (default: this repo's parent folder)

A repo that is not checked out is skipped, never an error. Each repo's config is its config.example.toml
overlaid by its config.toml (bay-capture's by $GSPRO_SIM_CONFIG, Ops's by $GSPRO_OPS_CONFIG, as they
read them). `manager.py --plan` runs this too.

A new port in a config, or a new copy of a shared file: add a line to PORTS or COPIES below.
"""
import argparse
import hashlib
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Every place a service's port is written down, by service. `toml` is a dotted key in that repo's
# config; `has` is a dotted key holding a list that must contain the port.
# Every value found for a service must be the same number.
PORTS = {
    "capture api": [
        ("bay-capture", "toml", "ports.api"),
        ("bay-scoreboard", "toml", "datacollect.port"),
    ],
    "ops panel": [
        ("bay-capture", "toml", "ports.ops"),
        ("bay-scoreboard", "toml", "ops.port"),
    ],
    "tv": [
        ("bay-tv", "toml", "server.port"),
        ("bay-capture", "toml", "ports.tv"),
        ("bay-ops", "toml", "services.external.tv.port"),
        ("bay-scoreboard", "toml", "tv.port"),
    ],
    "floor": [
        ("bay-floor", "toml", "server.port"),
        ("bay-capture", "toml", "ports.floor"),
        ("bay-ops", "toml", "services.external.floor.port"),
        ("bay-scoreboard", "toml", "floor.port"),
        ("bay-remote", "toml", "floor.port"),
        ("bay-api", "has", "access.app_ports"),
    ],
    "ipad": [
        ("bay-remote", "toml", "server.port"),
        ("bay-capture", "toml", "ports.ipad"),
        ("bay-ops", "toml", "services.external.ipad.port"),
        ("bay-floor", "toml", "ipad.port"),
        ("bay-api", "has", "access.app_ports"),
    ],
    "scoreboard": [
        ("bay-scoreboard", "toml", "server.port"),
        ("bay-capture", "toml", "ports.scoreboard"),
        ("bay-ops", "toml", "services.external.scoreboard.port"),
        ("bay-tv", "toml", "scoreboard.port"),
        ("bay-api", "has", "access.app_ports"),
    ],
    "api v1": [
        ("bay-api", "toml", "server.port"),
        ("bay-ops", "toml", "services.external.api_v1.port"),
        ("bay-scoreboard", "toml", "api.port"),
        ("bay-floor", "toml", "api.port"),
        ("bay-remote", "toml", "api.port"),
    ],
    "ipad websocket": [
        ("bay-remote", "toml", "server.ws_port"),
    ],
}

# Files copied whole into several repos (no shared package, on purpose): every copy must be identical.
# Change one, copy it to the rest.
COPIES = {
    "webguard.py": [
        "bay-capture/webguard.py", "bay-ops/webguard.py", "bay-api/webguard.py",
        "bay-scoreboard/webguard.py", "bay-tv/webguard.py", "bay-floor/webguard.py",
        "bay-remote/webguard.py",
    ],
    "gspro_window.py": [
        "bay-capture/mcp/gspro_window.py", "bay-tv/gspro_window.py", "bay-remote/gspro_window.py",
    ],
}

# Where a repo's own override file comes from, when not config.toml beside the example.
LOCAL_ENV = {"bay-capture": "GSPRO_SIM_CONFIG", "bay-ops": "GSPRO_OPS_CONFIG"}

_MISSING = object()


def _merge(base, over):
    out = dict(base)
    for key, value in over.items():
        out[key] = _merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def load_config(repo_dir):
    """{...} for a repo: config.example.toml overlaid by its local config, or None when it has no example."""
    example = repo_dir / "config.example.toml"
    if not example.exists():
        return None
    with example.open("rb") as f:
        cfg = tomllib.load(f)
    env = LOCAL_ENV.get(repo_dir.name)
    local = Path(os.environ[env]) if env and os.environ.get(env) else repo_dir / "config.toml"
    if local.exists():
        with local.open("rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    return cfg


def _dig(cfg, dotted):
    node = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def read_port(root, repo, kind, where, configs):
    """(value, label) for one place a port is written, or (_MISSING, label) when it is not there.
    For `has`, value is the list itself."""
    repo_dir = root / repo
    label = "%s [%s]" % (repo, where)
    if repo not in configs:
        configs[repo] = load_config(repo_dir) if repo_dir.is_dir() else None
    cfg = configs[repo]
    if cfg is None:
        return _MISSING, label
    value = _dig(cfg, where)
    if value is _MISSING or kind == "has":
        return value, label
    return value, label


def check_ports(root):
    """[problem], [line per service]."""
    problems, report, configs = [], [], {}
    owner = {}
    for service, places in PORTS.items():
        values, lists = [], []
        for repo, kind, where in places:
            value, label = read_port(root, repo, kind, where, configs)
            if value is _MISSING:
                continue
            (lists if kind == "has" else values).append((value, label))
        numbers = sorted({v for v, _ in values}, key=str)
        if not values:
            report.append("skip   %-15s no repo that holds it is here" % service)
            continue
        if len(numbers) > 1:
            problems.append("%s: %s" % (service, ", ".join("%s = %s" % (lbl, v) for v, lbl in values)))
            report.append("DIFFER %-15s %s" % (service, "; ".join("%s = %s" % (lbl, v) for v, lbl in values)))
            continue
        port = numbers[0]
        for lst, label in lists:
            if not isinstance(lst, list) or port not in lst:
                problems.append("%s: %s = %s does not hold %s" % (service, label, lst, port))
        owner.setdefault(port, []).append(service)
        n = len(values) + len(lists)
        report.append("ok     %-15s %-6s (%d place%s)" % (service, port, n, "" if n == 1 else "s"))
    for port, services in owner.items():
        if len(services) > 1:
            problems.append("port %s is used by %s" % (port, " and ".join(services)))
    return problems, report


def _digest(path):
    return hashlib.sha1(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def check_copies(root):
    """[problem], [line per file]. Line endings are ignored (git on Windows may check out CRLF)."""
    problems, report = [], []
    for name, paths in COPIES.items():
        found = {p: _digest(root / p) for p in paths if (root / p).is_file()}
        if len(found) < 2:
            report.append("skip   %-15s fewer than two copies here" % name)
            continue
        groups = {}
        for p, d in found.items():
            groups.setdefault(d, []).append(p)
        if len(groups) == 1:
            report.append("ok     %-15s %d copies identical" % (name, len(found)))
            continue
        detail = " | ".join(", ".join(ps) for ps in sorted(groups.values(), key=len, reverse=True))
        problems.append("%s copies differ: %s" % (name, detail))
        report.append("DIFFER %-15s %s" % (name, detail))
    return problems, report


def run(root):
    p1, r1 = check_ports(root)
    p2, r2 = check_copies(root)
    return p1 + p2, r1 + r2


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT.parent, help="the folder holding the sibling repos")
    args = ap.parse_args(argv)
    problems, report = run(args.root.resolve())
    print("\n".join(report))
    if problems:
        print("\n%d disagreement(s):" % len(problems))
        print("\n".join("  " + p for p in problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
