import importlib

import pytest

EXISTING_MODULES = [
    "optical_trap_calibration", "optical_trap_toolbox", "optical_trap_tidy", "optical_trap_tethers",
    "optical_trap_puppet", "optical_trap_analysis", "optical_trap_dna", "optical_trap_edge_correction",
    "optical_trap_oscillator", "optical_trap_state_report", "filtpsdaliased",
]


@pytest.mark.parametrize("name", EXISTING_MODULES)
def test_existing_top_level_modules_still_import(name):
    importlib.import_module(name)


def test_new_package_imports():
    import optical_trap_gui
    import optical_trap_gui.core as core

    assert optical_trap_gui.__version__
    assert core.SCHEMA_VERSION == 1


def test_web_app_still_imports_when_web_extras_are_installed():
    pytest.importorskip("fastapi")
    importlib.import_module("web_app")
