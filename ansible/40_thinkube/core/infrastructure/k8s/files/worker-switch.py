#!/usr/bin/env python3
# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""Checks for disabling and enabling a worker node (30_disable_worker.yaml, 31_enable_worker.yaml).

  worker-switch.py <kubectl> check <node> [<must-stay.json>]
      Before a drain. Prints JSON with the pods of <node> that a drain moves, sorted into:
        pinned      no other node can run them (node selector, node affinity, or a local volume)
        unfit       another node could run them, but its free requests are not enough
        preempts    as unfit, but its priority lets the scheduler evict lower-priority pods of
                    another node to make room; those pods are listed in evicted
        unmanaged   no controller: a drain would refuse them, and nothing would recreate them
        pdb_blocked a PodDisruptionBudget allows 0 disruptions, so an eviction is refused
      <must-stay.json> is a list of regular expressions on namespace/name. Each must match a running
      pod, and no matching pod may be pinned, unfit, unmanaged or evicted; the result's must_stay
      lists the pods that pass, those that fail, and the expressions that match no pod. JuiceFS mount
      pods on <node> are left out: they leave with the pods that use them.
  worker-switch.py <kubectl> replace <namespace> <pod> <node> <wait>
      Deletes one pod of a ReplicaSet or StatefulSet. With <wait> true, waits until its controller has
      all its replicas Ready on nodes other than <node>, and exits 1 with the reason on a timeout. With
      false (a pod the check found will stay Pending), returns once the pod is deleted.
  worker-switch.py <kubectl> move-back <node> <owners.json> <must-stay.json>
      After an uncordon. Evicts, one at a time and through the eviction API, the pods of the
      controllers listed in <owners.json> (namespace/kind/name, as check gives them in owners) that
      run on another node and can run on <node>, so the scheduler can place them on <node> again.
      A pod that matches <must-stay.json> stays where it is. Prints JSON with the evicted pods, the
      evictions a PodDisruptionBudget refused, and the must-stay pods kept.
  worker-switch.py <kubectl> report <node> <pending.json>
      After an enable. Prints JSON with the pods of <pending.json> (a list of namespace/name) that
      are still Pending or not Ready, and the pods pinned to <node> that are not Ready. Pods of
      <pending.json> that no node of the cluster can run are listed apart, in no_node.

