import logging
import threading
import time

import bluesky.plan_stubs as bps
import bluesky.plans as bp
import bluesky.preprocessors as bpp
import pytest
from bluesky import RunEngine
from ophyd import Component as Cpt
from ophyd import Device, DeviceStatus, Signal
from ophyd.sim import det

from nbs_bl.staged_baseline import StagedBaseline, set_exposure_for_baseline


class FlakySignal(Signal):
    """A Signal whose set() raises for the values in `fail_values`."""

    fail_values = ()

    def set(self, value, **kwargs):
        if value in self.fail_values:
            raise RuntimeError(f"cannot set {value}")
        return super().set(value, **kwargs)


class _Cam(Device):
    acquire_time = Cpt(FlakySignal, value=1.0, kind="config")


class FakeCam(Device):
    """A camera-like device that counts stage/unstage and can misbehave."""

    image = Cpt(Signal, value=42, kind="hinted")
    cam = Cpt(_Cam)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stage_count = 0
        self.unstage_count = 0
        self.trigger_count = 0
        # per-trigger: "ok", "raise", "hang", "fail_late" (fails after 0.5 s)
        self.trigger_modes = []
        self.trigger_exposures = []
        self.stage_error = None
        self.describe_error = None
        self.read_fails_from_trigger = None  # read raises once this many triggers ran
        self.read_count = 0
        self.read_fail_calls = ()  # read raises on these call numbers (1-based)
        self.is_connected = True
        # configuration reads raise once this many triggers ran
        self.config_fails_from_trigger = None
        self.config_error = RuntimeError("config PV timeout")

    @property
    def connected(self):
        return self.is_connected

    def stage(self):
        if self.stage_error is not None:
            raise self.stage_error
        self.stage_count += 1
        return super().stage()

    def unstage(self):
        self.unstage_count += 1
        return super().unstage()

    def describe(self):
        if self.describe_error is not None:
            raise self.describe_error
        return super().describe()

    def _check_config(self):
        n = self.config_fails_from_trigger
        if n is not None and self.trigger_count >= n:
            raise self.config_error

    def describe_configuration(self):
        self._check_config()
        return super().describe_configuration()

    def read_configuration(self):
        self._check_config()
        return super().read_configuration()

    def read(self):
        self.read_count += 1
        if self.read_count in self.read_fail_calls:
            raise RuntimeError("flaky read")
        n = self.read_fails_from_trigger
        if n is not None and self.trigger_count >= n:
            raise RuntimeError("IOC gone")
        return super().read()

    def trigger(self):
        mode = self.trigger_modes.pop(0) if self.trigger_modes else "ok"
        self.trigger_count += 1
        self.trigger_exposures.append(self.cam.acquire_time.get())
        if mode == "raise":
            raise RuntimeError("camera fell over")
        status = DeviceStatus(self)
        if mode == "ok":
            status.set_finished()
        elif mode == "fail_late":
            threading.Timer(
                0.5, status.set_exception, [RuntimeError("late failure")]
            ).start()
        return status


@pytest.fixture
def cam():
    return FakeCam(name="cam")


@pytest.fixture
def RE():
    return RunEngine({})


def run(RE, plan, sb):
    """Run plan with sb as a preprocessor; return docs grouped per run."""
    docs = []
    RE.preprocessors.append(sb)
    RE(plan, lambda name, doc: docs.append((name, doc)))
    runs = []
    for name, doc in docs:
        if name == "start":
            runs.append({"start": doc, "descriptors": {}, "events": {}, "stop": None})
        elif name == "descriptor":
            runs[-1]["descriptors"][doc["uid"]] = doc["name"]
            runs[-1]["events"].setdefault(doc["name"], [])
        elif name == "event":
            stream = runs[-1]["descriptors"][doc["descriptor"]]
            runs[-1]["events"][stream].append(doc)
        elif name == "stop":
            runs[-1]["stop"] = doc
    return runs


def statuses(events):
    return [ev["data"]["staged_baseline_status"] for ev in events]


