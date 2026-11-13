from .queueserver import GLOBAL_USER_STATUS
from .printing import boxed_text
from .utils import iterfy
from nbs_core.autoload import loadFromConfig as _loadFromConfig
from nbs_core.autoload import instantiateOphyd, _find_deferred_devices, getMaxLoadPass


def loadDevices(device_config, namespace=None, mode=None):
    device_config = _apply_mode_deferred_config(device_config, mode)
    mode = None
    max_load_pass = getMaxLoadPass(device_config)

    all_devices = {}
    all_groups = {}
    all_roles = {}
    deferred_config = {}
    deferred_devices = set()
    for pass_num in range(1, max_load_pass + 1):
        # print(f"    Load pass {pass_num}/{max_load_pass}")

        _, _, _deferred_config = _find_deferred_devices(device_config, mode=mode)

        devices, groups, roles = loadFromConfig(
            device_config,
            instantiateOphyd,
            alias=True,
            namespace=namespace,
            load_pass=pass_num,
            mode=mode,
        )


        deferred_config.update(_deferred_config)
        deferred_devices.update(_deferred_config.keys())

        for device_name in devices:
            deferred_config.pop(device_name, None)
            deferred_devices.discard(device_name)
        for group, group_devices in groups.items():
            if group in all_groups:
                all_groups[group] = all_groups[group] + group_devices
            else:
                all_groups[group] = group_devices
        all_devices.update(devices)
        all_roles.update(roles)
    device_dict = {key: {"device": device, "loaded": True, "groups": [], "roles": [], "config": device_config.get(key, {})} for key, device in all_devices.items()}
    for group, group_devices in all_groups.items():
        for device in group_devices:
            if device in device_dict:
                device_dict[device]["groups"].append(group)
            else:
                device_dict[device] = {"device": None, "groups": [group], "loaded": False, "roles": [], "config": device_config.get(device, {})}
    
    for role, device in all_roles.items():
        if device in device_dict:
            device_dict[device]["roles"].append(role)
        else:
            device_dict[device] = {"device": None, "roles": [role], "loaded": False, "groups": [], "config": device_config.get(device, {})}
    for device_name, dconf in deferred_config.items():
        dinfo = {"loaded": False, "config": dconf}
        device_dict[device_name] = dinfo

    return device_dict


def _apply_mode_deferred_config(device_config, mode):
    if mode is None:
        return device_config

    active_modes = _normalize_modes(mode)
    filtered_config = {}
    for device_name, config in device_config.items():
        if not isinstance(config, dict):
            filtered_config[device_name] = config
            continue

        device_modes = _normalize_modes(config.get("_modes", []))
        if device_modes and not set(device_modes).intersection(active_modes):
            config = dict(config)
            config["_defer_loading"] = True
        filtered_config[device_name] = config
    return filtered_config


def _normalize_modes(mode):
    if isinstance(mode, (list, tuple, set)):
        return list(mode)
    return [mode]


def loadFromConfig(
    config,
    instantiateDevice,
    alias=True,
    namespace=None,
    load_pass="auto",
    filter_deferred=True,
    mode=None,
):
    devices, groups, roles = _loadFromConfig(
        config, instantiateDevice, alias, namespace, load_pass, filter_deferred, mode=mode
    )
    for key, device in devices.items():
        globals()[key] = device
    return devices, groups, roles


