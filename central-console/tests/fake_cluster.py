"""A file-backed stand-in for kubectl, for tests that run the real publish scripts.

install(bin_dir) writes two executables: `kubectl`, which keeps ConfigMaps as JSON
files under $FAKE_KUBE_STATE and records every call, and `python3`, which runs the
interpreter of the test run (the publish scripts call python3 and need PyYAML).
It implements only the calls scripts/central-sync.sh publish/status and the
console read-back make. Nothing here talks to a cluster.

`kubectl apply` behaves like the real client where it matters for the publish scripts: it
keeps the applied object in the last-applied annotation and fails above 262144 bytes.

Switches (files in the state directory):
  down        every call fails like an unreachable API server
`kubectl port-forward` just stays running, like a forward with nothing behind it.
  fail-apply  `kubectl apply` fails like a missing permission
"""
import json
import os
from pathlib import Path
import shutil
import stat
import sys

KUBECTL = r'''#!%(python)s
import json, os, sys
from pathlib import Path
import yaml

state = Path(os.environ["FAKE_KUBE_STATE"])
state.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
with open(state / "calls.log", "a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\n")
if (state / "down").exists():
    sys.stderr.write("Unable to connect to the server: dial tcp: lookup fixture.invalid: no such host\n")
    sys.exit(1)

VALUED = {"-n", "--namespace", "-o", "-f", "-l", "--type", "-p", "--kubeconfig"}
namespace, options, words, index = None, {}, [], 0
while index < len(args):
    arg = args[index]
    if arg in VALUED:
        value = args[index + 1]
        index += 2
        if arg in ("-n", "--namespace"):
            namespace = value
        else:
            options[arg] = value
        continue
    if arg.startswith("--namespace="):
        namespace = arg.split("=", 1)[1]
    elif arg.startswith("--"):
        key, _, value = arg.partition("=")
        options.setdefault(key, []).append(value)
    else:
        words.append(arg)
    index += 1


def path(name):
    return state / ("%%s__%%s.json" %% (namespace, name))


def load(name):
    return json.loads(path(name).read_text(encoding="utf-8")) if path(name).exists() else None


def save(document):
    document.setdefault("metadata", {})["namespace"] = namespace
    path(document["metadata"]["name"]).write_text(json.dumps(document), encoding="utf-8")


def missing(name):
    sys.stderr.write('Error from server (NotFound): configmaps "%%s" not found\n' %% name)
    sys.exit(1)


verb = words[0] if words else ""
if verb == "version":
    print(json.dumps({"serverVersion": {"major": "1", "minor": "33"}}))
elif verb == "create" and len(words) > 1 and words[1] == "configmap":
    document = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": words[2]}, "data": {}}
    for item in options.get("--from-file", []):
        key, separator, source = item.partition("=")
        if separator:
            document["data"][key] = Path(source).read_text(encoding="utf-8")
        else:
            for found in sorted(Path(key).iterdir()):
                document["data"][found.name] = found.read_text(encoding="utf-8")
    for item in options.get("--from-literal", []):
        key, _, value = item.partition("=")
        document["data"][key] = value
    if "--dry-run" in options:
        sys.stdout.write(yaml.safe_dump(document, allow_unicode=True))
    else:
        save(document)
elif verb == "create" and "-f" in options:
    source = sys.stdin.read() if options["-f"] == "-" else Path(options["-f"]).read_text(encoding="utf-8")
    for document in yaml.safe_load_all(source):
        if document:
            if path(document["metadata"]["name"]).exists():
                sys.stderr.write('Error from server (AlreadyExists): configmaps "%%s" already exists\n' %% document["metadata"]["name"])
                sys.exit(1)
            save(document)
            print("configmap/%%s created" %% document["metadata"]["name"])
elif verb == "replace":
    source = sys.stdin.read() if options["-f"] == "-" else Path(options["-f"]).read_text(encoding="utf-8")
    for document in yaml.safe_load_all(source):
        if document:
            load(document["metadata"]["name"]) or missing(document["metadata"]["name"])
            save(document)
            print("configmap/%%s replaced" %% document["metadata"]["name"])
elif verb == "apply":
    if (state / "fail-apply").exists():
        sys.stderr.write('Error from server (Forbidden): configmaps is forbidden: User "fixture" cannot patch resource\n')
        sys.exit(1)
    for document in yaml.safe_load_all(sys.stdin.read()):
        if document:
            # Like the real client: apply stores the whole object again in an annotation, and the
            # API server refuses annotations above 262144 bytes.
            applied = json.dumps(document, ensure_ascii=False)
            if len(applied.encode("utf-8")) > 262144:
                sys.stderr.write('The ConfigMap "%%s" is invalid: metadata.annotations: Too long: may not be more than 262144 bytes\n'
                                 %% document["metadata"]["name"])
                sys.exit(1)
            document.setdefault("metadata", {}).setdefault("annotations", {})[
                "kubectl.kubernetes.io/last-applied-configuration"] = applied
            save(document)
            print("configmap/%%s configured" %% document["metadata"]["name"])
elif verb == "label":
    document = yaml.safe_load(sys.stdin.read())
    labels = document.setdefault("metadata", {}).setdefault("labels", {})
    for item in words[1:]:
        key, _, value = item.partition("=")
        labels[key] = value
    sys.stdout.write(yaml.safe_dump(document, allow_unicode=True))
elif verb == "annotate":
    document = load(words[2]) or missing(words[2])
    notes = document.setdefault("metadata", {}).setdefault("annotations", {})
    for item in words[3:]:
        key, _, value = item.partition("=")
        notes[key] = value
    save(document)
elif verb == "patch" and len(words) == 3 and words[1] == "configmap" and options.get("--type") == "merge" and set(options) == {"--type", "-p"}:
    name = words[2]
    document = load(name) or missing(name)
    try:
        patch = json.loads(options["-p"])
    except ValueError:
        patch = None
    if not isinstance(patch, dict) or set(patch) != {"data"} or not isinstance(patch["data"], dict) or any(
            not isinstance(key, str) or (value is not None and not isinstance(value, str))
            for key, value in patch["data"].items()):
        sys.stderr.write("fake kubectl: unsupported configmap patch\n")
        sys.exit(64)
    data = document.setdefault("data", {})
    for key, value in patch["data"].items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    save(document)
    print("configmap/%%s patched" %% name)
elif verb == "get" and words[1] in ("configmap", "cm"):
    output = options.get("-o", "")
    if len(words) > 2:
        document = load(words[2]) or missing(words[2])
        if output == "json":
            print(json.dumps(document))
        elif output.startswith("jsonpath="):
            key = output.split("{.data.", 1)[1].split("}", 1)[0].replace("\\.", ".")
            sys.stdout.write((document.get("data") or {}).get(key, ""))
        else:
            print(words[2])
    else:
        key, _, value = options.get("-l", "").partition("=")
        for found in sorted(state.glob("%%s__*.json" %% namespace)):
            document = json.loads(found.read_text(encoding="utf-8"))
            if (document["metadata"].get("labels") or {}).get(key) == value:
                print(document["metadata"]["name"])
elif verb == "port-forward":
    import time
    time.sleep(600)
elif verb == "get" and words[1] == "deployments":
    print(json.dumps({"items": []}))
elif verb == "delete" and words[1] == "configmap":
    for name in words[2:]:
        if path(name).exists():
            path(name).unlink()
else:
    sys.stderr.write("fake kubectl: unsupported call %%s\n" %% " ".join(args))
    sys.exit(64)
'''