def test_stages_once_and_snaps_start_and_end(RE, cam):
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert cam.stage_count == 1
    assert cam.unstage_count == 1
    events = r["events"]["staged_baseline"]
    assert len(events) == 2
    assert statuses(events) == ["ok", "ok"]
    assert all(ev["data"]["cam_image"] == 42 for ev in events)
    assert r["start"]["staged_baseline"] == {"devices": ["cam"], "skipped": {}}
    assert r["stop"]["exit_status"] == "success"


def test_each_run_staged_separately(RE, cam):
    def two_runs():
        yield from bp.count([det])
        yield from bp.count([det])

    runs = run(RE, two_runs(), StagedBaseline([cam]))
    assert len(runs) == 2
    assert cam.stage_count == 2
    assert cam.unstage_count == 2
    for r in runs:
        assert len(r["events"]["staged_baseline"]) == 2


def test_device_staged_by_plan_is_left_alone(RE, cam):
    (r,) = run(RE, bp.count([cam]), StagedBaseline([cam]))
    assert cam.stage_count == 1
    assert cam.unstage_count == 1
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["primary"]) == 1
    assert len(r["events"]["staged_baseline"]) == 2


def test_plan_staging_inside_run_is_swallowed(RE, cam):
    @bpp.run_decorator()
    def plan():
        yield from bps.stage(cam)
        yield from bps.trigger_and_read([det])
        yield from bps.unstage(cam)
        yield from bps.trigger_and_read([det])

    (r,) = run(RE, plan(), StagedBaseline([cam]))
    assert cam.stage_count == 1
    assert cam.unstage_count == 1
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["staged_baseline"]) == 2


def test_disconnected_device_skipped(RE, cam):
    cam.is_connected = False
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert cam.stage_count == 0
    assert r["start"]["staged_baseline"]["skipped"] == {"cam": "disconnected"}
    assert r["start"]["staged_baseline"]["devices"] == []
    assert r["stop"]["exit_status"] == "success"


def test_stage_failure_skipped(RE, cam):
    cam.stage_error = RuntimeError("no frame")
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    skipped = r["start"]["staged_baseline"]["skipped"]
    assert skipped["cam"].startswith("stage failed: RuntimeError")
    assert "no frame" in skipped["cam"]
    assert cam.trigger_count == 0
    assert cam.cam.acquire_time.get() == 1.0
    assert r["stop"]["exit_status"] == "success"


def test_trigger_timeout_drops_device(RE, cam):
    cam.trigger_modes = ["hang"]
    t0 = time.monotonic()
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam], timeout_margin=0.2))
    assert time.monotonic() - t0 < 5
    assert r["stop"]["exit_status"] == "success"
    events = r["events"]["staged_baseline"]
    assert "cam: trigger timeout" in events[0]["data"]["staged_baseline_status"]
    assert "cam_image" not in events[0]["data"]
    assert cam.trigger_count == 1  # dropped: not triggered again at the end
    assert cam.unstage_count == 1


def test_end_failure_goes_to_end_stream(RE, cam):
    cam.trigger_modes = ["ok", "raise"]
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["staged_baseline"]) == 1
    (end,) = r["events"]["staged_baseline_end"]
    assert (
        end["data"]["staged_baseline_status"]
        == "cam: trigger failed: RuntimeError: camera fell over"
    )
    assert "cam_image" not in end["data"]
    assert cam.unstage_count == 1


def test_plan_exception_still_unstages(RE, cam):
    @bpp.run_decorator()
    def failing():
        yield from bps.null()
        raise ValueError("plan broke")

    with pytest.raises(ValueError, match="plan broke"):
        run(RE, failing(), StagedBaseline([cam]))
    assert cam.stage_count == 1
    assert cam.unstage_count == 1
    assert cam.cam.acquire_time.get() == 1.0


def test_opt_out(RE, cam):
    (r,) = run(RE, bp.count([det], md={"staged_baseline": False}), StagedBaseline([cam]))
    assert cam.stage_count == 0
    assert "staged_baseline" not in r["events"]
    assert r["start"]["staged_baseline"] == {
        "devices": [],
        "skipped": {},
        "opted_out": True,
    }


