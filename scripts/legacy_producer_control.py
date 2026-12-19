"""Hold legacy producers under the retained release and root-cron locks.

The caller supplies an independently reviewed, private host plan. The original
table transitions directly to the fully cold table, including the health job. Docker
restart policies and timer enablement are persistent changes. This module
never starts a container, runs a job, or makes a release decision.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import time

from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate
from services.production_migration import file_identity
from services.production_release_lock import RetainedReleaseLock


need = gate._require
NO_RESTART = {"Name": "no", "MaximumRetryCount": 0}
# Pausing and restoring change the same cron table, timers and restart policies.
PRODUCER_CHANGE_SECONDS = 310
FREEZE_AND_WITHDRAW_SECONDS = 490  # Includes restoration of the producers.
PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "Job",
              "Transient", "NeedDaemonReload", "FragmentPath", "DropInPaths")


def source_sha256():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _reader_source(reader):
    with Path(__file__).with_name("legacy_systemd_249_reader.py").open("rb") as stream:
        raw = stream.read(legacy.bounded.MAX_INPUT + 1)
    need(0 < len(raw) <= legacy.bounded.MAX_INPUT and hashlib.sha256(raw).hexdigest() == reader["source_sha256"],
         "legacy systemd reader source changed")
    return raw


def _policy(value):
    need(type(value) is dict and set(value) == {"Name", "MaximumRetryCount"}, "unknown restart policy")
    name, retries = value["Name"], value["MaximumRetryCount"]
    need(name in {"no", "always", "unless-stopped", "on-failure"} and type(retries) is int
         and 0 <= retries <= 2**31 - 1 and (name == "on-failure" or retries == 0), "unsupported restart policy")
    return f"{name}:{retries}" if retries else name


def _table(original, staged, cold):
    """Only complete active job lines may disappear; comments and variables stay intact."""
    def job(line):
        raw = line.strip()
        return bool(raw and not raw.startswith(b"#") and not re.match(rb"^[A-Za-z_][A-Za-z_0-9]*\s*=", raw))

    rows = [raw.splitlines(keepends=True) for raw in (original, staged, cold)]
    need(all(0 < len(raw) <= legacy.MAX_CRON and raw.endswith(b"\n") and b"\0" not in raw
             for raw in (original, staged, cold)) and len(rows[0]) == len(rows[1]) == len(rows[2])
         and not any(job(line) for line in rows[2]), "incomplete legacy cron inventory")
    for before, paused, after in zip(*rows):
        if paused != before:
            need(job(before) and before.count(b"\n") == 1 and paused ==
                 b"# schedule-guard paused " + hashlib.sha256(before).hexdigest().encode() + b"\n"
                 and after == paused, "unreviewed staged cron change")
        elif job(before):
            need(after != paused and after.startswith(b"# controlled-legacy-stop "), "uncontrolled root cron entry")
        else:
            need(after == paused, "unreviewed cron metadata change")


def _only_restored_health_job(cron, children):
    """Debian cron may start the every-minute health check on the reload tick."""
    def digest(data):
        return hashlib.sha256(data).hexdigest()

    daemon = cron["daemon"]
    roots = [row for row in children if row.get("parent") == daemon["pid"]]
    need(len(cron["entries"]) == len(roots) == 1 and roots[0].get("uid") == legacy.ROOT_UID
         and daemon["command_sha256"] == digest(b"/usr/sbin/cron\0-f\0-P\0")
         and roots[0].get("command_sha256") == digest(b"/usr/sbin/CRON\0-f\0-P\0"),
         "unrecognized cron child during restoration")
    # cron_children returns only descendants of this daemon. Require one job
    # manager and its one exact bash invocation of the pinned health script.
    entry = cron["entries"][0]
    executable = entry["executable"]
    path = os.fsencode(executable["path"])
    jobs = [row for row in children if row.get("parent") == roots[0]["pid"]]
    need(len(jobs) == 1 and jobs[0].get("uid") == legacy.ROOT_UID
         and jobs[0].get("command_sha256") == digest(b"bash\0" + path + b"\0")
         and entry["sha256"] == digest(b"* * * * * " + path + b"\n")
         and executable["sha256"] == "b7a7c56e6b9f3075ccc94e40c331a9e3002a80345346b877280ba7d93792c78a",
         "unexpected job during cron restoration")
    legacy._bound(executable, executable=True)


def _unit_file(path, digest, *, timer=False):
    fd = os.open(legacy.private.safe_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == legacy.ROOT_UID and info.st_nlink == 1
             and not info.st_mode & 0o022 and 0 < info.st_size <= 65536, "unsafe timer or service definition")
        raw = stream.read(65537)
        need(len(raw) == info.st_size and hashlib.sha256(raw).hexdigest() == digest,
             "timer or service definition changed")
    if timer:
        # enable/disable is permitted only for this single standard boot link.
        sections = re.split(rb"^\[([^\]\n]+)\][ \t]*\r?$", raw, flags=re.M)
        install = [body for section, body in zip(sections[1::2], sections[2::2]) if section == b"Install"]
        need(len(install) == 1 and b"\\" not in raw and b".include" not in raw and
             [line.strip() for line in install[0].splitlines() if line.strip()
              and not line.lstrip().startswith((b"#", b";"))] == [b"WantedBy=timers.target"],
             "unsupported timer installation targets")


class ProducerControl:
    """All methods run in the single holder of the original release and writer locks."""

    def __init__(self, cap, release, plan, state_dir):
        need(type(cap) is legacy.LegacyTakeover and type(cap.transport) is legacy.NativeTransport
             and type(release) is RetainedReleaseLock, "retained native producer capabilities required")
        cap.check()
        release.check()
        self.cap, self.release, self.p, self.root = cap, release, plan, Path(state_dir)
        self.directory = file_identity(self.root, directory=True)
        keys = {"legacy_sha256", "release_lock", "source_sha256", "original_cron", "systemctl", "busctl",
                "restart_policies", "timers", "state_directory"}
        need(type(plan) is dict and set(plan) in (keys, keys | {"systemd_249"}) and plan["source_sha256"] == source_sha256()
             and plan["legacy_sha256"] == gate._hash(cap.plan) and plan["release_lock"] == release.identity
             and plan["state_directory"] == self.directory and self.root != cap.root,
             "unbound producer plan or evidence")
        self.legacy_directory = file_identity(cap.root, directory=True)
        self.plan_hash = gate._hash(plan)
        self.original = legacy._bound(plan["original_cron"])
        _table(self.original, cap.before, cap.after)
        need(self.original != cap.before and cap.before != cap.after, "distinct staged cron tables required")
        if "systemd_249" in plan:
            reader = plan["systemd_249"]
            need(type(reader) is dict and set(reader) == {"python", "source_sha256"}
                 and reader["python"]["path"] == "/usr/bin/python3.10", "reviewed Ubuntu system reader required")
            legacy._bound(reader["python"], executable=True)
            _reader_source(reader)
        for key in ("systemctl", "busctl"):
            need(plan[key]["path"] == "/usr/bin/" + key, "fixed systemd client required")
            legacy._bound(plan[key], executable=True)
        need(type(plan["restart_policies"]) is dict and set(plan["restart_policies"]) == set(legacy.ROLES),
             "all legacy container policies required")
        for policy in plan["restart_policies"].values():
            _policy(policy)
        timers = plan["timers"]
        need(type(timers) is dict and 0 < len(timers) <= 32, "bounded legacy timer inventory required")
        for name, row in timers.items():
            need(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,96}\.timer", name)
                 and set(row) == {"timer_sha256", "service_sha256", "next_us", "persistent", "stamp_mtime_ns"}
                 and all(gate.HEX64.fullmatch(row[key]) for key in ("timer_sha256", "service_sha256"))
                 and type(row["persistent"]) is bool and type(row["next_us"]) is int and row["next_us"] > 0
                 and type(row["stamp_mtime_ns"]) is int and (row["stamp_mtime_ns"] > 0 if row["persistent"]
                                                            else row["stamp_mtime_ns"] == 0),
                 "incomplete reviewed timer definition")

    def _check(self, *, active=False):
        self.release.check()
        self.cap.check(active=active)
        need(file_identity(self.root, directory=True) == self.directory and self.plan_hash == gate._hash(self.p)
             and file_identity(self.cap.root, directory=True) == self.legacy_directory
             and gate._hash(self.cap.plan) == self.p["legacy_sha256"], "producer binding changed")
        if "systemd_249" in self.p:
            legacy._metadata(self.p["systemd_249"]["python"])
        for key in ("systemctl", "busctl"):
            legacy._metadata(self.p[key])
        if active:
            need(time.time_ns() // 1000 + (legacy.CRON_RELOAD_SECONDS + 5) * 1000000 <
                 min(row["next_us"] for row in self.p["timers"].values()), "timer could catch up during withdrawal")

    def _show(self, name, *extra):
        props = (*PROPERTIES, *extra)
        raw = self.cap.transport._run([self.p["systemctl"]["path"], "--no-pager", "--all", "show", name,
                                       "--property=" + ",".join(props)])
        lines = raw.decode().splitlines()
        values = dict(line.split("=", 1) for line in lines)
        need(len(values) == len(lines), "duplicate systemd property")
        need(set(values) in (set(props), set(props) - {"UpheldBy"}) and values["Id"] == name and values["LoadState"] == "loaded"
             and values["NeedDaemonReload"] == values["Transient"] == "no" and not values["Job"]
             and not values["DropInPaths"] and values["FragmentPath"] == "/etc/systemd/system/" + name,
             "unknown systemd unit state")
        return values

    def _timer(self, name):
        row = self.p["timers"][name]
        service = name[:-6] + ".service"
        incoming = ("RequiredBy", "BoundBy", "RequisiteOf", "OnSuccessOf", "OnFailureOf")
        timer = self._show(name, "Triggers", "Persistent", "Unit", "WantedBy", "UpheldBy", "TriggeredBy", *incoming)
        target = self._show(service, "TriggeredBy", "MainPID", "ControlPID", "Type", "WantedBy", "UpheldBy", *incoming)
        trigger_verified = target["TriggeredBy"] == name
        if "UpheldBy" in timer or "UpheldBy" in target:
            need(timer.get("UpheldBy") == target.get("UpheldBy") == "", "unknown systemd upholder")
        else:
            need("systemd_249" in self.p, "reviewed legacy systemd reader required")
            reader = self.p["systemd_249"]
            legacy._metadata(reader["python"])
            result = legacy.bounded._capture([reader["python"]["path"], "-I", "-B", "-", "--timer-249", name,
                                              timer["ActiveState"], timer["SubState"], timer["WantedBy"]],
                                             input_bytes=_reader_source(reader), deadline=time.monotonic() + 3, max_bytes=64)
            need(result == b"verified\n", "unverified legacy systemd dependency graph")
            # An idle timer can be collected between the two systemctl calls.
            # The reader held both references and verified the service's TriggeredBy.
            if not target["TriggeredBy"] and timer["ActiveState"] == "inactive":
                trigger_verified = True
        _unit_file(timer["FragmentPath"], row["timer_sha256"], timer=True)
        _unit_file(target["FragmentPath"], row["service_sha256"])
        need(timer["Triggers"] == timer["Unit"] == service and trigger_verified
             and target["ActiveState"] == "inactive" and target["SubState"] == "dead"
             and target["MainPID"] == target["ControlPID"] == "0" and target["UnitFileState"] == "static"
             and target["Type"] == "oneshot" and timer["Persistent"] == ("yes" if row["persistent"] else "no"),
             "legacy timer service active or unbound")
        need((timer["ActiveState"], timer["SubState"]) in {("active", "waiting"), ("inactive", "dead")}
             and timer["UnitFileState"] in {"enabled", "disabled"}
             and timer["WantedBy"] == ("timers.target" if timer["UnitFileState"] == "enabled" else "")
             and not timer["TriggeredBy"] and not target["WantedBy"]
             and all(not timer[key] and not target[key] for key in incoming),
             "unknown legacy timer state or activation source")
        if row["persistent"]:
            stamp = Path("/var/lib/systemd/timers") / ("stamp-" + name)
            info = legacy.private.safe_path(stamp).lstat()
            need(stat.S_ISREG(info.st_mode) and info.st_uid == legacy.ROOT_UID and info.st_nlink == 1
                 and info.st_mtime_ns == row["stamp_mtime_ns"], "persistent timer already fired or stamp changed")
        active = timer["ActiveState"] == "active"
        if active:
            unit = "".join(c if c.isascii() and c.isalnum() else f"_{ord(c):02x}" for c in name)
            def timestamp(prop):
                raw = self.cap.transport._run([self.p["busctl"]["path"], "--system", "get-property",
                        "org.freedesktop.systemd1", "/org/freedesktop/systemd1/unit/" + unit,
                        "org.freedesktop.systemd1.Timer", prop])
                need(re.fullmatch(rb"t [0-9]+\n?", raw), "unknown timer deadline")
                return int(raw.split()[1])
            need(timestamp("NextElapseUSecRealtime") == row["next_us"]
                 and timestamp("NextElapseUSecMonotonic") in {0, 2**64 - 1}, "timer deadline differs")
        return {"enabled": timer["UnitFileState"] == "enabled", "active": active}

    def _snapshot(self, *, running, restoring_cron=False):
        self._check()
        cron = self.cap.plan["cron"]
        raw = self.cap.transport.cron_read(cron["binary"]["path"])
        tables = {self.original: "original", self.cap.after: "cold"}
        children = self.cap.transport.cron_children(cron["daemon"])
        if restoring_cron and children:
            need(raw == self.original, "unexpected cron while awaiting restoration")
            _only_restored_health_job(cron, children)
        else:
            need(raw in tables and not children, "unknown cron or child active")
        result = {"cron": tables[raw], "policies": {}, "timers": {}}
        for role, expected in self.cap.plan["containers"].items():
            row = self.cap.transport.inspect(self.cap.plan["docker"]["path"], expected["id"])
            state = row["State"]
            need(legacy.container_identity(row) == expected and not any(state.get(k)
                 for k in ("Restarting", "Paused", "Dead", "OOMKilled", "Error")) and
                 ((state["Running"] is True and state["Status"] == "running") or (not running
                 and state["Running"] is False and state["Status"] == "exited" and state.get("ExitCode") == 0)),
                 "original container changed or uncertain")
            policy = row["HostConfig"]["RestartPolicy"]
            _policy(policy)
            need(policy in (self.p["restart_policies"][role], NO_RESTART), "unknown container restart policy")
            result["policies"][role] = policy
        result["timers"] = {name: self._timer(name) for name in self.p["timers"]}
        self._check()
        return result

    def _has(self, name):
        path = self.root / (name + ".json")
        need(not gate._present(path.with_name(path.name + ".pending")), "partial producer record; query evidence")
        if not gate._present(path):
            return False
        value = gate._read(path)
        need(value.get("plan") == self.plan_hash and value.get("step") == name, "foreign producer evidence")
        return True

    def _mark(self, name, **data):
        need(not self._has(name), "producer operation already attempted")
        gate._write(self.root / (name + ".json"), {"plan": self.plan_hash, "step": name, **data})

    def _before_term(self):
        need(not any("term." in path.name or path.name.startswith("stopped.") or path.name.endswith(".pending")
                     for path in gate._bounded_paths(self.cap.root, 256)), "legacy termination or incomplete takeover")

    def _apply(self, name, read, expected, desired, write, guard, *, before_intent=None):
        guard()
        need(read() == expected, "producer precondition changed")
        if expected == desired:
            return
        if before_intent is None:
            self._mark(name)
        guard()
        need(read() == expected, "producer changed before mutation")
        if before_intent is not None:
            before_intent()
            self._mark(name)
        write()
        guard()
        need(read() == desired, "producer mutation result unknown")

    def _change_policy(self, phase, role, current, desired, guard):
        def write():
            binary = self.cap.plan["docker"]["path"]
            identifier = self.cap.plan["containers"][role]["id"]
            self.cap.transport._run([binary, "update", "--restart=" + _policy(desired), identifier])
        self._apply(f"{phase}.policy.{role}", lambda: self._snapshot(running=True)["policies"][role],
                    current, desired, write, guard)

    def _change_timer(self, phase, name, field, current, desired, guard):
        action = {("active", True): "start", ("active", False): "stop",
                  ("enabled", True): "enable", ("enabled", False): "disable"}[field, desired]
        self._apply(f"{phase}.{field}.{name}", lambda: self._timer(name)[field], current, desired,
                    lambda: self.cap.transport._run([self.p["systemctl"]["path"], action, name]), guard)

    def _cron(self, name, expected, record, raw, guard, *, before_install=None, reload_guard=None):
        cron = self.cap.plan["cron"]
        binary = cron["binary"]["path"]
        generation = boundary = None

        def read():
            return self.cap.transport.cron_read(binary)

        def verify_install():
            need(legacy._bound(record) == raw and self.cap.transport.cron_generation(expected) == old_generation,
                 "cron generation changed before install")
            if before_install is not None:
                before_install()

        def install():
            nonlocal generation, boundary
            self.cap.transport.cron_install(binary, Path(record["path"]))
            # Pin before a potentially slow ingress check can miss the reload.
            generation = self.cap.transport.cron_generation(raw)
            boundary = [time.time_ns() // 1000, time.monotonic_ns() // 1000]

        def check():
            if generation is not None and reload_guard is not None:
                reload_guard()
            else:
                guard()

        def readback():
            need(read() == raw and self.cap.transport.cron_generation(raw) == generation, "cron changed during reload")

        old_generation = self.cap.transport.cron_generation(expected)
        # A failed preflight must not look like a possibly delivered cron install.
        self._apply(name, read, expected, raw, install, check, before_intent=verify_install)
        until = boundary[1] / 1_000_000 + legacy.CRON_RELOAD_SECONDS
        while time.monotonic() < until:
            check()
            event = self.cap.transport.cron_reload(cron["daemon"], self.cap.plan["host_boot_id"], boundary)
            readback()
            children = self.cap.transport.cron_children(cron["daemon"])
            if children and reload_guard is not None:
                _only_restored_health_job(cron, children)
            if event and not children:
                guard()
                readback()
                need(not self.cap.transport.cron_children(cron["daemon"]) and time.monotonic() < until,
                     "cron reload confirmation lost")
                self._mark(name + ".confirmed", generation=generation, boundary_us=boundary, reload=event)
                return
            time.sleep(min(1, max(0, until - time.monotonic())))
        raise gate.AdmissionUncertain("cron reload unconfirmed")

    def _confirmed(self, name, raw):
        need(self._has(name + ".confirmed"), "cron reload unconfirmed")
        record = gate._read(self.root / (name + ".confirmed.json"))
        need(self.cap.transport.cron_generation(raw) == record["generation"] and record["reload"],
             "confirmed cron generation changed")

    def _require_time(self, seconds, action):
        self._check(active=True)
        self._before_term()
        end_us = min(self.cap.plan["expires_at"] * 1_000_000,
                     min(row["next_us"] for row in self.p["timers"].values()))
        now_us = time.time_ns() // 1000
        need(self.cap.plan["not_before"] * 1_000_000 <= now_us
             and now_us + seconds * 1_000_000 < end_us, f"insufficient time to {action}")

    def require_pause_time(self):
        """Reserve both phases before the first change, never during reload or undo."""
        self._require_time(PRODUCER_CHANGE_SECONDS + FREEZE_AND_WITHDRAW_SECONDS, "pause, freeze and withdraw")

    def require_restore_time(self):
        self._require_time(PRODUCER_CHANGE_SECONDS, "restore producers")

    def _original_settings(self, snapshot):
        return (snapshot["cron"] == "original" and snapshot["policies"] == self.p["restart_policies"]
                and all(timer == {"enabled": True, "active": True} for timer in snapshot["timers"].values()))

    def hold(self):
        def guard():
            self._check(active=True)
            self._before_term()
        self.require_pause_time()
        need(not any(self.root.iterdir()) and not any(self.cap.root.iterdir()), "producer hold already attempted")
        snapshot = self._snapshot(running=True)
        need(self._original_settings(snapshot), "legacy producers differ from original plan")
        generation = self.cap.transport.cron_generation(self.original)
        self.require_pause_time()
        self._mark("hold", cron_generation=generation)
        cold = self.root / "cron.cold"
        legacy._raw_once(cold, self.cap.after)
        self._cron("hold.cron", self.original, legacy._record(cold)[0], self.cap.after, guard,
                   before_install=self.require_pause_time)
        for name in self.p["timers"]:
            for field in ("enabled", "active"):
                self._change_timer("hold", name, field, True, False, guard)
        for role, original in self.p["restart_policies"].items():
            self._change_policy("hold", role, original, NO_RESTART, guard)
        self._confirmed("hold.cron", self.cap.after)
        self._mark("held")
        guard()
        gate._write(self.cap.root / legacy.PRODUCER_HOLD, {
            "operation_id": self.cap.plan["operation_id"], "legacy_sha256": self.p["legacy_sha256"],
            "producer_plan_sha256": self.plan_hash, "producer_directory": self.directory,
            "legacy_directory": self.legacy_directory, "receipt_sha256": gate._hash(gate._read(self.root / "hold.cron.confirmed.json")),
        })
        return self.query()

    def query(self):
        self._check()
        need(self._has("hold"), "unknown producer operation")
        snapshot = self._snapshot(running=False)
        if self._has("withdrawn"):
            self._restored(snapshot)
            return "withdrawn"
        disabled = all(value == {"active": False, "enabled": False} for value in snapshot["timers"].values())
        if self._has("held") and not self._has("withdraw") and disabled and all(
                policy == NO_RESTART for policy in snapshot["policies"].values()):
            if snapshot["cron"] == "cold" and gate._present(self.cap.root / legacy.PRODUCER_HOLD):
                proof = self.cap._producer_cron(active=False)
                need(proof["producer_plan_sha256"] == self.plan_hash, "producer cron belongs to a different plan")
                return "held"
        return "partial"

    def _restored(self, snapshot):
        need(self._original_settings(snapshot), "restored producer settings differ")
        if self._has("withdraw.cron"):
            self._confirmed("withdraw.cron", self.original)
        else:
            initial = gate._read(self.root / "hold.json")["cron_generation"]
            need(self.cap.transport.cron_generation(self.original) == initial, "original cron generation changed")

    def withdrawal_preflight(self):
        self._check(active=True)
        self._before_term()
        need(self._has("hold") and not self._has("withdraw"), "withdrawal already attempted or unknown")
        current = self._snapshot(running=True)
        if current["cron"] == "original":
            need(not self._has("hold.cron"), "outcome of cron install unknown")
            need(self.cap.transport.cron_generation(self.original) == gate._read(
                 self.root / "hold.json")["cron_generation"], "original cron generation changed")
        else:
            need(current["cron"] == "cold" and self._has("hold.cron"), "unowned cold cron")
            if self._has("hold.cron.confirmed"):
                self._confirmed("hold.cron", self.cap.after)
            else:
                raise gate.AdmissionUncertain("cold cron installation or reload unconfirmed")
        for role, original in self.p["restart_policies"].items():
            owned = self._has("hold.policy." + role)
            need(current["policies"][role] == (NO_RESTART if owned else original),
                 "unowned or unresolved policy change")
        for name, timer in current["timers"].items():
            for field, value in timer.items():
                need(value != self._has(f"hold.{field}.{name}"), "unowned or unresolved timer change")
        if not self._original_settings(current):
            self.require_restore_time()
        return current

    def withdraw(self, check_ingress, *, before_withdraw=None):
        """Caller proves original ingress restoration before every producer write."""
        def guard(*, reloading=False):
            self._check(active=True)
            self._before_term()
            self._snapshot(running=True, restoring_cron=reloading)
            check_ingress()
            self._check(active=True)
        guard()
        current = self.withdrawal_preflight()
        if before_withdraw is not None:
            before_withdraw()
        self._mark("withdraw")
        for role, original in self.p["restart_policies"].items():
            self._change_policy("withdraw", role, current["policies"][role], original, guard)
        for name, timer in current["timers"].items():
            for field in ("enabled", "active"):
                self._change_timer("withdraw", name, field, timer[field], True, guard)
        if current["cron"] != "original":
            self._cron("withdraw.cron", self.cap.after, self.p["original_cron"], self.original, guard,
                       reload_guard=lambda: guard(reloading=True))
        guard()
        self._restored(self._snapshot(running=True))
        self._mark("withdrawn")
        return self.query()
