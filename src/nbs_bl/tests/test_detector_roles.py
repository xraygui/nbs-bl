import pytest
from ophyd.sim import SynGauss, motor

from nbs_bl.configuration import setup_detector_sets
from nbs_bl.hw import DetectorGroup


def make_group(name):
    group = DetectorGroup(name=name)
    for key in ("i0", "sc", "ref", "screen_diode"):
        group.add(key, SynGauss(key, motor, "motor", center=0, Imax=1), activate=False)
    return group


class FakeBeamline:
    def __init__(self, detectors, sets):
        self.detectors = detectors
        self.config = {"detector_sets": sets}


SETS = {
    "default": {"primary": "sc", "normalization": "i0", "reference": "ref"},
    "screen": {"primary": "screen_diode", "normalization": "i0", "inactive": ["sc"]},
}


def test_config_sets_give_plot_hints_by_role():
    group = make_group("det_roles_a")
    reports = []
    setup_detector_sets(FakeBeamline(group, SETS), reports.append)
    assert group.detector_sets["default"] == {"primary": ["sc"], "normalization": ["i0"], "reference": ["ref"]}
    assert group.get_plot_hints() == {"primary": ["sc"], "normalization": ["i0"], "reference": ["ref"]}
    assert any("default" in r for r in reports)


def test_activating_another_set_moves_the_roles():
    group = make_group("det_roles_b")
    setup_detector_sets(FakeBeamline(group, SETS), lambda text: None)
    group.activate_set("screen")
    hints = group.get_plot_hints()
    assert hints["primary"] == ["screen_diode"] and hints["normalization"] == ["i0"]
    # ref stays active but has no role in this set; sc is switched off
    assert hints["auxiliary"] == ["ref"]
    assert group.status["sc"] == "inactive"


def test_unloaded_detector_is_left_out_with_a_warning():
    group = make_group("det_roles_c")
    reports = []
    setup_detector_sets(FakeBeamline(group, {"default": {"primary": "PEY", "normalization": "i0", "reference": ""}}),
                        reports.append)
    assert group.detector_sets["default"] == {"normalization": ["i0"]}
    assert any("PEY" in r for r in reports)


def test_unknown_role_and_set_are_refused():
    group = make_group("det_roles_d")
    with pytest.raises(ValueError, match="Unknown detector role"):
        group.add_set("bad", signal="sc")
    with pytest.raises(KeyError, match="No detector set"):
        group.activate_set("missing")


def test_set_role_add_to_set_and_save_active():
    group = make_group("det_roles_e")
    group.activate("sc", role="primary")
    group.activate("i0")
    group.set_role("i0", "normalization")
    assert group.get_plot_hints() == {"primary": ["sc"], "normalization": ["i0"]}
    group.save_active_as_set("saved")
    assert group.detector_sets["saved"] == {"primary": ["sc"], "normalization": ["i0"]}
    group.add_to_set("ref", "saved", role="reference")
    group.add_to_set("sc", "saved", role="auxiliary")
    assert group.detector_sets["saved"] == {"normalization": ["i0"], "reference": ["ref"], "auxiliary": ["sc"]}
    group.set_role("sc", "auxiliary")
    assert "sc" not in group.roles


def test_add_with_sets_puts_the_detector_in_each():
    group = make_group("det_roles_f")
    group.add("extra", SynGauss("extra", motor, "motor", center=0, Imax=1), sets=["default", "screen"])
    assert group.detector_sets["default"] == {"auxiliary": ["extra"]}
    assert group.detector_sets["screen"] == {"auxiliary": ["extra"]}