The fit is a first-fit of each pod's requests, highest priority first as the scheduler's queue takes
them, onto the free allocatable of the other nodes that are Ready, schedulable, and whose taints the
pod tolerates. It counts what the scheduler counts: requests, not use.
"""

import json
import re
import subprocess
import sys
import time

# Pods of the JuiceFS CSI driver that serve a mount on the node. The driver deletes them when the
# pods that use the mount leave the node.
JUICEFS_MOUNT_LABEL = ("app.kubernetes.io/name", "juicefs-mount")
REPLACE_TIMEOUT = 300
POLL = 5

SUFFIX = {
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50,
    "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15,
    "m": 10**-3,
}


def quantity(text):
    text = str(text)
    for suffix in sorted(SUFFIX, key=len, reverse=True):
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * SUFFIX[suffix]
    return float(text)


def kubectl(binary, *args):
    out = subprocess.run([binary, *args], check=True, capture_output=True, text=True)
    return json.loads(out.stdout) if "-o" in args else out.stdout


def items(binary, kind):
    return kubectl(binary, "get", kind, "-A", "-o", "json")["items"]


def name(obj):
    return f"{obj['metadata'].get('namespace', '')}/{obj['metadata']['name']}"


def owner_kind(pod):
    owners = pod["metadata"].get("ownerReferences") or []
    return owners[0]["kind"] if owners else None


def terminal(pod):
    return pod["status"].get("phase") in ("Succeeded", "Failed")


def is_daemon(pod):
    return owner_kind(pod) == "DaemonSet"


def is_mirror(pod):
    return "kubernetes.io/config.mirror" in (pod["metadata"].get("annotations") or {})


def is_juicefs_mount(pod):
    key, value = JUICEFS_MOUNT_LABEL
    return (pod["metadata"].get("labels") or {}).get(key) == value


def ready(pod):
    conditions = pod["status"].get("conditions") or []
    return any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)


def requests(pod):
    total = {}
    for container in pod["spec"]["containers"]:
        for res, value in ((container.get("resources") or {}).get("requests") or {}).items():
            total[res] = total.get(res, 0) + quantity(value)
    for container in pod["spec"].get("initContainers") or []:
        for res, value in ((container.get("resources") or {}).get("requests") or {}).items():
            total[res] = max(total.get(res, 0), quantity(value))
    return total


def expression_matches(expr, labels):
    key, op, values = expr["key"], expr["operator"], expr.get("values") or []
    if op == "In":
        return labels.get(key) in values
    if op == "NotIn":
        return labels.get(key) not in values
    if op == "Exists":
        return key in labels
    if op == "DoesNotExist":
        return key not in labels
    if op == "Gt":
        return key in labels and int(labels[key]) > int(values[0])
    if op == "Lt":
        return key in labels and int(labels[key]) < int(values[0])
    raise ValueError(f"unknown operator {op}")


def terms_match(terms, labels):
    """nodeSelectorTerms are ORed; the expressions of one term are ANDed."""
    return any(
        all(expression_matches(e, labels) for e in term.get("matchExpressions") or [])
        for term in terms
    )


def tolerates(pod, taint):
    for tol in pod["spec"].get("tolerations") or []:
        if tol.get("effect") and tol["effect"] != taint["effect"]:
            continue
        if tol.get("operator") == "Exists" and (not tol.get("key") or tol["key"] == taint["key"]):
            return True
        if tol.get("key") == taint["key"] and tol.get("value") == taint.get("value"):
            return True
    return False


def selector_matches(selector, labels):
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    return all(expression_matches(e, labels) for e in selector.get("matchExpressions") or [])


def pv_terms(pod, pvcs, pvs):
    """The node selector terms of the local volumes a pod mounts."""
    ns = pod["metadata"]["namespace"]
    terms = []
    for vol in pod["spec"].get("volumes") or []:
        claim = (vol.get("persistentVolumeClaim") or {}).get("claimName")
        if not claim:
            continue
        pv_name = pvcs.get(f"{ns}/{claim}")
        affinity = ((pvs.get(pv_name) or {}).get("spec", {}).get("nodeAffinity") or {}).get("required")
        if affinity:
            terms.append(affinity["nodeSelectorTerms"])
    return terms


def can_run_on(pod, node, pvcs, pvs):
    labels = node["metadata"].get("labels") or {}
    for key, value in (pod["spec"].get("nodeSelector") or {}).items():
        if labels.get(key) != value:
            return False
    required = (((pod["spec"].get("affinity") or {}).get("nodeAffinity") or {})
                .get("requiredDuringSchedulingIgnoredDuringExecution"))
    if required and not terms_match(required["nodeSelectorTerms"], labels):
        return False
    for terms in pv_terms(pod, pvcs, pvs):
        if not terms_match(terms, labels):
            return False
    for taint in node["spec"].get("taints") or []:
        if taint["effect"] in ("NoSchedule", "NoExecute") and not tolerates(pod, taint):
            return False
    return True


def priority(pod):
    return pod["spec"].get("priority") or 0


def preempt(pod, candidates, free, residents):
    """Lower-priority pods the scheduler would evict from one node to make room, or None."""
    need = requests(pod)
    for node in candidates:
        node_name = node["metadata"]["name"]
        room = dict(free[node_name])
        victims = []
        for victim in sorted(residents[node_name], key=priority):
            if priority(victim) >= priority(pod):
                break
            if all(room.get(res, 0) >= value for res, value in need.items()):
                break
            victims.append(victim)
            for res, value in requests(victim).items():
                room[res] = room.get(res, 0) + value
        if all(room.get(res, 0) >= value for res, value in need.items()):
            for res, value in need.items():
                room[res] -= value
            free[node_name] = room
            residents[node_name] = [p for p in residents[node_name] if p not in victims]
            return victims
    return None


def node_ready(node):
    return any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])


def summary(pod):
    req = requests(pod)
    return {
        "pod": name(pod),
        "priority": priority(pod),
        "cpu_m": round(req.get("cpu", 0) * 1000),
        "memory_mi": round(req.get("memory", 0) / 2**20),
    }


def must_stay(patterns, pods, result, target):
    lost = {p["pod"] for key in ("pinned", "unfit", "unmanaged", "evicted") for p in result[key]}
    placed, failed, missing = [], [], []
    for pattern in patterns:
        matches = [name(p) for p in pods
                   if not terminal(p) and re.fullmatch(pattern, name(p))
                   and not (is_juicefs_mount(p) and p["spec"].get("nodeName") == target)]
        if not matches:
            missing.append(pattern)
        for pod in matches:
            (failed if pod in lost else placed).append(pod)
    return {"placed": sorted(set(placed)), "failed": sorted(set(failed)), "missing": missing}


def check(binary, target, must_stay_file=None):
    nodes = items(binary, "nodes")
    pods = items(binary, "pods")
    pvcs = {name(c): c["spec"].get("volumeName") for c in items(binary, "pvc")}
    pvs = {v["metadata"]["name"]: v for v in items(binary, "pv")}
    pdbs = items(binary, "pdb")

    if not any(n["metadata"]["name"] == target for n in nodes):
        sys.exit(f"node {target} is not in the cluster")

    others = [n for n in nodes
              if n["metadata"]["name"] != target and node_ready(n) and not n["spec"].get("unschedulable")]
    free = {}
    residents = {}
    for node in others:
        alloc = {k: quantity(v) for k, v in node["status"]["allocatable"].items()}
        residents[node["metadata"]["name"]] = []
        for pod in pods:
            if pod["spec"].get("nodeName") == node["metadata"]["name"] and not terminal(pod):
                for res, value in requests(pod).items():
                    alloc[res] = alloc.get(res, 0) - value
                if not is_daemon(pod) and not is_mirror(pod):
                    residents[node["metadata"]["name"]].append(pod)
        free[node["metadata"]["name"]] = alloc

    moving = [p for p in pods
              if p["spec"].get("nodeName") == target and not terminal(p)
              and not is_daemon(p) and not is_mirror(p) and not is_juicefs_mount(p)]

    result = {"node": target, "moving": len(moving), "pinned": [], "unfit": [], "preempts": [],
              "evicted": [], "unmanaged": [], "pdb_blocked": [], "free_after": {},
              "owners": sorted({f"{p['metadata']['namespace']}/{p['metadata']['ownerReferences'][0]['kind']}/"
                                f"{p['metadata']['ownerReferences'][0]['name']}"
                                for p in moving if p["metadata"].get("ownerReferences")})}

    for pod in sorted(moving, key=lambda p: (-priority(p), -requests(p).get("cpu", 0))):
        if owner_kind(pod) is None:
            result["unmanaged"].append(summary(pod))
            continue
        candidates = [n for n in others if can_run_on(pod, n, pvcs, pvs)]
        if not candidates:
            result["pinned"].append(summary(pod))
            continue
        need = requests(pod)
        for node in candidates:
            room = free[node["metadata"]["name"]]
            if all(room.get(res, 0) >= value for res, value in need.items()):
                for res, value in need.items():
                    room[res] -= value
                break
        else:
            victims = preempt(pod, candidates, free, residents)
            if victims is None:
                result["unfit"].append(summary(pod))
            else:
                result["preempts"].append(summary(pod))
                result["evicted"].extend(summary(v) for v in victims)

    # An eviction is refused when its PDB allows no more disruptions. A pod that moves and becomes
    # Ready elsewhere gives its disruption back; a pod that stays Pending does not. So a PDB blocks
    # every pod when it allows 0 disruptions, and otherwise the Pending pods beyond what it allows.
    pending = {p["pod"] for key in ("pinned", "unfit") for p in result[key]}
    for pdb in pdbs:
        allowed = pdb["status"].get("disruptionsAllowed", 0)
        ns = pdb["metadata"]["namespace"]
        covered = [p for p in moving if p["metadata"]["namespace"] == ns and selector_matches(
            pdb["spec"].get("selector") or {}, p["metadata"].get("labels") or {})]
        if allowed == 0:
            blocked = covered
        else:
            blocked = [p for p in covered if name(p) in pending][allowed:]
        for pod in blocked:
            result["pdb_blocked"].append({"pod": name(pod), "pdb": name(pdb), "owner": owner_kind(pod),
                                          "stays_pending": name(pod) in pending})

    for node_name, room in free.items():
        result["free_after"][node_name] = {
            "cpu_m": round(room.get("cpu", 0) * 1000),
            "memory_mi": round(room.get("memory", 0) / 2**20),
        }
    if must_stay_file:
        with open(must_stay_file) as fh:
            result["must_stay"] = must_stay(json.load(fh), pods, result, target)
    print(json.dumps(result, indent=2))


def replace(binary, ns, pod_name, target, wait):
    pod = kubectl(binary, "get", "pod", "-n", ns, pod_name, "-o", "json")
    owners = pod["metadata"].get("ownerReferences") or []
    if not owners or owners[0]["kind"] not in ("ReplicaSet", "StatefulSet"):
        sys.exit(f"{ns}/{pod_name}: its controller is not a ReplicaSet or StatefulSet; not deleted")
    kind, owner = owners[0]["kind"], owners[0]["name"]
    controller = kubectl(binary, "get", kind.lower(), "-n", ns, owner, "-o", "json")
    replicas = controller["spec"].get("replicas", 1)
    match = ",".join(f"{k}={v}" for k, v in controller["spec"]["selector"]["matchLabels"].items())

    kubectl(binary, "delete", "pod", "-n", ns, pod_name, "--wait=true")
    if wait != "true":
        print(f"{ns}/{pod_name}: deleted; its replacement stays Pending until {target} is enabled")
        return
    deadline = time.time() + REPLACE_TIMEOUT
    while time.time() < deadline:
        found = kubectl(binary, "get", "pods", "-n", ns, "-l", match, "-o", "json")["items"]
        good = [p for p in found if ready(p) and p["spec"].get("nodeName") != target]
        if len(good) >= replicas:
            print(f"{ns}/{pod_name}: {kind} {owner} has {len(good)}/{replicas} Ready, none on {target}")
            return
        time.sleep(POLL)
    found = kubectl(binary, "get", "pods", "-n", ns, "-l", match, "-o", "json")["items"]
    states = ", ".join(f"{p['metadata']['name']} on {p['spec'].get('nodeName')} "
                       f"{p['status'].get('phase')} ready={ready(p)}" for p in found)
    sys.exit(f"{ns}/{pod_name}: no Ready replacement off {target} after {REPLACE_TIMEOUT}s: {states}")


def move_back(binary, target, owners_file, must_stay_file):
    """Evicts, one at a time, the pods of the recorded controllers that run on other nodes and can run
    on <target>, so the scheduler can place them on it again. Must-stay pods are left where they are.
    An eviction a PodDisruptionBudget refuses is reported and skipped."""
    with open(owners_file) as fh:
        owners = set(json.load(fh))
    with open(must_stay_file) as fh:
        patterns = json.load(fh)
    nodes = {n["metadata"]["name"]: n for n in items(binary, "nodes")}
    pvcs = {name(c): c["spec"].get("volumeName") for c in items(binary, "pvc")}
    pvs = {v["metadata"]["name"]: v for v in items(binary, "pv")}
    result = {"evicted": [], "refused": [], "kept": []}
    for pod in items(binary, "pods"):
        refs = pod["metadata"].get("ownerReferences") or []
        if terminal(pod) or not refs or not pod["spec"].get("nodeName"):
            continue
        if f"{pod['metadata']['namespace']}/{refs[0]['kind']}/{refs[0]['name']}" not in owners:
            continue
        if pod["spec"]["nodeName"] == target or not can_run_on(pod, nodes[target], pvcs, pvs):
            continue
        if any(re.fullmatch(p, name(pod)) for p in patterns):
            result["kept"].append(name(pod))
            continue
        body = json.dumps({"apiVersion": "policy/v1", "kind": "Eviction",
                           "metadata": {"name": pod["metadata"]["name"],
                                        "namespace": pod["metadata"]["namespace"]}})
        path = f"/api/v1/namespaces/{pod['metadata']['namespace']}/pods/{pod['metadata']['name']}/eviction"
        done = subprocess.run([binary, "create", "--raw", path, "-f", "-"], input=body,
                              capture_output=True, text=True)
        if done.returncode == 0:
            result["evicted"].append(name(pod))
        else:
            result["refused"].append({"pod": name(pod), "reason": done.stderr.strip()[-200:]})
    print(json.dumps(result, indent=2))


def report(binary, target, pending_file):
    with open(pending_file) as fh:
        wanted = set(json.load(fh))
    nodes = {n["metadata"]["name"]: n for n in items(binary, "nodes")}
    pods = items(binary, "pods")
    pvcs = {name(c): c["spec"].get("volumeName") for c in items(binary, "pvc")}
    pvs = {v["metadata"]["name"]: v for v in items(binary, "pv")}
    others = [n for k, n in nodes.items() if k != target]

    result = {"node": target, "not_ready": [], "pinned_not_ready": [], "no_node": []}
    for pod in pods:
        if terminal(pod) or is_daemon(pod) or is_mirror(pod) or is_juicefs_mount(pod):
            continue
        state = {"pod": name(pod), "phase": pod["status"].get("phase"),
                 "node": pod["spec"].get("nodeName"), "ready": ready(pod)}
        if name(pod) in wanted and not ready(pod):
            if any(can_run_on(pod, n, pvcs, pvs) for n in nodes.values()):
                result["not_ready"].append(state)
            else:
                result["no_node"].append(state)
        if (target in nodes and can_run_on(pod, nodes[target], pvcs, pvs)
                and not any(can_run_on(pod, n, pvcs, pvs) for n in others) and not ready(pod)):
            result["pinned_not_ready"].append(state)
    print(json.dumps(result, indent=2))


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    binary, mode, args = sys.argv[1], sys.argv[2], sys.argv[3:]
    if mode == "check" and len(args) in (1, 2):
        check(binary, *args)
    elif mode == "replace" and len(args) == 4:
        replace(binary, *args)
    elif mode == "move-back" and len(args) == 3:
        move_back(binary, *args)
    elif mode == "report" and len(args) == 2:
        report(binary, *args)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
