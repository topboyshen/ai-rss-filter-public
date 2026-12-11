"""Synthetic activation probes using the real launch, evidence and classification code."""
from copy import deepcopy
import json
import os
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import production_host_ingress_native as host
from scripts import verify_production_activation_native as native
from scripts import verify_miniflux_pause_native as common


@pytest.fixture
def private_evidence_mode():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def _container(harness, role):
    sender = role == "sender"
    memory, pids = (384 * 1024**2, 64) if role == "pg" else (common.MEMORY, common.PIDS)
    row = {
        "Id": ("c" if sender else "b") * 64, "Name": "/synthetic-owned-" + role,
        "Image": "sha256:" + ("b" if role == "fixture" else "c") * 64,
        "Created": "2026-10-30T00:00:00Z", "RestartCount": 0,
        "Config": {"Labels": {common.LABEL: harness.owner}},
        "State": {"Running": True, "Dead": False, "Restarting": False, "OOMKilled": False,
                  "Pid": 12346 if sender else 12345, "StartedAt": "2026-10-30T00:00:01Z"},
        "HostConfig": {"NetworkMode": harness.network, "PortBindings": {}, "Memory": memory,
                       "MemorySwap": memory, "PidsLimit": pids, "NanoCpus": 1_000_000_000,
                       "Privileged": False, "SecurityOpt": ["no-new-privileges"]},
    }
    if role != "pg":
        row["NetworkSettings"] = {"Networks": {harness.network: {
            "NetworkID": "e" * 64, "IPAddress": "172.20.0.3" if sender else "172.20.0.2"}}}
    return row


def _execute(rig, argv, args, kwargs):
    role = rig.role
    rig.probe_sequence = rig.harness.sequence
    outcome = rig.results.pop(0) if rig.results else (0 if role == "pg" else ("ready", "http200"))
    if outcome == "timeout":
        partial = b"partial-not-ready" if role == "pg" else b"partial-result"
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=partial)
    if isinstance(outcome, BaseException):
        raise outcome
    if role == "pg":
        if args[2:4] != ["/bin/sh", "-c"]:
            return subprocess.CompletedProcess(argv, outcome, "synthetic PostgreSQL status is nonempty\n", "")
        marker = {"schema": 1, "probe": "pg_isready", "nonce": args[-1], "returncode": outcome}
    else:
        if rig.probe not in args:
            reason = "connection refused" if role == "fixture" else "failure"
            return subprocess.CompletedProcess(argv, 1, "", "synthetic generic client " + reason)
        payload = json.loads(kwargs["input"])
        marker = {"schema": 1, "probe": role + "_healthcheck", "nonce": payload["nonce"],
                  "status": outcome[0], "reason": outcome[1]}
    raw = rig.marker_change(marker) if rig.marker_change else json.dumps(marker, separators=(",", ":")) + "\n"
    return subprocess.CompletedProcess(argv, rig.outer_rc, raw, "")


def readiness_rig(tmp_path, monkeypatch, role, harness_cls=native.ActivationHarness):
    harness = object.__new__(harness_cls)
    harness.output, harness.sequence, harness.started = tmp_path, 0, time.monotonic()
    harness.phase_deadline, harness.env = None, {}
    harness.password, harness.token = "unused-password", "unused-token"
    harness.auth = "unused-auth" if role == "pg" else "private-synthetic-auth"
    harness.owner, harness.prefix, harness.network = "a" * 32, "synthetic-owned", "synthetic-network"
    harness.names, harness.images, harness.created = {}, {}, []
    harness.private_host_context = SimpleNamespace(check=lambda **kwargs: None,
        plan={"deadline": time.monotonic() + 60, "active_deadline": time.monotonic() + 40},
        commands=SimpleNamespace(uncertain_mutation=False))
    roles = ("fixture", "sender") if role == "sender" else (role,)
    rows = {name: _container(harness, name) for name in roles}
    rig = SimpleNamespace(harness=harness, role=role, probe=getattr(native, role.upper() + "_READINESS_PROBE"),
                          rows=rows, calls=[], results=[], inspect_rows={name: [] for name in roles},
                          outer_rc=0, marker_change=None, probe_sequence=None)

    def run(argv, **kwargs):
        args = argv[len(common.DOCKER):]
        rig.calls.append((list(args), kwargs))
        if args[0] == "run":
            name = args[args.index("--name") + 1].rsplit("-", 1)[1]
            return subprocess.CompletedProcess(argv, 0, rows[name]["Id"] + "\n", "")
        if args[0] == "inspect":
            name = next(name for name, row in rows.items() if args[1] in (row["Id"], row["Name"].lstrip("/")))
            queue = rig.inspect_rows[name]
            row = queue.pop(0) if queue else rows[name]
            return subprocess.CompletedProcess(argv, 0, json.dumps([row]), "")
        assert args[0] == "exec", "synthetic transport refuses unexpected operations"
        return _execute(rig, argv, args, kwargs)

    monkeypatch.setattr(common.subprocess, "run", run)
    for name, row in rows.items():
        if name == "pg":
            returned = harness.launch("pg", row["Image"], memory=384 * 1024**2, pids=64)
            assert returned == row and harness.pg_launch_identity["Id"] == row["Id"]
        else:
            harness.launch(name, row["Image"])
    rig.calls.clear()
    return rig


