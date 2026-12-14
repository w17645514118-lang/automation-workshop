"""Select environment variables for the trusted Node automation bridge."""
from collections.abc import Mapping
import os
import re


TARGET_NAME = r"[a-z][a-z0-9_]{0,30}"
TARGET_RESOURCE = "automation-target:" + TARGET_NAME


def target_prefix(identifier):
    return "TARGET_" if identifier == "default" else f"TARGET_{identifier.upper()}_"


def automation_target_id(key):
    return key.split(":", 1)[1] if re.fullmatch(TARGET_RESOURCE, key) else None


def configured_target(identifier):
    return bool(os.environ.get(target_prefix(identifier) + "URL"))


class BridgeEnvironment(Mapping):
    """Read-only subprocess environment with a value-free diagnostic representation."""
    def __init__(self, values):
        self._values = values

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return "<BridgeEnvironment configured>"


TARGET_SETTINGS = ("URL", "USER", "PASSWORD", "ALLOW_WRITES", "USER_SELECTOR", "PASSWORD_SELECTOR",
                   "LOGIN_SELECTOR", "ORG_SELECTOR", "ORG", "PREVIEW_CONTROLS")

SYSTEM_SETTINGS = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
    "USERNAME", "USER", "LOGNAME", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR", "HOME", "LANG", "LC_ALL", "TZ",
    "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
    "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY",
)
BRIDGE_SETTINGS = (
    "PLAYWRIGHT_BROWSERS_PATH", "AUTOMATION_BROWSER_CHANNEL", "HEADLESS",
    "AUTOMATION_ALLOW_AI_ACT", "AUTOMATION_MODEL_REQUEST_LIMIT", "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "COMPANY_MODEL_FAMILY",
)


def browser_env(identifier, *, include_model=True, connection=None):
    prefix = target_prefix(identifier)
    values = {name: os.environ[name] for name in (*SYSTEM_SETTINGS, *BRIDGE_SETTINGS) if name in os.environ}
    for suffix in (*TARGET_SETTINGS, "READY_CONTROL", "LOGIN_SUBMIT_URL", "PROBE_ONLY"):
        if value := (os.environ.get(prefix + suffix) if connection is None else connection.get(suffix)):
            values["TARGET_" + suffix] = value
    if not values.get("TARGET_URL"):
        raise ValueError("请配置目标系统 " + identifier)
    if not include_model:
        for key in ("ISSUER", "ISSUER_CODE"):
            if value := os.environ.get(prefix + key):
                values["TARGET_" + key] = value
        values["TARGET_DETERMINISTIC_UI"] = "true"
        if identifier == "jialing":
            values["TARGET_JIALING_FLOW"] = "true"
        return BridgeEnvironment(values)
    from app.platform.models.gateway import ConfigurationError, configured_model_settings, gateway_base_url
    try:
        model = configured_model_settings()
        base = gateway_base_url(model["endpoint"])
    except ConfigurationError:
        pass  # Explicit DOM bindings support offline execution.
    else:
        values.update(COMPANY_MODEL_BASE_URL=base, COMPANY_MODEL_API_KEY=model["api_key"],
                      COMPANY_MODEL_NAME=model["model"], COMPANY_MODEL_USER=model["identity"])
    return BridgeEnvironment(values)


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
