"""Bounded local diagnostic for the Ubuntu 249.11 manager's missing UpheldBy field."""
import fcntl
import os
import re
import stat
import sys
from xml.etree import ElementTree


def _graph_check(condition, message):
    if not condition:
        raise ValueError(message)


def _verify_dump(stream, size, name, active, substate, wanted):
    # The manager returns its complete graph. Keep only matching structural
    # fields and reject any inbound edge in either direction, including aliases.
    unit = name.encode("ascii")
    service = unit[:-6] + b".service"
    expected = {b"Unit Load State": b"loaded", b"Unit Active State": active.encode(), b"Timer State": substate.encode(),
                b"Need Daemon Reload": b"no", b"Transient": b"no", b"Fragment Path": b"/etc/systemd/system/" + unit,
                b"Unit": service, b"Triggers": service}
    if wanted:
        expected[b"WantedBy"] = wanted.encode()
    expected_by_unit = {unit: expected, service: {b"Unit Load State": b"loaded", b"Unit Active State": b"inactive",
                        b"Need Daemon Reload": b"no", b"Transient": b"no", b"TriggeredBy": unit,
                        b"Fragment Path": b"/etc/systemd/system/" + service}}
    headers = {b"-> Unit " + key + b":": key for key in expected_by_unit}
    _graph_check(0 < size <= 16 * 1024**2, "legacy manager dump size unknown")
    forbidden = {b"UpheldBy", b"RequiredBy", b"BoundBy", b"RequisiteOf", b"OnSuccessOf", b"OnFailureOf"}
    total, inside, fields = 0, None, {}
    while line := stream.readline(65537):
        first = total == 0
        total += len(line)
        _graph_check(len(line) <= 65536 and total <= size and line.endswith(b"\n"), "incomplete legacy manager dump")
        line = line[:-1]
        if first:
            _graph_check(re.fullmatch(rb"Manager: systemd 249 \(249\.11-[A-Za-z0-9.+~_-]+\)", line),
                         "unsupported legacy manager dump")
        if line.startswith(b"-> "):
            inside = headers.get(line)
            if inside:
                _graph_check(inside not in fields, "duplicate legacy manager unit")
                fields[inside] = {}
        if line.startswith(b"\tUpholds:"):
            edge = line.split()
            _graph_check(len(edge) >= 3 and edge[1] not in expected_by_unit, "timer has an unreviewed activation source")
        if inside and line.startswith(b"\t"):
            key, _, value = line[1:].partition(b": ")
            _graph_check(key not in forbidden and not (key in {b"WantedBy", b"TriggeredBy"}
                         and key not in expected_by_unit[inside]), "timer has an unreviewed activation source")
            if key in expected_by_unit[inside]:
                _graph_check(key not in fields[inside], "duplicate legacy manager field")
                fields[inside][key] = value.split(b" (", 1)[0] if key in (b"Triggers", b"WantedBy", b"TriggeredBy") else value
    _graph_check(total == size and fields == expected_by_unit, "unknown legacy manager unit state")


def _verify_249_timer(name, active, substate, wanted):
    # A private connection keeps an inactive, disabled unit loaded for this
    # single observation. Dropping the connection releases the reference.
    import dbus
    _graph_check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,96}\.timer", name)
         and (active, substate) in {("active", "waiting"), ("inactive", "dead")}
         and wanted in {"", "timers.target"}, "unknown legacy timer request")
    bus = dbus.bus.BusConnection("unix:path=/run/dbus/system_bus_socket")
    try:
        daemon = "org.freedesktop.DBus"
        systemd = "org.freedesktop.systemd1"
        manager = "/org/freedesktop/systemd1"
        owner = bus.call_blocking(daemon, "/org/freedesktop/DBus", daemon, "GetNameOwner", "s", (systemd,), timeout=1)
        pid = bus.call_blocking(daemon, "/org/freedesktop/DBus", daemon, "GetConnectionUnixProcessID", "s",
                                (owner,), timeout=1)
        _graph_check(pid == 1, "unexpected systemd manager peer")

        def call(method, signature="", arguments=()):
            return bus.call_blocking(owner, manager, systemd + ".Manager", method, signature, arguments, timeout=1)

        for unit in (name, name[:-6] + ".service"):
            call("RefUnit", "s", (unit,))
            path = call("GetUnit", "s", (unit,))
            xml = bus.call_blocking(owner, path, daemon + ".Introspectable", "Introspect", "", (), timeout=1)
            _graph_check(len(xml) <= 131072, "oversize legacy unit interface")
            interfaces = [i for i in ElementTree.fromstring(xml).findall("interface") if i.get("name") == systemd + ".Unit"]
            _graph_check(len(interfaces) == 1, "missing legacy unit interface")
            props = interfaces[0].findall("property")
            types = {p.get("name"): (p.get("type"), p.get("access")) for p in props}
            _graph_check(len(props) == len(types) and not ({"UpheldBy", "Upholds"} & types.keys())
                 and all(types.get(k) == ("as", "read") for k in ("Names", "WantedBy", "RequiredBy", "RequisiteOf",
                                                                  "BoundBy", "Triggers", "TriggeredBy", "OnSuccessOf", "OnFailureOf")),
                 "unverified legacy unit interface")
            names = bus.call_blocking(owner, path, daemon + ".Properties", "Get", "ss", (systemd + ".Unit", "Names"), timeout=1)
            _graph_check(list(names) == [unit], "legacy timer has aliases")
        with os.fdopen(call("DumpByFileDescriptor").take(), "rb") as stream:
            fd = stream.fileno()
            before = os.fstat(fd)
            _graph_check(stat.S_ISREG(before.st_mode) and before.st_uid == 0 and before.st_nlink == 0,
                         "unverified legacy manager file descriptor")
            if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY:
                seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW
                _graph_check(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals == seals, "mutable legacy manager dump")
            _verify_dump(stream, before.st_size, name, active, substate, wanted)
            after = os.fstat(fd)
            _graph_check((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                 (after.st_size, after.st_mtime_ns, after.st_ctime_ns), "legacy manager dump changed")
    finally:
        bus.close()


def main(arguments):
    try:
        _graph_check(len(arguments) == 5 and arguments[0] == "--timer-249", "unsupported timer observation")
        _verify_249_timer(*arguments[1:])
    except Exception:
        return 1
    print("verified")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
