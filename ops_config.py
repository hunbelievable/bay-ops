"""bay-ops configuration: bay-capture's settings (a read-only view) overlaid by Ops's own.

Ops monitors and runs the whole session, so it needs values bay-capture owns (the database
and GSPro's log folder it checks, the launch monitor, every port) and values only it owns (which
services run, session profiles, the browser windows, the checklist). One namespace serves both:

    bay-capture config.example.toml  <  bay-capture config.toml (or $GSPRO_SIM_CONFIG)
        <  Ops config.example.toml   <  Ops config.toml (or $GSPRO_OPS_CONFIG)

Tables merge key by key; a later file wins. Ops never writes bay-capture's config.

Relative paths (paths.db and so on) are taken from the bay-capture folder, as they are there.
That folder is [datacollect] dir in this repo's config (default ..\\bay-capture), or
$GSPRO_DC_HOME.

Standard library only (tomllib, Python 3.11+).

    import ops_config as cfg
    cfg.get("ports.api")        # 7480 (bay-capture's table)
    cfg.path("paths.db")        # absolute Path, ~ and %VARS% expanded
    cfg.enabled("tv")           # is it in the session profile in use

    python ops_config.py                       # what is in effect
    python ops_config.py --get ports.scoreboard
    python ops_config.py --profile [NAME]      # the session profile in use, or pick one
    python ops_config.py --profile-setting open_windows
"""
import json
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXAMPLE = ROOT / "config.example.toml"
LOCAL = Path(os.environ["GSPRO_OPS_CONFIG"]) if os.environ.get("GSPRO_OPS_CONFIG") else ROOT / "config.toml"
SIM_ENV_VAR = "GSPRO_SIM_CONFIG"          # bay-capture's own override variable, followed here too

_MISSING = object()


def _merge(base, over):
    """Tables merge key by key; anything else (lists included) replaces."""
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read(path):
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise SystemExit("Config error in %s: %s" % (path, e)) from None


def _own():
    cfg = _read(EXAMPLE)
    if LOCAL.exists():
        return _merge(cfg, _read(LOCAL)), LOCAL
    if os.environ.get("GSPRO_OPS_CONFIG"):
        raise SystemExit("GSPRO_OPS_CONFIG points at %s, which does not exist." % LOCAL)
    return cfg, None


_OWN, SOURCE = _own()


def _dc_root():
    env = os.environ.get("GSPRO_DC_HOME")
    p = Path(os.path.expandvars(os.path.expanduser(env or _OWN["datacollect"]["dir"])))
    return (p if p.is_absolute() else ROOT / p).resolve()


DC_ROOT = _dc_root()            # the bay-capture folder: services run from it, logs go in it


def _dc_config():
    example = DC_ROOT / "config.example.toml"
    if not example.exists():
        raise SystemExit("bay-capture not found at %s: set [datacollect] dir in %s (or GSPRO_DC_HOME)."
                         % (DC_ROOT, LOCAL))
    cfg = _read(example)
    override = os.environ.get(SIM_ENV_VAR)
    local = Path(override) if override else DC_ROOT / "config.toml"
    if local.exists():
        cfg = _merge(cfg, _read(local))
    return cfg


CFG = _merge(_dc_config(), _OWN)


def get(dotted, default=_MISSING):
    """A setting by dotted name, e.g. get("ports.api")."""
    node = CFG
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            if default is _MISSING:
                raise KeyError("No setting %r in bay-capture's or Ops's config" % dotted)
            return default
        node = node[part]
    return node


def expand(value):
    """~ and %VARS% expanded; a relative path is taken from the bay-capture folder."""
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return p if p.is_absolute() else DC_ROOT / p


def path(dotted):
    return expand(get(dotted))


def tool(dotted):
    """An external program: a bare name ("ffmpeg") is left for PATH to find,
    anything with a directory in it is expanded like path()."""
    value = str(get(dotted))
    return str(expand(value)) if ("/" in value or "\\" in value) else value


