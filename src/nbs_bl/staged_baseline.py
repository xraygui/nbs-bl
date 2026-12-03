"""
Staged baseline: stage a set of devices around every run and snapshot them.

``StagedBaseline`` is a RunEngine preprocessor (use it like
``SupplementalData``: ``RE.preprocessors.append(sb)``). For each
``open_run`` ... ``close_run`` pair it

1. stages the devices before ``open_run`` (at a short baseline exposure),
   skipping devices that are disconnected or fail to stage;
2. after ``open_run``, triggers and reads them into the ``staged_baseline``
   stream, dropping devices whose trigger fails or times out;
3. before ``close_run``, triggers and reads them again (into
   ``staged_baseline_end`` if a device failed only at the end, because a
   stream must read the same objects in every event);
4. after ``close_run`` (or when the plan fails), unstages what it staged and
   restores the exposure.

Problems never fail the run: they are recorded in the start document under
``staged_baseline`` and in the ``staged_baseline_status`` reading.
A run opts out with ``md={"staged_baseline": False}``.
"""

import logging
from uuid import uuid4

import bluesky.plan_stubs as bps
from bluesky.preprocessors import finalize_wrapper, msg_mutator, plan_mutator
from bluesky.utils import FailedStatus, Msg, RunEngineControlException, single_gen
from ophyd import Signal
from ophyd.status import Status

logger = logging.getLogger(__name__)

# Never swallowed: user abort/stop, and failures of statuses that are not
# ours (our trigger/set statuses are shielded, so they never fail).
_PASS_THROUGH = (RunEngineControlException, FailedStatus)


class _Shield:
    """
    Stands in for a device or signal in 'trigger' and 'set' messages.

    The RunEngine aborts the run when a status it tracks fails, even after a
    wait on that status has timed out. The shield gives the RunEngine its own
    status, which succeeds once the real one is done (or the call raised), and
    keeps the real failure in `error`.
    """

    def __init__(self, obj):
        self.obj = obj
        self.name = obj.name
        self.error = None

    def trigger(self):
        return self._shield(self.obj.trigger)

    def set(self, value):
        return self._shield(self.obj.set, value)

    def _shield(self, call, *args):
        status = Status()
        try:
            inner = call(*args)
        except Exception as exc:
            self.error = exc
            status.set_finished()
            return status

        def finished(inner):
            if not inner.success:
                self.error = _status_exception(inner)
            status.set_finished()

        inner.add_callback(finished)
        return status


def _status_exception(status):
    try:
        exc = status.exception()
    except Exception:
        exc = None
    return exc or RuntimeError("status failed")


def _shielded_set(signal, value, timeout):
    """Plan: set `signal` to `value` and wait; raise if it fails or times out."""
    shield = _Shield(signal)
    group = f"staged_baseline-{uuid4()}"
    yield Msg("set", shield, value, group=group)
    yield from bps.wait(group, timeout=timeout)
    if shield.error is not None:
        raise shield.error


def _exposure_signal(device):
    return getattr(getattr(device, "cam", None), "acquire_time", None)


def set_exposure_for_baseline(device, exposure, *, timeout=5.0):
    """
    Plan: set the exposure of `device` for a baseline snapshot.

    Handles devices with a ``cam.acquire_time`` signal (area detectors); other
    devices are left alone. On failure the old value is put back (best
    effort) and the exception is raised.

    Returns
    -------
    list of (signal, old_value)
        What ``restore_exposure`` puts back.
    """
    signal = _exposure_signal(device)
    if signal is None:
        return []
    saved = [(signal, signal.get())]
    try:
        yield from _shielded_set(signal, exposure, timeout)
    except _PASS_THROUGH:
        raise
    except Exception:
        yield from restore_exposure(saved, timeout=timeout)
        raise
    return saved


def restore_exposure(saved, *, timeout=5.0):
    """Plan: put back values saved by ``set_exposure_for_baseline``; never raises."""
    for signal, old in saved:
        try:
            yield from _shielded_set(signal, old, timeout)
        except _PASS_THROUGH:
            raise
        except Exception as exc:
            logger.warning(
                "staged baseline: could not restore %s to %r: %s",
                signal.name,
                old,
                _describe(exc),
            )


