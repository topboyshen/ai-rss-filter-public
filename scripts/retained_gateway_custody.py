"""Exact custody of one retained same-project gateway; no write authority.

Only immutable private plan/configuration evidence is loaded here. Live stop
and switch capabilities must still be supplied by the lifecycle caller.
"""
from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import json
from pathlib import Path
import re

KEY = "retained_gateway_custody"
KIND = "dedicated_same_project_gateway"
FILES = {"custody-gateway-plan.json": ("gateway_plan_path", "gateway_plan_sha256"),
         "custody-configuration-proof.json": ("old_configuration_proof_path", "old_configuration_proof_sha256")}
FIELDS = {"schema", "kind", "project", "service", "old_container_id", "old_gateway_identity",
          "old_topology_sha256", "gateway_plan_path", "gateway_plan_sha256",
          "old_configuration_proof_path", "old_configuration_proof_sha256", "ports"}
DEPENDENCIES = {"redis", "rsshub"}


def require(value):
    if not value:
        raise ValueError("retained gateway custody differs")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def parsed(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result)
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda _v: require(False))


def configuration_helper():
    # private_release_contract also runs as a standalone -I script. Never load
    # an ambient module in place of the source-bound sibling.
    path = Path(__file__).with_name("retained_gateway_configuration.py")
    spec = importlib.util.spec_from_file_location("reviewed_retained_gateway_configuration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def port_bindings(ports):
    require(isinstance(ports, list) and len(ports) == 2)
    result = []
    for port in ports:
        require(isinstance(port, dict) and set(port) == {"target", "host_ip", "published"}
                and port["target"] == "5000/tcp" and port["published"] == "5000")
        address = ipaddress.ip_address(port["host_ip"])
        require(address.version == 4 and (address.is_private or address.is_loopback)
                and not address.is_unspecified and not address.is_multicast
                and str(address) == port["host_ip"])
        result.append({"HostIp": str(address), "HostPort": "5000"})
    require(len({item["HostIp"] for item in result}) == 2)
    require(ports == sorted(ports, key=canonical))
    return sorted(result, key=lambda item: (item["HostIp"], item["HostPort"]))


def dependency_fingerprint(row):
    """Pin the unchanged process and all Docker execution inputs without retaining secrets."""
    from scripts.production_gateway_switch import gateway_identity
    return digest([gateway_identity(row), row["NetworkSettings"]["Networks"], row["NetworkSettings"]["Ports"]])


def _dependencies(value, topology, mapped, apps):
    if "retained_dependencies" not in value:
        return {}
    pins = value["retained_dependencies"]
    require(isinstance(pins, dict) and set(pins) == DEPENDENCIES
            and not DEPENDENCIES.intersection([*mapped, *apps, value["service"]]))
    ids = {}
    for name, pin in pins.items():
        require(isinstance(pin, str) and re.fullmatch(r"[0-9a-f]{64}", pin)
                and len(topology[name]) == 1)
        item = topology[name][0]
        require(re.fullmatch(r"[0-9a-f]{64}", item["id"])
                and re.fullmatch(r"sha256:[0-9a-f]{64}", item["image"])
                and item["networks"] == value["old_gateway_identity"]["networks"])
        if name == "redis":
            require(item["ports"] == [] and item["mounts"] == [
                {"type": "volume", "source": value["project"] + "_redis-data",
                 "target": "/data", "read_only": False}])
        else:
            ports = [dict(port, target="1200/tcp", published="1200") for port in value["ports"]]
            require(item["mounts"] == [] and item["ports"] == ports)
        ids[name] = item["id"]
    require(len(topology) == len({item["id"] for group in topology.values() for item in group}) == 5)
    return ids


def _verify_dependencies(info, review, records):
    from scripts.private_release_contract import runtime_topology
    for name, identifier in info["dependencies"].items():
        rows = [r for r in records if r["Id"] == identifier
                or r["Config"]["Labels"].get("com.docker.compose.service") == name]
        require(len(rows) == 1)
        row = rows[0]
        labels, state, host = row["Config"]["Labels"], row["State"], row["HostConfig"]
        published = {target: sorted(items, key=canonical) for target, items in row["NetworkSettings"]["Ports"].items() if items}
        require(row["Id"] == identifier and labels["com.docker.compose.service"] == name
                and runtime_topology(rows) == {name: review["existing_topology"][name]}
                and published == {k: sorted(v, key=canonical) for k, v in host["PortBindings"].items()}
                and labels["com.docker.compose.project"] == review["project"]
                and labels["com.docker.compose.project.working_dir"] == review["project_directory"]
                and state["Running"] is True and state["Status"] == "running"
                and not any(state.get(flag) for flag in ("Paused", "Restarting", "Dead", "OOMKilled"))
                and state["Health"]["Status"] == "healthy" and host["Privileged"] is False
                and not any(host.get(k) for k in ("CapAdd", "Devices", "PidMode", "VolumesFrom", "AutoRemove"))
                and host["IpcMode"] == "private"
                and [net["NetworkID"] for net in row["NetworkSettings"]["Networks"].values()]
                == [info["configuration"]["network_id"]]
                and dependency_fingerprint(row) == info["declaration"]["retained_dependencies"][name])


def load(review, manifest, apps, *, read_private):
    """Validate exact declaration and real private original bytes, or no variant."""
    if KEY not in review:
        return None
    value = review[KEY]
    require(isinstance(value, dict) and set(value) in (FIELDS, FIELDS | {"retained_dependencies"}) and type(value["schema"]) is int
            and value["schema"] == 1 and value["kind"] == KIND
            and value["project"] == review["project"]
            and isinstance(value["service"], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value["service"])
            and re.fullmatch(r"[0-9a-f]{64}", value["old_container_id"]))
    require(len(apps) == 2 and set(apps) == set(manifest["services"])
            and set(review["service_mapping"]) == set(apps)
            and value["service"] not in manifest["services"]
            and all(value["service"] not in names for names in review["service_mapping"].values()))
    mapped = [name for names in review["service_mapping"].values() for name in names]
    require(all(len(names) == 1 for names in review["service_mapping"].values())
            and len(set(mapped)) == 2)
    roles = [manifest["services"][name].get("environment", {}).get("AI_FILTER_ROLE") for name in apps]
    require(sorted(roles) == ["web", "worker"])
    topology = review["existing_topology"]
    dependencies = _dependencies(value, topology, mapped, apps)
    require(set(topology) == set(mapped) | {value["service"]} | set(dependencies)
            and all(len(topology[name]) == 1 for name in mapped))
    original = topology.get(value["service"])
    require(isinstance(original, list) and len(original) == 1 and original[0]["id"] == value["old_container_id"]
            and digest(original[0]) == value["old_topology_sha256"]
            and original[0]["ports"] == value["ports"])
    require(sum(item["id"] == value["old_container_id"] for records in topology.values() for item in records) == 1)
    bindings = port_bindings(value["ports"])
    require(all(not service.get("ports") for service in manifest["services"].values()))
    files, inputs = {}, {}
    for name, (path_key, sha_key) in FILES.items():
        require(isinstance(value[path_key], str) and re.fullmatch(r"[0-9a-f]{64}", value[sha_key]))
        raw, metadata = read_private(value[path_key])
        require(hashlib.sha256(raw).hexdigest() == value[sha_key])
        files[name], inputs[name] = raw, metadata
    require(value["gateway_plan_path"] != value["old_configuration_proof_path"])
    plan, proof = (parsed(files[name]) for name in FILES)
    from scripts.production_gateway_switch import PLAN_KEYS, file_identity, render_config, source_sha256, validate_worker_policy
    require(isinstance(plan, dict) and set(plan) in (PLAN_KEYS, PLAN_KEYS | {"worker_policy"})
            and type(plan["schema"]) is int and plan["schema"] == 1
            and plan["source_sha256"] == source_sha256()
            and re.fullmatch(r"[0-9a-f]{64}", plan["operation_id"])
            and type(plan["wait_seconds"]) is int and 1 <= plan["wait_seconds"] <= 30
            and type(plan["max_polls"]) is int and 1 <= plan["max_polls"] <= 16
            and isinstance(plan["window"], dict) and set(plan["window"]) == {"not_before", "expires_at"}
            and all(type(item) is int for item in plan["window"].values())
            and review["approved_at"] <= plan["window"]["not_before"]
            < plan["window"]["expires_at"] <= review["expires_at"]
            and plan["api_alias"] == next(name for name in apps
                if manifest["services"][name]["environment"]["AI_FILTER_ROLE"] == "web"))
    new_config, new_bytes = file_identity(plan["new_config"]["path"])
    worker_policy = validate_worker_policy(plan)
    require(new_config == plan["new_config"] and new_bytes == render_config(
        plan["operation_id"], plan["api_alias"], worker_policy=worker_policy))
    helper = configuration_helper()
    configuration = helper.validate(proof)
    source = configuration.get("bind_source")
    mounts = [{"type": "bind", "source": source, "target": "/etc/nginx/nginx.conf", "read_only": True}] if source else []
    require(original[0]["mounts"] == mounts)
    require(proof["kind"] == helper.KIND and configuration["container_identity"] == value["old_gateway_identity"]
            and configuration["container_identity"]["id"] == value["old_container_id"]
            and plan["old_gateway_id"] == value["old_container_id"]
            and plan["old_gateway_identity"] == value["old_gateway_identity"]
            and plan["old_config"] == proof and plan["source_sha"] == review["source_sha"]
            and plan["network_id"] == configuration["network_id"]
            and configuration["container_identity"]["networks"] == original[0]["networks"])
    require(original[0]["image"] == configuration["container_identity"]["image_id"])
    require(set(original[0]["networks"]) <= {item["name"] for item in manifest.get("networks", {}).values()})
    return {"declaration": value, "plan": plan, "proof": proof, "configuration": configuration, "dependencies": dependencies,
            "files": files, "inputs": inputs, "bindings": bindings, "sha256": digest(value)}


def verify_records(info, review, records):
    """Keep the whole old set; only this exact identity may change resource domain."""
    from scripts.production_gateway_switch import gateway_identity, validate_worker_policy
    value = info["declaration"]
    require(all(row["Config"]["Labels"].get("com.docker.compose.oneoff", "False").lower() != "true"
                for row in records))
    _verify_dependencies(info, review, records)
    rows = [row for row in records if row["Id"] == value["old_container_id"]]
    require(len(rows) == 1)
    row = rows[0]
    labels = row["Config"]["Labels"]
    require(labels.get("com.docker.compose.project") == review["project"]
            and labels.get("com.docker.compose.service") == value["service"]
            and labels.get("com.docker.compose.project.working_dir") == review["project_directory"]
            and labels.get("com.docker.compose.oneoff", "False").lower() != "true"
            and gateway_identity(row) == value["old_gateway_identity"])
    networks = row["NetworkSettings"]["Networks"]
    require(len(networks) == 1
            and next(iter(networks.values()))["NetworkID"] == info["configuration"]["network_id"])
    configuration_helper()._row(info["proof"], row)
    validate_worker_policy(info["plan"], old=row)
    return row


def verify_legacy(info, row, legacy, *, private_digest):
    from scripts.production_legacy_takeover import LegacyTakeover, container_identity
    require(type(legacy) is LegacyTakeover)
    route = legacy.plan["gateway"]
    require(route["container_id"] == info["declaration"]["old_container_id"]
            and route["private_contract_sha256"] == private_digest
            and route["gateway_plan_sha256"] == info["declaration"]["gateway_plan_sha256"]
            and route["original"] == info["proof"])
    stopped = legacy.check_stopped()
    observed = stopped["containers"]["gateway"]
    state = row["State"]
    require(observed["identity"] == container_identity(row) and observed["running"] is False
            and observed["status"] == "exited" and observed["exit_code"] in {0, 143}
            and observed["exit_code"] == state["ExitCode"]
            and observed["finished_at"] == state["FinishedAt"]
            and state["FinishedAt"] not in {"", "0001-01-01T00:00:00Z"}
            and not state["Running"] and state["Status"] == "exited"
            and not any(state.get(key) for key in ("Restarting", "Paused", "Dead", "OOMKilled"))
            and stopped["writer_lock_held"] is True)
    return stopped


def verify_gateway(info, gateway, session):
    from scripts.production_gateway_switch import GatewaySwitch
    require(type(gateway) is GatewaySwitch and gateway.session is session
            and gateway.plan == info["plan"] and gateway.plan_sha == digest(info["plan"]))


def verify_receipt(info, receipt):
    require(receipt["status"] == "gateway_switched" and receipt["durable"] is True
            and receipt["operation_id"] == info["plan"]["operation_id"]
            and receipt["plan_sha256"] == digest(info["plan"])
            and receipt["old_gateway_retained"] == info["declaration"]["old_container_id"]
            and receipt["old_config"] == info["proof"]
            and sorted((item["binding"] for item in receipt["http"]), key=canonical)
            == sorted(info["bindings"], key=canonical))
    return digest(receipt)
