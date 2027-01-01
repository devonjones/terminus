"""Load terminus configuration from a TOML file (see config.example.toml).

Only [scope] is required: its host, plus the interop key (pem) for the native
link; without a pem the scope is driven over ASCOM Alpaca. [site] may be
omitted and read from the scope, and [sweep] falls back to the defaults below.
Keeping every runtime value in a file (not code) is what lets the same checkout
run on a laptop or a Raspberry Pi.
"""

import os
import tomllib

SWEEP_DEFAULTS = {
    "az_step": 5,
    "alt_min": 0.0,
    "alt_max": 45.0,
    "alt_tol": 0.7,
    "coarse_step": 5.0,
    "samples_per_point": 1,  # captures per pointing; >1 rides out drifting cloud
    "az_refine_deg": 5,  # finest azimuth spacing the refinement pass may reach
    "refine_threshold_deg": 10.0,  # neighbour disagreement that triggers refinement
    "refine_max_columns": 24,  # cap on extra columns, so refinement cannot run away
    "sun_cone_deg": 30.0,
    "clear_thresh": 0.85,
    "slew_step_deg": 5.0,
}


class ConfigError(RuntimeError):
    pass


def load_config(path):
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as f:
            doc = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"config not found: {path} (copy config.example.toml)") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"bad TOML in {path}: {e}") from e

    scope = doc.get("scope") or {}
    link = scope.get("link", "native" if scope.get("pem") else "alpaca")
    if link not in ("alpaca", "native"):
        raise ConfigError(f"[scope] link must be 'alpaca' or 'native', not {link!r}")
    if not scope.get("host") or (link == "native" and not scope.get("pem")):
        raise ConfigError("[scope] needs 'host', and 'pem' for the native link")

    sweep = dict(SWEEP_DEFAULTS)
    sweep.update(doc.get("sweep") or {})
    if "in_sun" in sweep:  # LESSONS D-19: said anew for each run, by a person
        raise ConfigError("[sweep] in_sun cannot be set here: run with --in-shade instead")
    return {
        "host": scope["host"],
        "pem": scope.get("pem"),
        "link": link,
        "site": doc.get("site") or {},  # optional lat/lon/elev_m; else from scope
        "sweep": sweep,
    }