def test_empty_list_is_noop(RE):
    (r,) = run(RE, bp.count([det]), StagedBaseline([]))
    assert "staged_baseline" not in r["start"]
    assert list(r["events"]) == ["primary"]


def test_exposure_restored(RE, cam):
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam], exposure=0.1))
    assert cam.trigger_exposures == [0.1, 0.1]
    assert cam.cam.acquire_time.get() == 1.0


def test_set_exposure_for_baseline(RE):
    c = FakeCam(name="c")
    results = []

    def plan():
        results.append((yield from set_exposure_for_baseline(c, 0.1)))
        results.append((yield from set_exposure_for_baseline(det, 0.1)))

    RE(plan())
    assert results == [[(c.cam.acquire_time, 1.0)], []]
    assert c.cam.acquire_time.get() == 0.1


def test_late_trigger_failure_does_not_stop_run(RE, cam):
    cam.trigger_modes = ["fail_late"]

    @bpp.run_decorator()
    def plan():
        yield from bps.trigger_and_read([det])
        yield from bps.sleep(1.0)  # the late failure lands here
        yield from bps.trigger_and_read([det])

    (r,) = run(RE, plan(), StagedBaseline([cam], timeout_margin=0.2))
    assert r["stop"]["exit_status"] == "success"
    events = r["events"]["staged_baseline"]
    assert "cam: trigger timeout" in events[0]["data"]["staged_baseline_status"]
    assert "cam_image" not in events[0]["data"]
    assert cam.unstage_count == 1


def test_trigger_raise_recorded(RE, cam):
    cam.trigger_modes = ["raise"]
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    status = r["events"]["staged_baseline"][0]["data"]["staged_baseline_status"]
    assert status == "cam: trigger failed: RuntimeError: camera fell over"


def test_exposure_set_failure_is_stage_failure(RE, cam):
    cam.cam.acquire_time.fail_values = (0.1,)
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam], exposure=0.1))
    skipped = r["start"]["staged_baseline"]["skipped"]
    assert skipped["cam"].startswith("stage failed: RuntimeError")
    assert cam.stage_count == 0
    assert cam.cam.acquire_time.get() == 1.0
    assert r["stop"]["exit_status"] == "success"


def test_exposure_restore_failure_only_warns(RE, cam, caplog):
    cam.cam.acquire_time.fail_values = (1.0,)
    with caplog.at_level(logging.WARNING, logger="nbs_bl.staged_baseline"):
        (r,) = run(RE, bp.count([det]), StagedBaseline([cam], exposure=0.1))
    assert r["stop"]["exit_status"] == "success"
    assert cam.unstage_count == 1
    assert any("restore" in rec.getMessage() for rec in caplog.records)


def test_duplicate_devices_staged_once(RE, cam):
    sb = StagedBaseline([cam])
    sb.devices.append(cam)  # e.g. appended again after construction
    (r,) = run(RE, bp.count([det]), sb)
    assert cam.stage_count == 1
    assert r["start"]["staged_baseline"]["devices"] == ["cam"]
    assert len(r["events"]["staged_baseline"]) == 2


def test_run_key_propagated(RE, cam):
    plan = bpp.set_run_key_wrapper(bp.count([det]), "sample_run")
    (r,) = run(RE, plan, StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["staged_baseline"]) == 2


def test_read_failure_at_start_drops_device(RE, cam):
    cam.read_fails_from_trigger = 1
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    events = r["events"]["staged_baseline"]
    assert len(events) == 2
    assert "cam_image" not in events[0]["data"]
    assert statuses(events)[0] == "cam: read failed: RuntimeError: IOC gone"
    assert cam.unstage_count == 1


def test_describe_failure_at_start_drops_device(RE, cam):
    cam.describe_error = RuntimeError("no PVs")
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    events = r["events"]["staged_baseline"]
    assert "cam_image" not in events[0]["data"]
    assert statuses(events)[0] == "cam: read failed: RuntimeError: no PVs"


