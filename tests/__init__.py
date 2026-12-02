"""Run the tests on the documented defaults, whatever this PC's config.toml says."""
import os
from pathlib import Path

os.environ["GSPRO_OPS_CONFIG"] = str(Path(__file__).parent / "defaults.toml")
os.environ["GSPRO_SIM_CONFIG"] = str(Path(__file__).parent / "defaults.toml")    # bay-capture's too