class HardwareGroup:
    def __init__(self, name="", use_redis=False):
        self.groupname = name
        self.devices = GLOBAL_USER_STATUS.request_status_dict(
            f"{self.groupname.upper()}", use_redis=False
        )
        self.descriptions = GLOBAL_USER_STATUS.request_status_dict(
            f"{self.groupname.upper()}_DESCRIPTIONS", use_redis=use_redis
        )

    def values(self):
        return self.devices.values()

    def items(self):
        return self.devices.items()

    def get_key(self, device_or_key):
        if isinstance(device_or_key, str):
            if device_or_key in self.devices:
                return device_or_key
            else:
                raise KeyError(f"Device {device_or_key} not found")
        else:
            for k, v in self.devices.items():
                if v == device_or_key:
                    return k
        raise KeyError(f"Device {device_or_key} not found")

    def get(self, device_or_key):
        key = self.get_key(device_or_key)
        return self.devices[key]

    def add(self, key, device, description="", **kwargs):
        self.devices[key] = device
        has_subdevices = False
        if hasattr(device, "real_positioners"):
            try:
                for k2 in device.real_positioners._fields:
                    self.descriptions[f"{key}.{k2}"] = getattr(
                        device.real_positioners, k2
                    ).name
                    has_subdevices = True
            except Exception as e:
                print(f"Error getting real positioners for {key}: {e}")
        if hasattr(device, "pseudo_positioners"):
            try:
                for k2 in device.pseudo_positioners._fields:
                    self.descriptions[f"{key}.{k2}"] = getattr(
                        device.pseudo_positioners, k2
                    ).name
                    has_subdevices = True
            except Exception as e:
                print(f"Error getting pseudo positioners for {key}: {e}")
        if hasattr(device, "position_axes"):
            try:
                for k2 in device.position_axes:
                    self.descriptions[f"{key}.{k2.attr_name}"] = k2.attr_name
                    has_subdevices = True
            except Exception as e:
                print(f"Error getting position axes for {key}: {e}")
        if not has_subdevices:
            self.descriptions[key] = description

    def remove(self, device_or_key):
        key = self.get_key(device_or_key)
        self.devices.pop(key, None)
        self.descriptions.pop(key, None)
        for dkey in list(self.descriptions.keys()):
            if dkey.split(".")[0] == key:
                self.descriptions.pop(dkey, None)

    def describe(self, verbose=True, textFunction=None):
        title = self.groupname
        text = []
        for key, device in self.devices.items():
            name = device.name
            if textFunction is None:
                text.append(f"Key: {key}; Name: {name}")
            else:
                text.append(textFunction(self, key, device))
            if verbose:
                text.append(f"    {self.descriptions[key]}")
        boxed_text(title, text, "white")