def test_read_failure_at_end_goes_to_end_stream(RE, cam):
    other = FakeCam(name="other")
    cam.read_fails_from_trigger = 2
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam, other]))
    assert r["stop"]["exit_status"] == "success"
    (start,) = r["events"]["staged_baseline"]
    assert start["data"]["cam_image"] == 42
    (end,) = r["events"]["staged_baseline_end"]
    assert end["data"]["other_image"] == 42
    assert "cam_image" not in end["data"]
    assert end["data"]["staged_baseline_status"] == (
        "cam: read failed: RuntimeError: IOC gone"
    )
    assert cam.unstage_count == other.unstage_count == 1


def test_config_failure_at_start_drops_device(RE, cam):
    cam.config_fails_from_trigger = 1
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    events = r["events"]["staged_baseline"]
    assert "cam_image" not in events[0]["data"]
    assert statuses(events)[0] == "cam: read failed: RuntimeError: config PV timeout"
    assert cam.unstage_count == 1


def test_config_failure_at_end_goes_to_end_stream(RE, cam):
    other = FakeCam(name="other")
    cam.config_fails_from_trigger = 2
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam, other]))
    assert r["stop"]["exit_status"] == "success"
    (start,) = r["events"]["staged_baseline"]
    assert start["data"]["cam_image"] == 42
    (end,) = r["events"]["staged_baseline_end"]
    assert "cam_image" not in end["data"]
    assert end["data"]["staged_baseline_status"] == (
        "cam: read failed: RuntimeError: config PV timeout"
    )
    assert cam.unstage_count == other.unstage_count == 1


def test_skip_and_drop_log_warnings(RE, cam, caplog):
    other = FakeCam(name="other")
    cam.is_connected = False
    other.read_fails_from_trigger = 1
    with caplog.at_level(logging.WARNING, logger="nbs_bl.staged_baseline"):
        run(RE, bp.count([det]), StagedBaseline([cam, other]))
    text = caplog.text
    assert "cam" in text and "disconnected" in text
    assert "other" in text and "read failed" in text


def test_read_failure_inside_event_bundle_drops_event(RE, cam, caplog):
    cam.read_fail_calls = (2,)  # 1: check read at start; 2: the event's read
    with caplog.at_level(logging.WARNING, logger="nbs_bl.staged_baseline"):
        (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    (end,) = r["events"]["staged_baseline"]  # the start event was dropped
    assert end["data"]["cam_image"] == 42
    assert any("not recorded" in rec.getMessage() for rec in caplog.records)


# --- selection from configuration and RunEngine wiring ---


def make_model(configuration):
    from nbs_bl.beamline import BeamlineModel

    model = BeamlineModel()
    model.config = {"configuration": configuration}
    return model


def info(groups=(), **config):
    return {"groups": list(groups), "config": config}


def test_selection_by_key_and_group():
    model = make_model({"staged_baseline": ["cameras"], "staged_baseline_exposure": 0.25})
    keyed, grouped, vetoed, other = (FakeCam(name=n) for n in "abcd")
    model.devices["keyed"] = keyed
    model.devices["grouped"] = grouped
    model.devices["vetoed"] = vetoed
    model.devices["other"] = other
    model._add_device_to_staged_baseline("keyed", info(_staged_baseline=True))
    model._add_device_to_staged_baseline("grouped", info(["cameras"]))
    model._add_device_to_staged_baseline(
        "vetoed", info(["cameras"], _staged_baseline=False)
    )
    model._add_device_to_staged_baseline("other", info(["motors"]))
    assert model.staged_baseline.devices == [keyed, grouped]
    assert model.staged_baseline.exposure == 0.25
    model._add_device_to_staged_baseline("keyed", info(_staged_baseline=True))
    assert model.staged_baseline.devices == [keyed, grouped]


def test_setup_run_engine_appends_preprocessor():
    from nbs_bl.beamline import GLOBAL_BEAMLINE
    from nbs_bl.run_engine import setup_run_engine

    RE = RunEngine({})
    setup_run_engine(RE)
    assert RE.preprocessors[-1] is GLOBAL_BEAMLINE.staged_baseline