def install(bin_dir):
    """Create the fake kubectl and a python3 that has the test run's packages."""
    bin_dir = Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(KUBECTL % {"python": sys.executable}, encoding="utf-8")
    python = bin_dir / "python3"
    python.write_text('#!/bin/sh\nexec "%s" "$@"\n' % sys.executable, encoding="utf-8")
    for tool in (kubectl, python):
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def seed(state, namespace, engines, image="fixture/exporter:1"):
    """What the installer's deployment leaves behind: one params ConfigMap per engine."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    for engine in engines:
        document = {"apiVersion": "v1", "kind": "ConfigMap",
                    "metadata": {"name": "%s-exporter-params" % engine, "namespace": namespace},
                    "data": {"SYNC_VERSION": "initial", "IMAGE": image}}
        (state / ("%s__%s-exporter-params.json" % (namespace, engine))).write_text(json.dumps(document), encoding="utf-8")


def configmap(state, namespace, name):
    path = Path(state) / ("%s__%s.json" % (namespace, name))
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def calls(state):
    path = Path(state) / "calls.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def environment(bin_dir, state):
    """Refuse any OS that would resolve real kubectl instead of the fake executable."""
    path = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    for name in ("kubectl", "python3"):
        resolved = shutil.which(name, path=path)
        if resolved is None or Path(resolved).resolve() != (Path(bin_dir) / name).resolve():
            raise RuntimeError("fake %s executable is unavailable; refusing real CLI fallback" % name)
    return {"PATH": path, "FAKE_KUBE_STATE": str(state)}