def records(rig):
    return [json.loads(p.read_bytes()) for p in sorted(rig.harness.output.glob(rig.role.upper() + "_READINESS_*.json"))]


def changed_row(row, path, value):
    changed = deepcopy(row)
    if path in ("owner", "Config.Labels." + common.LABEL):
        changed["Config"]["Labels"][common.LABEL] = value
    else:
        target = changed
        parts = path.split(".")
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return changed


def malformed_marker(role, fault, marker):
    postgres = role == "pg"
    if fault == "nonce":
        marker["nonce"] = "0" * 64
    elif fault == "schema":
        marker["schema"] = True
    elif fault == "probe":
        marker["probe"] = {"pg": "pg_dump", "fixture": "sender_healthcheck", "sender": "other_endpoint"}[role]
    elif fault == "extra":
        if postgres:
            marker["unchecked"] = True
        else:
            marker["raw_error"] = "private-secret" if role == "fixture" else "private-auth-secret"
    elif fault == "missing":
        del marker["returncode" if postgres else "status"]
    elif fault == "not_json":
        return "accepting connections" if postgres else "connection refused"
    elif fault == "too_large":
        return json.dumps(marker) + " " * 512
    elif fault == "list":
        return json.dumps([marker])
    elif fault == "duplicate":
        return json.dumps(marker, separators=(",", ":")).replace('"schema":1,', '"schema":1,"schema":1,') + "\n"
    elif fault == "whitespace":
        return json.dumps(marker) + "\n"
    elif fault == "trailing":
        return json.dumps(marker, separators=(",", ":")) + "\ntrailing"
    else:
        raise AssertionError(fault)
    return json.dumps(marker) if postgres else json.dumps(marker, separators=(",", ":")) + "\n"


def damage_evidence(rig, monkeypatch, fault):
    actual_read = native.read_command_result

    def damage(path, sequence, expected):
        if sequence == (4 if rig.role == "pg" else rig.probe_sequence):
            receipt = path.with_suffix(".result.json")
            if fault == "raw":
                path.write_bytes(path.read_bytes() + b" ")
            elif fault == "same_length":
                before = path.stat()
                raw = path.read_bytes()
                old, new = {
                    "pg": (b"synthetic_pause", b"synthetic_false"),
                    "fixture": (b"fixture_healthcheck", b"fixture_healthfake!"),
                    "sender": (b"sender_healthcheck", b"sender_healthfake!"),
                }[rig.role]
                modified = raw.replace(old, new)
                assert modified != raw and len(modified) == len(raw)
                path.write_bytes(modified)
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            elif fault == "receipt":
                value = json.loads(receipt.read_bytes())
                value["returncode"] = 0 if rig.role == "pg" and value["returncode"] else 1
                receipt.write_text(json.dumps(value))
            else:
                assert fault == "receipt_missing"
                receipt.rename(receipt.with_suffix(".retained"))
        return actual_read(path, sequence, expected)

    monkeypatch.setattr(native, "read_command_result", damage)


def fail_sync_at(rig, monkeypatch, point):
    original_save, original_durable, original_sync = common.save, host.durable, os.fsync

    def fail_sync(fd):
        if point != "raw_sync" or stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("synthetic sync refused")
        return original_sync(fd)

    def save(path, value, **kwargs):
        target = path.name == "command-0004.json" if rig.role == "pg" else rig.probe in value.get("argv", [])
        if point == "raw_sync" and target:
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", fail_sync)
                return original_save(path, value, **kwargs)
        return original_save(path, value, **kwargs)

    def durable(path, value):
        seq = 4 if rig.role == "pg" else rig.probe_sequence
        receipt = seq is not None and path.name == f"command-{seq:04d}.result.json"
        readiness = path.name.startswith(rig.role.upper() + "_READINESS_")
        if (point == "receipt_sync" and receipt) or (point == "readiness_sync" and readiness):
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", fail_sync)
                return original_durable(path, value)
        return original_durable(path, value)

    monkeypatch.setattr(common, "save", save)
    monkeypatch.setattr(host, "durable", durable)


