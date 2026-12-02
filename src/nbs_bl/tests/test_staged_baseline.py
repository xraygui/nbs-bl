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


class _Cam(Device):
    acquire_time = Cpt(Signal, value=1.0, kind="config")


class FakeCam(Device):
    """A camera-like device that counts stage/unstage and can misbehave."""

    image = Cpt(Signal, value=42, kind="hinted")
    cam = Cpt(_Cam)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stage_count = 0
        self.unstage_count = 0
        self.trigger_count = 0
        self.trigger_modes = []  # per-trigger: "ok", "raise", "hang"
        self.trigger_exposures = []
        self.stage_error = None
        self.is_connected = True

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

    def trigger(self):
        mode = self.trigger_modes.pop(0) if self.trigger_modes else "ok"
        self.trigger_count += 1
        self.trigger_exposures.append(self.cam.acquire_time.get())
        if mode == "raise":
            raise RuntimeError("camera fell over")
        status = DeviceStatus(self)
        if mode == "ok":
            status.set_finished()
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
    assert "cam: trigger" in events[0]["data"]["staged_baseline_status"]
    assert "cam_image" not in events[0]["data"]
    assert cam.trigger_count == 1  # dropped: not triggered again at the end
    assert cam.unstage_count == 1


def test_end_failure_goes_to_end_stream(RE, cam):
    cam.trigger_modes = ["ok", "raise"]
    (r,) = run(RE, bp.count([det]), StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["staged_baseline"]) == 1
    (end,) = r["events"]["staged_baseline_end"]
    assert "cam" in end["data"]["staged_baseline_status"]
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


def test_set_exposure_for_baseline():
    c = FakeCam(name="c")
    saved = set_exposure_for_baseline(c, 0.1)
    assert saved == [(c.cam.acquire_time, 1.0)]
    assert c.cam.acquire_time.get() == 0.1
    assert set_exposure_for_baseline(det, 0.1) == []


def test_run_key_propagated(RE, cam):
    plan = bpp.set_run_key_wrapper(bp.count([det]), "sample_run")
    (r,) = run(RE, plan, StagedBaseline([cam]))
    assert r["stop"]["exit_status"] == "success"
    assert len(r["events"]["staged_baseline"]) == 2