class DetectorGroup(HardwareGroup):
    """
    The beamline's detectors: which are active, and the plot role of each.

    A detector set names detectors by role, as in the ``[detector_sets]``
    tables of beamline.toml::

        [detector_sets.default]
        primary = "sc"
        normalization = "i0"
        reference = "ref"

    Activating a set activates its detectors and gives each its role, so the
    ``plot_hints`` every scan records say which detector is the signal, which
    the normalization and which the energy reference. Active detectors with
    no role are ``auxiliary``.
    """

    ROLES = ("primary", "normalization", "reference", "auxiliary")
    INACTIVE = "inactive"

    def __init__(self, name="detectors", use_redis=False):
        super().__init__(name=name, use_redis=use_redis)
        self.status = GLOBAL_USER_STATUS.request_status_dict(
            f"{self.groupname.upper()}_STATUS", use_redis=use_redis
        )
        self.thresholds = GLOBAL_USER_STATUS.request_status_dict(
            f"{self.groupname.upper()}_THRESHOLDS", use_redis=use_redis
        )
        self.active = GLOBAL_USER_STATUS.request_status_list(
            f"{self.groupname.upper()}_ACTIVE", use_redis=False
        )
        # set name -> {role: [keys]}, roles from ROLES or INACTIVE
        self.detector_sets = GLOBAL_USER_STATUS.request_status_dict(
            f"{self.groupname.upper()}_SETS", use_redis=use_redis
        )
        self.roles = {}

    def add(
        self,
        key,
        device,
        description="",
        activate=True,
        sets=None,
        threshold=None,
        **kwargs,
    ):
        super().add(key, device, description)
        self.status[key] = "inactive"
        if activate:
            self.activate(key)
        if sets is not None:
            for set_name in iterfy(sets):
                self.add_to_set(key, set_name)
        if threshold is not None:
            self.thresholds[key] = threshold

    def remove(self, device_or_key):
        self.deactivate(device_or_key)
        key = self.get_key(device_or_key)
        super().remove(device_or_key)
        self.status.pop(key, None)
        self.thresholds.pop(key, None)
        self.roles.pop(key, None)

    def activate(self, device_or_key, role=None):
        key = self.get_key(device_or_key)
        detector = self.devices[key]
        if self.status[key] == "disabled":
            print(f"Detector {key} is disabled and will not be activated")
            return
        else:
            self.status[key] = "active"
        if detector not in self.active:
            self.active.append(detector)
        if role is not None:
            self.set_role(key, role)

    def deactivate(self, device_or_key):
        key = self.get_key(device_or_key)
        device = self.get(device_or_key)
        if device in self.active:
            idx = self.active.index(device)
            self.active.pop(idx)
        if self.status[key] != "disabled":
            self.status[key] = "inactive"

    def _check_role(self, role):
        if role not in self.ROLES and role != self.INACTIVE:
            raise ValueError(
                f"Unknown detector role {role!r}; use one of {', '.join(self.ROLES + (self.INACTIVE,))}"
            )

    def activate_set(self, set_name):
        """
        Activate a set's detectors in their roles, and deactivate its ``inactive`` ones.

        Detectors outside the set keep their state; the roles of all others
        are cleared, so only this set's detectors have a role other than
        ``auxiliary``.
        """
        if set_name not in self.detector_sets:
            raise KeyError(
                f"No detector set {set_name!r}; have {', '.join(self.detector_sets) or 'none'}"
            )
        self.roles.clear()
        for role, keys in self.detector_sets[set_name].items():
            for key in keys:
                if role == self.INACTIVE:
                    self.deactivate(key)
                else:
                    self.activate(key, role=role)

    def deactivate_set(self, set_name):
        for role, keys in self.detector_sets.get(set_name, {}).items():
            for key in keys:
                self.deactivate(key)
                self.roles.pop(key, None)

    def add_set(self, set_name, set_keys=None, **roles):
        """
        Define a detector set.

        Parameters
        ----------
        set_name : str
            Name of the set.
        set_keys : list of str, optional
            Detectors with no particular role (``auxiliary``).
        **roles : str or list of str
            Detectors by role: ``primary``, ``normalization``, ``reference``,
            ``auxiliary`` or ``inactive``. Empty names are skipped.
        """
        det_set = {}
        if set_keys:
            roles = {**roles, "auxiliary": list(iterfy(roles.get("auxiliary") or [])) + list(set_keys)}
        for role, keys in roles.items():
            self._check_role(role)
            keys = [self.get_key(k) for k in iterfy(keys) if k]
            if keys:
                det_set[role] = keys
        self.detector_sets[set_name] = det_set

    def add_to_set(self, device_or_key, set_name, role="auxiliary"):
        """Add one detector to a set (made if new) in a role."""
        self._check_role(role)
        key = self.get_key(device_or_key)
        det_set = dict(self.detector_sets.get(set_name, {}))
        for other in det_set:
            det_set[other] = [k for k in det_set[other] if k != key]
        det_set[role] = det_set.get(role, []) + [key]
        self.detector_sets[set_name] = {r: k for r, k in det_set.items() if k}

    def set_role(self, key, role):
        """Give an active detector a plot role; ``auxiliary`` or None clears it."""
        key = self.get_key(key)
        if role in (None, "auxiliary"):
            self.roles.pop(key, None)
            return
        self._check_role(role)
        self.roles[key] = role

    def save_active_as_set(self, set_name):
        """Save the active detectors, in their current roles, as a set."""
        det_set = {}
        for device in self.active:
            key = self.get_key(device)
            det_set.setdefault(self.roles.get(key, "auxiliary"), []).append(key)
        self.detector_sets[set_name] = det_set

    def enable(self, device_or_key, activate=True):
        key = self.get_key(device_or_key)
        self.status[key] = "inactive"
        if activate:
            self.activate(device_or_key)

    def disable(self, device_or_key):
        key = self.get_key(device_or_key)
        self.deactivate(device_or_key)
        self.status[key] = "disabled"

    def get_plot_hints(self):
        plot_hints = {}
        for detector in self.active:
            key = self.get_key(detector)
            role = self.roles.get(key, "auxiliary")
            if role not in plot_hints:
                plot_hints[role] = []
            if hasattr(detector, "get_plot_hints"):
                plot_hints[role] += detector.get_plot_hints()
            else:
                plot_hints[role].append(detector.name)
        return plot_hints