_HTTP_PROGRAM = r'''
import errno, io, json, socket, sys, urllib.error, urllib.request
payload = json.loads(sys.stdin.read())
case, nonce, source = payload['case'], payload['nonce'], payload['source']
fixture = payload['role'] == 'fixture'
seen = []
class Response:
 status = 200
 def __enter__(self): return self
 def __exit__(self, *args): pass
 def read(self, limit):
  if fixture:
   assert limit == 513
  else:
   assert limit <= 1048576
  if case == 'body_timeout': raise TimeoutError('PRIVATE_BODY_TIMEOUT')
  if fixture:
   return {'empty':b'', 'false':b'false', 'wrong':b'{"status":"other"}',
    'extra':b'{"status":"synthetic_fixture_ready","extra":1}', 'whitespace':b' {"status":"synthetic_fixture_ready"}',
    'duplicate':b'{"status":"other","status":"synthetic_fixture_ready"}',
    'oversize':b'x'*513,'invalid_utf8':b'\xff'}.get(case,b'{"status":"synthetic_fixture_ready"}')
  return {'empty': b'', 'false': b'false', 'null': b'null', 'zero': b'0',
          'empty_object': b'{}', 'empty_list': b'[]', 'empty_string': b'""', 'invalid_utf8': b'\xff',
          'truthy_json': b'{"ok":true}', 'false_string': b'"false"'}.get(case, b'PRIVATE_RESPONSE_BODY')
class Opener:
 def open(self, request, timeout):
  if fixture:
   assert request.full_url == 'http://172.20.0.2:8080/health' and not request.headers
  else:
   assert request.full_url == 'http://172.20.0.3:8080/healthcheck'
  assert request.get_method() == 'GET' and timeout == 12
  seen.append(1)
  if case == 'refused': raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, 'PRIVATE_ERROR'))
  if case == 'refused_oserror': raise urllib.error.URLError(OSError(errno.ECONNREFUSED, 'PRIVATE_ERROR'))
  if case == 'float_errno':
   error = OSError(errno.ECONNREFUSED, 'PRIVATE_ERROR'); error.errno = float(errno.ECONNREFUSED)
   raise urllib.error.URLError(error)
  if case == 'refused_text': raise urllib.error.URLError('Connection refused errno 111 PRIVATE_ERROR')
  if case == 'dns': raise urllib.error.URLError(socket.gaierror(-2, 'PRIVATE_ERROR'))
  if case == 'permission': raise urllib.error.URLError(PermissionError(errno.EACCES, 'PRIVATE_ERROR'))
  if case == 'permission_direct': raise PermissionError(errno.EACCES, 'PRIVATE_ERROR')
  if case == 'reset': raise urllib.error.URLError(ConnectionResetError(errno.ECONNRESET, 'PRIVATE_ERROR'))
  if case == 'timeout': raise urllib.error.URLError(TimeoutError('PRIVATE_ERROR'))
  if case == 'timeout_direct': raise TimeoutError('PRIVATE_ERROR')
  if case in ('503', '401', '302'):
   raise urllib.error.HTTPError(request.full_url, int(case), 'PRIVATE_ERROR', {}, io.BytesIO(b'PRIVATE_BODY'))
  return Response()
def opener(*handlers):
 assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
 assert any(isinstance(h, urllib.request.HTTPRedirectHandler) and h.redirect_request(None, None, None, None, None, None) is None for h in handlers)
 return Opener()
urllib.request.build_opener = opener
urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(AssertionError('uncontrolled transport'))
data = {'fixture_ip': '172.20.0.2'} if fixture else {'auth': 'PRIVATE_AUTH', 'sender_ip': '172.20.0.3'}
sys.stdin = io.StringIO(json.dumps({'nonce': nonce, **data}))
exec(compile(source, f"<fixed-{payload['role']}-probe>", 'exec'), {'__name__': '__main__'})
assert len(seen) == 1
'''


def check_http_probe(role, source, cases):
    """Execute the actual probe in isolation with only urllib's transport replaced."""
    for case, (status, reason) in cases.items():
        nonce = "d" * 64
        result = subprocess.run([sys.executable, "-I", "-B", "-c", _HTTP_PROGRAM],
            input=json.dumps({"case": case, "nonce": nonce, "source": source, "role": role}),
            capture_output=True, text=True, timeout=3, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        expected = {"schema": 1, "probe": role + "_healthcheck", "nonce": nonce, "status": status, "reason": reason}
        assert result.stdout == json.dumps(expected, separators=(",", ":")) + "\n"
        assert len(result.stdout.encode()) <= 512 and "PRIVATE" not in result.stdout