def _acquire_time(device):
    signal = _exposure_signal(device)
    try:
        return float(signal.get()) if signal is not None else 0.0
    except Exception:
        return 0.0


def _unique(devices):
    """`devices` without repeats (by identity), in order."""
    unique = []
    for device in devices:
        if not any(device is d for d in unique):
            unique.append(device)
    return unique


def _describe(exc):
    return f"{type(exc).__name__}: {exc}"


def _warn_skipped(name, reason, what="skipped"):
    logger.warning("staged baseline: %s %s: %s", name, what, reason)


class _RunState:
    def __init__(self, key):
        self.key = key
        self.staged = []  # (device, saved exposure) staged by the preprocessor
        self.devices = []  # devices to snapshot (staged here or by the plan)
        self.skipped = {}
        self.ok = []  # devices that survived the start snapshot


class StagedBaseline:
    """
    RunEngine preprocessor that stages `devices` around each run and records
    a snapshot of them at the start and end of the run.

    Parameters
    ----------
    devices : list, optional
        Devices to stage and snapshot. Empty or None: plans pass through.
    exposure : float
        Exposure (``cam.acquire_time``) used while staged by the baseline.
    timeout_margin : float
        Seconds allowed beyond the acquire time for each trigger.
    stream : str
        Name of the event stream.
    """

    def __init__(
        self, devices=None, *, exposure=0.1, timeout_margin=5.0, stream="staged_baseline"
    ):
        self.devices = list(devices or [])
        self.exposure = exposure
        self.timeout_margin = timeout_margin
        self.stream = stream
        self.status = Signal(name="staged_baseline_status", value="ok")

    def __call__(self, plan):
        if not self.devices:
            return (yield from plan)

        runs = {}  # run key -> _RunState
        plan_staged = []  # devices the plan staged itself (not yet unstaged)
        own = {}  # id -> Msg for messages this preprocessor inserted

        def ours(gen, run_key):
            def tag(msg):
                if run_key is not None and msg.run is None:
                    msg = msg._replace(run=run_key)
                own[id(msg)] = msg
                return msg

            return msg_mutator(gen, tag)

        def held(device):
            return any(device is d for state in runs.values() for d, _ in state.staged)

        def mutate(msg):
            if id(msg) in own:
                return None, None
            if msg.command in ("stage", "unstage"):
                if held(msg.obj):
                    # Already staged for this run: the plan must neither
                    # stage it again nor unstage it early.
                    return ours(bps.null(), None), None
                if msg.command == "stage":
                    plan_staged.append(msg.obj)
                else:
                    plan_staged[:] = [d for d in plan_staged if d is not msg.obj]
                return None, None
            if msg.command == "open_run":
                if msg.kwargs.get("staged_baseline") is False:
                    record = {"devices": [], "skipped": {}, "opted_out": True}
                    opened = msg._replace(kwargs=dict(msg.kwargs, staged_baseline=record))
                    return ours(single_gen(opened), msg.run), None
                state = _RunState(msg.run)
                runs[msg.run] = state
                return (
                    ours(self._open(msg, state, plan_staged, held), msg.run),
                    ours(self._start_snapshot(state), msg.run),
                )
            if msg.command == "close_run" and msg.run in runs:
                state = runs[msg.run]
                return (
                    ours(self._close(msg, state), msg.run),
                    ours(self._release(state, runs), msg.run),
                )
            return None, None

        def cleanup():
            for state in list(runs.values()):
                yield from self._release(state, runs)

        return (yield from finalize_wrapper(plan_mutator(plan, mutate), cleanup()))

    def _open(self, msg, state, plan_staged, held):
        for device in _unique(self.devices):
            if any(device is d for d in plan_staged) or held(device):
                state.devices.append(device)
                continue
            if not getattr(device, "connected", True):
                state.skipped[device.name] = "disconnected"
                _warn_skipped(device.name, "disconnected")
                continue
            saved = []
            try:
                saved = yield from set_exposure_for_baseline(
                    device, self.exposure, timeout=self.timeout_margin
                )
                yield Msg("stage", device)
            except _PASS_THROUGH:
                raise
            except Exception as exc:
                state.skipped[device.name] = f"stage failed: {_describe(exc)}"
                _warn_skipped(device.name, state.skipped[device.name])
                yield from self._unstage(device, saved)
                continue
            state.staged.append((device, saved))
            state.devices.append(device)
        record = {
            "devices": [d.name for d in state.devices],
            "skipped": dict(state.skipped),
        }
        return (yield msg._replace(kwargs=dict(msg.kwargs, staged_baseline=record)))

    def _start_snapshot(self, state):
        state.ok, problems = yield from self._snapshot(state.devices)
        yield from self._record(state.ok, problems, self.stream, declare=True)

    def _close(self, msg, state):
        ok, problems = yield from self._snapshot(state.ok)
        if len(ok) == len(state.ok):
            yield from self._record(ok, problems, self.stream, declare=False)
        else:
            yield from self._record(ok, problems, self.stream + "_end", declare=True)
        return (yield msg)

    def _snapshot(self, devices):
        """
        Trigger, then check that describe and read work; return (ok, problems).

        The check reads outside an event bundle (the RunEngine then neither
        records the reading nor collects asset documents), so a device that
        cannot be read is dropped before the stream's object set is chosen.
        """
        triggered, problems = yield from self._trigger(devices)
        ok = []
        for device in triggered:
            try:
                device.describe()
                # declare_stream also asks for the configuration
                device.describe_configuration()
                device.read_configuration()
                yield from bps.read(device)
            except _PASS_THROUGH:
                raise
            except Exception as exc:
                problems.append(f"{device.name}: read failed: {_describe(exc)}")
                _warn_skipped(device.name, f"read failed: {_describe(exc)}", "dropped")
            else:
                ok.append(device)
        return ok, problems

    def _trigger(self, devices):
        """Trigger each device in its own group; return (ok devices, problems)."""
        pending = []
        for device in devices:
            shield = _Shield(device)
            group = f"{self.stream}-{uuid4()}"
            yield Msg("trigger", shield, group=group)
            pending.append((device, shield, group))
        ok, problems = [], []
        for device, shield, group in pending:
            timeout = _acquire_time(device) + self.timeout_margin
            try:
                yield from bps.wait(group, timeout=timeout)
            except TimeoutError:
                problems.append(f"{device.name}: trigger timeout")
                _warn_skipped(device.name, "trigger timeout", "dropped")
                continue
            if shield.error is not None:
                reason = f"trigger failed: {_describe(shield.error)}"
                problems.append(f"{device.name}: {reason}")
                _warn_skipped(device.name, reason, "dropped")
            else:
                ok.append(device)
        return ok, problems

    def _record(self, devices, problems, stream, *, declare):
        self.status.put("; ".join(problems) if problems else "ok")
        if declare:
            yield from bps.declare_stream(*devices, self.status, name=stream)
        yield from bps.create(name=stream)
        try:
            for device in [*devices, self.status]:
                yield from bps.read(device)
            yield from bps.save()
        except _PASS_THROUGH:
            raise
        except Exception as exc:
            # A device failed between the check and this read: losing the
            # event is better than stopping the run.
            logger.warning(
                "staged baseline: %s event not recorded: %s", stream, _describe(exc)
            )
            try:
                yield from bps.drop()
            except _PASS_THROUGH:
                raise
            except Exception:
                pass  # save already closed the bundle

    def _release(self, state, runs):
        """Unstage what this run staged and restore exposures (once)."""
        if runs.get(state.key) is not state:
            return
        del runs[state.key]
        for device, saved in state.staged:
            yield from self._unstage(device, saved)

    def _unstage(self, device, saved):
        try:
            yield Msg("unstage", device)
        except _PASS_THROUGH:
            raise
        except Exception:
            logger.exception("staged baseline: unstage of %s failed", device.name)
        yield from restore_exposure(saved, timeout=self.timeout_margin)