# --- session profiles --------------------------------------------------------
# "play" is [services] enabled with the panel's switches applied; others are [services.profiles.NAME]. The one in
# use is a file under local/, read on every call, so the panel (a long-running
# process) follows a profile picked later by start_managed.bat.
PROFILE_FILE = ROOT / "local" / "session_profile.txt"
DEFAULT_PROFILE = "play"
CAPTURE_SERVICES = ("collector", "collector_beta", "round_files", "course", "wire", "hud", "streamer")


# The optional services, switched on and off in the health panel. The rest are what a session is: they
# have no switch. A switch is kept beside the config in use, so an update of this repo leaves it alone.
FEATURES = ("tv", "floor", "ipad", "hud", "wire", "cpu")
SWITCH_FILE = LOCAL.parent / "local" / "switches.json"


def switches():
    """{service: on} for each feature switched in the panel. Read on every call, like the profile."""
    try:
        data = json.loads(SWITCH_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in FEATURES and isinstance(v, bool)} if isinstance(data, dict) else {}


def set_switch(key, on):
    """Switch a feature on or off for the play profile. Only a difference from [services] enabled is kept, so
    a later change to the config still counts for everything else."""
    if key not in FEATURES:
        raise ValueError("%r is not an optional feature. Features: %s" % (key, ", ".join(FEATURES)))
    now = switches()
    now.pop(key, None)
    if bool(on) != (key in get("services.enabled")):
        now[key] = bool(on)
    SWITCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SWITCH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(now, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, SWITCH_FILE)


def play_services():
    """What a play session runs: [services] enabled, then the panel's switches."""
    listed, switched = list(get("services.enabled")), switches()
    return ([k for k in listed if switched.get(k, True)]
            + [k for k in FEATURES if switched.get(k) and k not in listed])


def profiles():
    """{name: settings}. `play` is play_services(). Every other profile runs the capture
    services play runs, whatever it lists, and none that play does not."""
    play = play_services()
    capture = [k for k in play if k in CAPTURE_SERVICES]
    out = {DEFAULT_PROFILE: {"enabled": play}}
    for name, settings in get("services.profiles", {}).items():
        others = [k for k in settings.get("enabled", []) if k not in CAPTURE_SERVICES]
        out[name] = {**settings, "enabled": capture + others}
    return out


def profile():
    """The session profile in use (play unless another was picked)."""
    try:
        name = PROFILE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return DEFAULT_PROFILE
    return name if name in profiles() else DEFAULT_PROFILE


def profile_setting(key, default=None):
    return profiles()[profile()].get(key, default)


def set_profile(name):
    """Pick the profile the next session start uses."""
    all_profiles = profiles()
    if name not in all_profiles:
        raise ValueError("No session profile %r. Profiles: %s" % (name, ", ".join(all_profiles)))
    if name == DEFAULT_PROFILE:
        PROFILE_FILE.unlink(missing_ok=True)
    else:
        PROFILE_FILE.parent.mkdir(exist_ok=True)
        PROFILE_FILE.write_text(name + "\n", encoding="utf-8")


def enabled(service_key):
    """Whether Start session launches this service and the panel expects it,
    in the session profile in use."""
    return service_key in profiles()[profile()]["enabled"]


if __name__ == "__main__":
    import sys
    if len(sys.argv) in (2, 3) and sys.argv[1] == "--profile":
        if len(sys.argv) == 3:
            try:
                set_profile(sys.argv[2])
            except ValueError as e:
                raise SystemExit(str(e))
        print(profile())
    elif len(sys.argv) == 3 and sys.argv[1] == "--profile-setting":
        value = profile_setting(sys.argv[2])
        print({True: "yes", False: "no", None: ""}.get(value, value) if isinstance(value, (bool, type(None))) else value)
    elif len(sys.argv) == 3 and sys.argv[1] == "--get":
        value = get(sys.argv[2])
        print(tool(sys.argv[2]) if sys.argv[2].startswith("paths.") else value)
    else:
        print("bay-capture: %s" % DC_ROOT)
        print("defaults   : %s" % EXAMPLE)
        print("override   : %s" % (SOURCE or "(none -- using defaults only)"))
        print(json.dumps(CFG, indent=2))
