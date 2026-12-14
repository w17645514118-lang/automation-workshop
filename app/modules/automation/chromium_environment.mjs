// Chromium only needs OS settings. The Node bridge owns target login and model authentication.
const systemNames = new Set([
  'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'SYSTEMDRIVE', 'PROGRAMFILES',
  'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
  'TEMP', 'TMP', 'TMPDIR', 'HOME', 'LANG', 'LC_ALL', 'TZ', 'DISPLAY', 'WAYLAND_DISPLAY',
  'XDG_RUNTIME_DIR', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'DBUS_SESSION_BUS_ADDRESS', 'XAUTHORITY',
]);

export function chromiumEnvironment(environment) {
  return Object.fromEntries(Object.entries(environment).filter(([name]) => systemNames.has(name.toUpperCase())));
}
