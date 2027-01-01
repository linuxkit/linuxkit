#!/usr/bin/env python3
"""Kernel CI orchestration. Generic OCI transport remains in the LinuxKit CLI."""

import argparse
import functools
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.parse

import plan
import recovery


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
INDEX = "application/vnd.oci.image.index.v1+json"
BUILD_IMAGE_LABEL = "org.mobyproject.linuxkit.kernel.buildimage"
REGISTRY = "localhost:5087"


def run(argv, *, capture=False, cwd=ROOT, input=None, timeout=None):
    result = subprocess.run([str(a) for a in argv], cwd=cwd, input=input, text=True,
                            stdout=subprocess.PIPE if capture else None,
                            check=True, timeout=timeout)
    return result.stdout if capture else None


def json_command(argv):
    return json.loads(run(argv, capture=True))


def lkt(cache, *argv, **kwargs):
    return run(["linuxkit", "--cache", cache, *argv], **kwargs)


def reg(*argv, **kwargs):
    # Apply HTTP only to the loopback staging registry, without changing the
    # user's regctl configuration or the transport for any external registry.
    return run(["regctl", "--host", "reg=" + REGISTRY + ",tls=disabled", *argv], **kwargs)


def digest_bytes(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest_file(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(block)
    return "sha256:" + hasher.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    plan.write_plan(value, str(path))


def native_platform():
    architecture = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
    if architecture is None:
        raise ValueError("kernel CI requires an amd64 or arm64 Linux host")
    return "linux/" + architecture


def producer():
    return {"repository": os.environ["GITHUB_REPOSITORY"],
            "workflow": os.environ["GITHUB_WORKFLOW_REF"],
            "run_id": os.environ["GITHUB_RUN_ID"],
            "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
            "revision": run(["git", "rev-parse", "HEAD"], capture=True).strip()}


def same_run(origin, current):
    # A rerun of failed jobs retains successful artifacts from earlier attempts.
    # They remain eligible only within this exact repository/workflow/run/SHA.
    return (all(origin.get(key) == current.get(key) for key in
                ("repository", "workflow", "run_id", "revision")) and
            0 < int(origin.get("attempt", 0)) <= int(current.get("attempt", 0)))


def load_plan(directory, check_run=True):
    directory = Path(directory)
    value, origin = read_json(directory / "plan.json"), read_json(directory / "run.json")
    if value.get("schema_version") != 1 or not value.get("outputs"):
        raise ValueError("invalid or empty kernel plan")
    if check_run and not same_run(origin, producer()):
        raise ValueError("kernel plan belongs to a different checkout or workflow attempt")
    ids = [p["id"] for p in value["outputs"]]
    if len(set(ids)) != len(ids) or any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", i) for i in ids):
        raise ValueError("invalid or duplicate output IDs")
    return value, origin


def matrix(value, kind):
    outputs = {p["id"]: p for p in value["outputs"]}
    result = []
    for item in value[kind + "_matrix"]["include"]:
        host = item["build_platform"]
        if host not in ("linux/amd64", "linux/arm64"):
            raise ValueError("unsupported build host")
        dependency = item["dependencies"][0] if item["dependencies"] else ""
        result.append({"id": item["id"], "binary_arch": host.split("/")[1],
                       "runner": "ubuntu-24.04-arm" if host == "linux/arm64" else "ubuntu-24.04",
                       "dependency_artifact": dependency if dependency and outputs[dependency]["status"] == "build" else "",
                       "dependency_recovered": dependency if dependency and outputs[dependency]["status"] == "recover" else ""})
    return {"include": result}


def refresh_plan(value):
    for kind, variants in (("kernel", ("kernel", "debug")), ("tool", ("bcc", "perf"))):
        rows = [p for p in value["outputs"] if p["status"] == "build" and p["variant"] in variants]
        value[kind + "_matrix"] = {"include": rows}
        value["has_" + kind + "_builds"] = bool(rows)
    value["has_builds"] = value["has_kernel_builds"] or value["has_tool_builds"]
    value["recovered"] = [p["id"] for p in value["outputs"] if p["status"] == "recover"]
    value["has_recovered"] = bool(value["recovered"])


@functools.lru_cache(maxsize=1024)
def committed_input(revision, path):
    entry = run(["git", "ls-tree", revision, "--", path], capture=True).strip()
    if not entry:
        raise recovery.Unavailable("current checkout lacks committed input " + path)
    mode, kind, sha = entry.split("\t", 1)[0].split()
    return {"mode": mode, "type": kind, "sha": sha}


def matching_recovery_rows(client, source, receipt, value, origin):
    old_origin = recovery.validate_producer(client, source, receipt)
    old = {p["id"]: p for p in receipt["plan"]["outputs"]}
    if len(old) != len(receipt["plan"]["outputs"]):
        raise recovery.Unavailable("producer plan has duplicate output IDs")
    images = {i["reference"]: i for i in receipt["images"] if i["candidate"]}
    matches = []
    for item in value["outputs"]:
        previous = old.get(item["id"], {})
        if item["status"] != "build" or item["reference"] not in images or \
                any(previous.get(key) != item.get(key) for key in recovery.IDENTITY):
            continue
        paths = recovery.input_paths(item)
        if any(client.tree_entry(revision, path) != committed_input(origin["revision"], path)
               for revision in {old_origin["revision"], source["run"]["head_sha"]} for path in paths):
            continue
        matches.append(item)
    return matches


def recover_outputs(value, origin, args):
    """Recover only matching, tested outputs from the PR merged by this commit."""
    report, restored = [], []
    branch = os.environ.get("GITHUB_REF", "").removeprefix("refs/heads/")
    if not any(p["status"] == "build" for p in value["outputs"]) or \
            os.environ.get("GITHUB_EVENT_NAME") != "push" or branch not in ("master", "main"):
        return restored, report
    client = recovery.GitHub(origin["repository"], os.environ.get("GH_TOKEN", ""),
                             os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    outputs = {p["id"]: p for p in value["outputs"]}
    with tempfile.TemporaryDirectory(prefix="kernel-pr-recovery-") as temporary:
        temporary = Path(temporary)
        for source in client.sources(origin["revision"], branch):
            run_id = str(source["run"]["id"])
            directory = temporary / run_id
            try:
                client.download(source["metadata"], directory / "metadata", metadata=True)
                metadata = read_json(directory / "metadata/receipt.json")
                matches = matching_recovery_rows(client, source, metadata, value, origin)
                if not matches or metadata.get("archive_digest") is None:
                    report.append({"run_id": run_id, "result": "no_matching_archived_inputs"})
                    continue
                client.download(source["archive"], directory / "candidate")
                if digest_file(directory / "metadata/receipt.json") != digest_file(directory / "candidate/receipt.json"):
                    raise recovery.Unavailable("metadata and candidate artifact receipts differ")
                receipt = load_candidates(directory / "candidate", check_run=False)
            except (ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                report.append({"run_id": run_id, "result": "rejected", "reason": str(error)})
                print("Skipping PR artifacts from run " + run_id + ": " + str(error))
                continue
            # Validate the complete source archive before importing or producing
            # any current-run worker receipt. GitHub/API transport errors above
            # propagate instead of silently authorizing expensive compilation.
            source_cache = directory / "cache"
            source_cache.mkdir()
            args.recovery_cache.mkdir(parents=True, exist_ok=True)
            lkt(source_cache, "cache", "import", directory / "candidate/images.tar")
            images = {i["reference"]: i for i in receipt["images"]}
            previous = {p["id"]: p for p in receipt["plan"]["outputs"]}
            restored_ids = []
            for item in sorted(matches, key=lambda p: (p["variant"] in ("bcc", "perf"), p["id"])):
                image = images[item["reference"]]
                entry = next(p for p in image["platforms"] if p["platform"] == item["platform"])
                if item["variant"] in ("bcc", "perf"):
                    parent = outputs[item["dependencies"][0]]
                    old_parent = previous.get(parent["id"])
                    if old_parent is None or parent["status"] == "build":
                        continue
                    parent_image = images[old_parent["reference"]]
                    parent_entry = next(p for p in parent_image["platforms"] if p["platform"] == parent["platform"])
                    if parent["manifest_digest"] != parent_entry["descriptor"]["digest"]:
                        report.append({"run_id": run_id, "id": item["id"], "result": "dependency_changed"})
                        continue
                destination = args.recovered / ("kernel-output-" + item["id"])
                destination.mkdir(parents=True, exist_ok=True)
                selected = ocidir(args.recovery_cache, item["id"])
                source_ref = ocidir(source_cache) + "@" + image["root_digest"]
                assemble_index([(source_ref, entry["descriptor"]["digest"])], selected)
                export_layout(selected, item["reference"], args.recovery_cache, destination / "image.tar")
                inspection = inspect_archive(destination / "image.tar")
                root, runtime = target(inspection, item["reference"], item["platform"])
                if len(root["platforms"]) != 1 or runtime["descriptor"] != entry["descriptor"]:
                    raise ValueError("recovery changed the source runtime descriptor")
                provenance = {"producer": receipt["producer"], "pull_request": source["pull"]["number"],
                              "head_sha": source["run"]["head_sha"], "artifact_id": source["archive"]["id"],
                              "artifact_digest": source["archive"]["digest"],
                              "source_root_digest": image["root_digest"],
                              "source_archive_digest": receipt["archive_digest"],
                              "builder": image["builders"].get(item["platform"])}
                item.update(status="recover", root_digest=root["descriptor"]["digest"],
                            manifest_digest=entry["descriptor"]["digest"], recovery=provenance)
                restored.append((item, destination))
                restored_ids.append(item["id"])
            if restored_ids:
                write_json(args.output / ("recovery-source-" + run_id + ".json"), receipt)
                report.append({"run_id": run_id, "result": "recovered", "outputs": restored_ids})
            if not any(p["status"] == "build" for p in value["outputs"]):
                break
    if not report:
        report.append({"result": "no_eligible_pr_artifacts"})
    return restored, report


def prepare(args):
    args.output.mkdir(parents=True, exist_ok=True)
    value = plan.plan(HERE, riscv_builder=args.riscv_builder)
    origin = producer()
    restored, report = recover_outputs(value, origin, args)
    refresh_plan(value)
    write_json(args.output / "plan.json", value)
    write_json(args.output / "run.json", origin)
    write_json(args.output / "recovery.json", report)
    for item, directory in restored:
        write_json(directory / "receipt.json", {
            "schema_version": 1, "producer": origin,
            "plan_digest": digest_file(args.output / "plan.json"), "output": item,
            "status": "recovered", "root_digest": item["root_digest"],
            "manifest_digest": item["manifest_digest"], "archive_digest": digest_file(directory / "image.tar")})
    outputs = {key: str(value[key]).lower() for key in ("has_builds", "has_kernel_builds", "has_tool_builds", "has_recovered")}
    outputs.update(kernel_matrix=json.dumps(matrix(value, "kernel"), separators=(",", ":")),
                   tool_matrix=json.dumps(matrix(value, "tool"), separators=(",", ":")))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as destination:
        for key, value in outputs.items():
            destination.write(key + "=" + value + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        value = read_json(args.output / "plan.json")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            summary.write("## Kernel build plan\n\n")
            summary.write(f"Reuse {len(value['reused'])} published outputs; recover {len(value['recovered'])} PR outputs; build "
                          f"{len(value['kernel_matrix']['include'])} kernels and "
                          f"{len(value['tool_matrix']['include'])} tools.\n\n")
            for item in value["outputs"]:
                if item["status"] == "build":
                    summary.write(f"- `{item['id']}` on `{item['build_platform']}`\n")
            for entry in report:
                summary.write("\n" + json.dumps(entry) + "\n")


def pinned(reference, digest):
    plan.check_digest(digest)
    return reference.split("@", 1)[0].rsplit(":", 1)[0] + "@" + digest


def ocidir(directory, tag="source"):
    return "ocidir://" + str(Path(directory).resolve()) + ":" + tag


def inspect_archive(path):
    return json_command(["linuxkit", "oci", "inspect", path])


def target(inspection, reference, wanted):
    images = [i for i in inspection["images"] if i["reference"] == reference]
    if len(images) != 1:
        raise ValueError("archive does not contain exactly one expected image: " + reference)
    matches = [p for p in images[0]["platforms"]
               if p["platform"]["os"] + "/" + p["platform"]["architecture"] == wanted]
    if len(matches) != 1:
        raise ValueError("archive lacks an unambiguous runtime platform: " + wanted)
    return images[0], matches[0]


def materialize(source, cache, tag="source"):
    cache.mkdir(parents=True, exist_ok=True)
    destination = ocidir(cache, tag)
    reg("image", "copy", "--force-recursive", source, destination)
    return destination


def export_layout(source, reference, cache, archive):
    # regctl's OCI layout tags are short names. LinuxKit normalizes those names
    # and supplies the canonical package name when exporting the standard tar.
    tag = source.rsplit(":", 1)[1]
    lkt(cache, "cache", "export", "--name", reference, "--outfile", archive, tag)


def checked_worker(directory, item, origin, plan_digest):
    receipt = read_json(directory / "receipt.json")
    archive = directory / "image.tar"
    if receipt.get("schema_version") != 1 or not same_run(receipt.get("producer", {}), origin) or \
            receipt.get("plan_digest") != plan_digest or receipt.get("output") != item:
        raise ValueError("worker artifact does not match this plan and producer: " + item["id"])
    if digest_file(archive) != receipt["archive_digest"]:
        raise ValueError("worker archive checksum mismatch: " + item["id"])
    inspection = inspect_archive(archive)
    if len(inspection["images"]) != 1:
        raise ValueError("worker archive contains unexpected images")
    image, runtime = target(inspection, item["reference"], item["platform"])
    if image["descriptor"]["digest"] != receipt["root_digest"] or \
            runtime["descriptor"]["digest"] != receipt["manifest_digest"]:
        raise ValueError("worker receipt differs from archive contents")
    return receipt, inspection


def recheck(item):
    values, _ = plan.build_arguments(item["argv"])
    query = ["linuxkit", "pkg", "plan", "."]
    for key in sorted(plan.SINGLE_FLAGS):
        if key in values:
            query.extend([key, values[key]])
    result = json.loads(run(query, capture=True, cwd=HERE))
    if result["schema_version"] != 1 or len(result["images"]) != 1:
        raise ValueError("invalid registry recheck")
    image = result["images"][0]
    if image["reference"] != item["reference"] or len(image["platforms"]) != 1:
        raise ValueError("registry recheck changed the requested output")
    entry = image["platforms"][0]
    if plan.platform_name(entry["platform"]) != item["platform"] or not isinstance(entry["exists"], bool):
        raise ValueError("registry recheck returned a different platform")
    return image, entry


def worker(args):
    value, _ = load_plan(args.plan_dir)
    origin = producer()
    item = next(p for p in value["outputs"] if p["id"] == args.id)
    if item["status"] != "build" or item["build_platform"] != native_platform():
        raise ValueError("worker is not assigned a missing output for this native host")
    args.output.mkdir(parents=True, exist_ok=True)
    args.cache.mkdir(parents=True, exist_ok=True)
    plan_digest = digest_file(args.plan_dir / "plan.json")
    image, availability = recheck(item)
    state = "reused_after_plan" if availability["exists"] else "built"
    if availability["exists"]:
        source = materialize(pinned(item["reference"], image["root_digest"]), args.cache)
        export_layout(source, item["reference"], args.cache, args.output / "image.tar")
    else:
        for dependency_id in item["dependencies"]:
            dependency = next(p for p in value["outputs"] if p["id"] == dependency_id)
            if dependency["status"] == "reuse":
                with tempfile.TemporaryDirectory(prefix="kernel-dependency-") as temporary:
                    cache = Path(temporary) / "cache"
                    source = materialize(pinned(dependency["reference"], dependency["root_digest"]), cache)
                    archive = Path(temporary) / "image.tar"
                    export_layout(source, dependency["reference"], cache, archive)
                    lkt(args.cache, "cache", "import", archive)
            else:
                checked_worker(args.input, dependency, origin, plan_digest)
                lkt(args.cache, "cache", "import", args.input / "image.tar")
        config = ROOT / ".github/kernel-buildkit.toml"
        # Create the builder before imposing its cgroup limit; no compilation is
        # performed by `du`. Standard public runners have four CPUs / 16 GiB.
        run(["linuxkit", "pkg", "builder", "du", "--platforms", item["platform"],
             "--builder-name", "kernel-ci", "--builder-config", config])
        run(["docker", "update", "--cpus", "4", "--memory", "12g", "--memory-swap", "12g", "kernel-ci"])
        argv = ["linuxkit", *item["argv"][1:], "--cache", str(args.cache.resolve()),
                "--builder-name", "kernel-ci", "--builder-config", str(config), "--progress", "plain"]
        run(argv, cwd=HERE)
        lkt(args.cache, "cache", "export", "--outfile", args.output / "image.tar", item["reference"])
    inspection = inspect_archive(args.output / "image.tar")
    root, runtime = target(inspection, item["reference"], item["platform"])
    if availability["exists"] and runtime["descriptor"]["digest"] != availability["manifest_digest"]:
        raise ValueError("reused output changed after its registry recheck")
    write_json(args.output / "receipt.json", {
        "schema_version": 1, "producer": origin, "plan_digest": plan_digest,
        "output": item, "status": state, "root_digest": root["descriptor"]["digest"],
        "manifest_digest": runtime["descriptor"]["digest"],
        "archive_digest": digest_file(args.output / "image.tar")})


@functools.lru_cache(maxsize=1024)
def raw_manifest(source):
    return json.loads(reg("manifest", "get", source, "--format", "raw-body", capture=True))


def descriptors(source, wanted, depth=0):
    """Keep the selected runtime and its attestation descriptor metadata intact."""
    if depth > 32:
        raise ValueError("excessively nested candidate index")
    root = raw_manifest(source)
    if "manifests" not in root:
        if reg("image", "digest", source, capture=True).strip() != wanted:
            raise ValueError("source is not the requested runtime manifest")
        raw = reg("manifest", "get", source, "--format", "raw-body", capture=True).encode()
        config = json.loads(reg("image", "inspect", source, "--format", "{{json .}}", capture=True))
        return [{"mediaType": root["mediaType"], "size": len(raw), "digest": wanted,
                 "platform": {k: config[k] for k in ("os", "architecture", "variant") if k in config}}]
    selected = []
    for desc in root["manifests"]:
        annotations = desc.get("annotations", {})
        if desc["digest"] == wanted or annotations.get("vnd.docker.reference.digest") == wanted:
            selected.append(desc)
        elif desc["mediaType"] in (INDEX, "application/vnd.docker.distribution.manifest.list.v2+json"):
            selected.extend(descriptors(source.split("@", 1)[0] + "@" + desc["digest"], wanted, depth + 1))
    return selected


def assemble_index(sources, destination):
    """CI selects planned descriptors; regctl copies blobs and stores the index."""
    selected = {}
    for source, wanted in sources:
        entries = descriptors(source, wanted)
        if not any(d["digest"] == wanted for d in entries):
            raise ValueError("source index lacks the planned runtime manifest")
        for desc in entries:
            if desc["digest"] in selected and selected[desc["digest"]] != desc:
                raise ValueError("conflicting descriptor metadata")
            selected[desc["digest"]] = desc
            # Keep a temporary root per child: regctl garbage-collects an OCI
            # directory on close, before the combined root has been written.
            child = destination.rsplit(":", 1)[0] + ":child-" + desc["digest"].split(":", 1)[1]
            reg("image", "copy", "--force-recursive", source.split("@", 1)[0] + "@" + desc["digest"],
                child)
    # Stable order, while preserving each complete original child descriptor.
    children = [selected[key] for key in sorted(selected)]
    body = json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": children}, separators=(",", ":"))
    reg("manifest", "put", destination, "--content-type", INDEX, input=body)


def image_metadata(source, rows, include_labels=True):
    result = []
    for item in rows:
        entries = descriptors(source, item["manifest_digest"])
        runtime = next(d for d in entries if d["digest"] == item["manifest_digest"])
        labels = {}
        if include_labels:
            config = json.loads(reg("image", "inspect", source.split("@", 1)[0] + "@" + runtime["digest"],
                                    "--format", "{{json .}}", capture=True))
            if config["os"] + "/" + config["architecture"] != item["platform"]:
                raise ValueError("runtime config differs from planned architecture")
            labels = config.get("config", {}).get("Labels", {})
        result.append({"platform": item["platform"], "descriptor": runtime,
                       "labels": labels})
    return result


def assemble(args):
    value, _ = load_plan(args.plan_dir)
    origin = producer()
    args.output.mkdir(parents=True, exist_ok=True)
    args.cache.mkdir(parents=True, exist_ok=True)
    plan_digest = digest_file(args.plan_dir / "plan.json")
    groups = {}
    for item in value["outputs"]:
        groups.setdefault(item["reference"], []).append(item)
    images, archives, sdk_digests = [], [], {}
    with tempfile.TemporaryDirectory(prefix="kernel-assembly-") as temporary:
        temporary = Path(temporary)
        for number, (reference, rows) in enumerate(sorted(groups.items())):
            changed = any(p["status"] != "reuse" for p in rows)
            source_rows = []
            sources = []
            for item in rows:
                if item["status"] == "reuse":
                    source = pinned(reference, item["root_digest"])
                    runtime_digest = item["manifest_digest"]
                else:
                    directory = args.inputs / ("kernel-output-" + item["id"])
                    receipt, _ = checked_worker(directory, item, origin, plan_digest)
                    source = ocidir(temporary / "parts", item["id"])
                    reg("image", "import", source, directory / "image.tar")
                    runtime_digest = receipt["manifest_digest"]
                source_rows.append(dict(item, manifest_digest=runtime_digest))
                sources.append((source, runtime_digest))
            if changed:
                source = ocidir(args.cache, "assembled-" + str(number))
                assemble_index(sources, source)
                archive = temporary / (str(number) + ".tar")
                export_layout(source, reference, args.cache, archive)
                inspection = inspect_archive(archive)
                actual = inspection["images"][0]
                if len(actual["platforms"]) != len(rows):
                    raise ValueError("assembled image has unexpected platform coverage")
                platforms = []
                for item in source_rows:
                    _, runtime = target(inspection, reference, item["platform"])
                    if runtime["descriptor"]["digest"] != item["manifest_digest"]:
                        raise ValueError("assembly changed a runtime manifest")
                    platforms.append({"platform": item["platform"], "descriptor": runtime["descriptor"],
                                      "labels": runtime.get("labels", {})})
                lkt(args.cache, "cache", "import", archive)
                archives.append(reference)
            else:
                digests = {p["root_digest"] for p in rows}
                if len(digests) != 1:
                    raise ValueError("registry plan observed inconsistent roots")
                source = pinned(reference, rows[0]["root_digest"])
                # The planner already validated all runtime configs. Extra
                # config reads are needed only to pin kernel module SDK labels.
                platforms = image_metadata(source, source_rows, include_labels=rows[0]["variant"] in ("kernel", "debug"))
            root_digest = reg("image", "digest", source, capture=True).strip()
            plan.check_digest(root_digest)
            builders = {}
            if rows[0]["variant"] in ("kernel", "debug"):
                for entry in platforms:
                    sdk = entry["labels"].get(BUILD_IMAGE_LABEL, "")
                    if not re.fullmatch(r"linuxkit/[a-z0-9._/-]+:[A-Za-z0-9_.-]+", sdk):
                        raise ValueError("kernel lacks a supported module-builder SDK label")
                    item = next(p for p in rows if p["platform"] == entry["platform"])
                    recovered_builder = item.get("recovery", {}).get("builder")
                    if recovered_builder:
                        if recovered_builder["reference"] != sdk or \
                                (sdk in sdk_digests and sdk_digests[sdk] != recovered_builder["root_digest"]):
                            raise ValueError("recovered kernel SDK differs from other candidate inputs")
                        sdk_digests[sdk] = recovered_builder["root_digest"]
                    elif sdk not in sdk_digests:
                        sdk_digests[sdk] = reg("image", "digest", sdk, capture=True).strip()
                    builders[entry["platform"]] = {"reference": sdk, "root_digest": plan.check_digest(sdk_digests[sdk])}
                if len({pinned(b["reference"], b["root_digest"]) for b in builders.values()}) != 1:
                    raise ValueError("kernel platforms disagree on module-builder SDK")
            images.append({"reference": reference, "root_digest": root_digest,
                           "version": rows[0]["version"], "series": rows[0]["series"],
                           "variant": rows[0]["variant"], "candidate": changed,
                           "platforms": platforms, "builders": builders})
    archive_digest = None
    if archives:
        lkt(args.cache, "cache", "export", "--outfile", args.output / "images.tar", *archives)
        archive_digest = digest_file(args.output / "images.tar")
    write_json(args.output / "receipt.json", {"schema_version": 1, "producer": origin,
               "plan": value, "plan_digest": plan_digest, "images": images,
               "archive_digest": archive_digest})


def load_candidates(directory, check_run=True):
    receipt = read_json(directory / "receipt.json")
    if receipt.get("schema_version") != 1 or (check_run and not same_run(receipt.get("producer", {}), producer())):
        raise ValueError("candidate artifacts belong to a different workflow attempt")
    expected = {}
    for item in receipt["plan"]["outputs"]:
        expected.setdefault(item["reference"], set()).add(item["platform"])
    images = receipt["images"]
    if len(images) != len(expected) or {i["reference"] for i in images} != set(expected):
        raise ValueError("candidate image catalog differs from plan")
    for image in images:
        plan.check_digest(image["root_digest"])
        if len(image["platforms"]) != len(expected[image["reference"]]) or \
                {p["platform"] for p in image["platforms"]} != expected[image["reference"]]:
            raise ValueError("candidate platform coverage differs from plan")
        if image.get("variant") in ("kernel", "debug"):
            if set(image["builders"]) != expected[image["reference"]]:
                raise ValueError("candidate module-builder coverage differs from plan")
            for entry in image["platforms"]:
                builder = image["builders"][entry["platform"]]
                if builder["reference"] != entry["labels"].get(BUILD_IMAGE_LABEL) or \
                        not re.fullmatch(r"linuxkit/[a-z0-9._/-]+:[A-Za-z0-9_.-]+", builder["reference"]):
                    raise ValueError("candidate module-builder differs from kernel label")
                plan.check_digest(builder["root_digest"])
    if receipt["archive_digest"] is not None:
        archive = directory / "images.tar"
        if digest_file(archive) != receipt["archive_digest"]:
            raise ValueError("candidate archive checksum mismatch")
        inspection = inspect_archive(archive)
        changed = {i["reference"]: i for i in images if i["candidate"]}
        if {i["reference"] for i in inspection["images"]} != set(changed):
            raise ValueError("candidate archive has unexpected image names")
        for image in inspection["images"]:
            expected_image = changed[image["reference"]]
            if image["descriptor"]["digest"] != expected_image["root_digest"]:
                raise ValueError("candidate receipt root differs from archive")
            for entry in expected_image["platforms"]:
                _, runtime = target(inspection, image["reference"], entry["platform"])
                if runtime["descriptor"]["digest"] != entry["descriptor"]["digest"]:
                    raise ValueError("candidate receipt platform differs from archive")
                if runtime.get("labels", {}) != entry["labels"]:
                    raise ValueError("candidate receipt labels differ from archive")
    elif any(i["candidate"] for i in images):
        raise ValueError("candidate archive is missing")
    return receipt


def rewrite_tests(directory, aliases, builders=None):
    # Redirect version aliases and exact current hash pins. Older historical
    # pins stay unchanged. The mirror transport fixture needs Hub URLs.
    builders = builders or {}
    pattern = re.compile(r"(?<![\w/])(?:docker.io/)?linuxkit/(?:kernel|kernel-bcc|kernel-perf):[\w.-]+")
    changed = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or not (".yml" in path.name or path.suffix == ".sh" or path.name.startswith("Dockerfile")) or "080_mirrors" in path.parts:
            continue
        before = path.read_text()
        matched = {m[0].removeprefix("docker.io/") for m in pattern.finditer(before)} & aliases.keys()
        sdks = {builders[key] for key in matched if key in builders}
        if path.name.startswith("Dockerfile") and len(sdks) > 1:
            raise ValueError("module fixture has ambiguous kernel SDK inputs: " + str(path))
        sdk = next(iter(sdks)) if sdks and path.name.startswith("Dockerfile") else None

        def replace(match):
            reference = match[0].removeprefix("docker.io/")
            if sdk and reference.startswith("linuxkit/kernel:") and reference.endswith("-builder"):
                return sdk
            return aliases.get(reference, match[0])

        after = pattern.sub(replace, before)
        if after != before:
            path.write_text(after)
            changed.append(str(path))
    return changed


def start_registry():
    container = run(["docker", "run", "--detach", "--rm", "--name", "linuxkit-kernel-ci-registry",
                     "--publish", "127.0.0.1:5087:5000", "registry:3"], capture=True).strip()
    for _ in range(30):
        try:
            with urllib.request.urlopen("http://localhost:5087/v2/", timeout=2) as response:
                if response.status == 200:
                    return container
        except OSError:
            time.sleep(1)
    run(["docker", "rm", "--force", container])
    raise ValueError("candidate registry failed to start")


def stage(args):
    receipt = load_candidates(args.artifacts)
    args.cache.mkdir(parents=True, exist_ok=True)
    if receipt["archive_digest"]:
        lkt(args.cache, "cache", "import", "--replace", args.artifacts / "images.tar")
    start_registry()
    aliases, builders, staged = {}, {}, []
    for number, image in enumerate(receipt["images"]):
        if image["variant"] not in args.variants.split(","):
            continue
        if image["candidate"]:
            source = ocidir(args.cache).split("@", 1)[0] + "@" + image["root_digest"]
        else:
            source = materialize(pinned(image["reference"], image["root_digest"]), args.cache, "ci-reuse-" + str(number))
        local = REGISTRY + "/linuxkit/" + image["reference"].split("/")[-1]
        reg("image", "copy", "--force-recursive", source, local)
        if reg("image", "digest", local, capture=True).strip() != image["root_digest"]:
            raise ValueError("staging changed the image digest")
        local = pinned(local, image["root_digest"])
        alias = image["reference"].split("/")[-1].split(":")[0] + ":" + image["version"]
        if image["variant"] == "debug":
            alias += "-dbg"
        names = ("linuxkit/" + alias, image["reference"].removeprefix("docker.io/"))
        for name in names:
            aliases[name] = local
            if image["builders"]:
                builder = image["builders"][native_platform()]
                builders[name] = pinned(builder["reference"], builder["root_digest"])
        staged.append(dict(image, local_reference=local))
    rewritten = rewrite_tests(args.test_root, aliases, builders)
    if getattr(args, "examples_root", None) is not None:
        rewritten.extend(rewrite_tests(args.examples_root, aliases, builders))
    write_json(args.artifacts / "staged.json", {"images": staged, "rewritten": rewritten})


def resolve_test(args):
    staged = read_json(args.artifacts / "staged.json")
    reference = args.reference.removeprefix("docker.io/")
    for image in staged["images"]:
        if image["variant"] not in ("kernel", "debug"):
            continue
        alias = "linuxkit/kernel:" + image["version"] + ("-dbg" if image["variant"] == "debug" else "")
        names = (image["reference"].removeprefix("docker.io/"), alias, image["local_reference"])
        if reference in names:
            sdk = image["builders"][native_platform()]
            # Keep testing the published builder alias for reused images. New
            # candidates cannot have that alias yet, so use their pinned SDK.
            builder = (pinned(sdk["reference"], sdk["root_digest"]) if image["candidate"] else
                       image["reference"].rsplit(":", 1)[0] + ":" + image["version"] + "-builder")
            print(json.dumps({"kernel": image["local_reference"], "builder": builder}))
            return
    print("null")


def test_active(args):
    staged = read_json(args.artifacts / "staged.json")
    module_fixture = ROOT / "test/cases/020_kernel/119_kmod_6.6.x"
    config_fixture = ROOT / "test/cases/020_kernel/022_config_6.12.x/test.yml"
    config_image = "kernel-ci-config:active"
    if any(image["variant"] == "kernel" for image in staged["images"]):
        # Historical fixtures pin published test images. Active kernels must use
        # this checkout's checker so fixes do not require publishing a PR image.
        run(["docker", "build", "--progress=plain", "--tag", config_image,
             ROOT / "test/pkg/kernel-config"])
    for image in staged["images"]:
        if image["variant"] not in ("kernel", "debug"):
            continue
        builder = image["builders"][native_platform()]
        sdk = pinned(builder["reference"], builder["root_digest"])
        identifier = image["series"] + "-" + image["variant"]
        directory = args.output / identifier
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copytree(module_fixture / "src", directory / "src", dirs_exist_ok=True)
        shutil.copyfile(module_fixture / "check.sh", directory / "check.sh")
        dockerfile = (module_fixture / "Dockerfile").read_text()
        dockerfile = re.sub(r"(?m)^FROM .* AS ksrc$", "FROM " + image["local_reference"] + " AS ksrc", dockerfile)
        dockerfile = re.sub(r"(?m)^FROM .* AS build$", "FROM " + sdk + " AS build", dockerfile)
        dockerfile = dockerfile.replace("COPY --from=ksrc /kernel-dev.tar /",
                                       "COPY --from=ksrc /kernel-dev.tar /\n"
                                       "COPY --from=ksrc /kernel-builder /kernel-builder\n"
                                       "RUN test \"$(cat /kernel-builder)\" = " + json.dumps(builder["reference"]))
        (directory / "Dockerfile").write_text(dockerfile)
        module_image = "kernel-ci-module:" + identifier
        run(["docker", "build", "--progress=plain", "--tag", module_image, directory])
        tests = [("module", (module_fixture / "test.yml").read_text().replace("image: kmod-test", "image: " + module_image),
                  "Kernel module test suite PASSED")]
        if image["variant"] == "kernel":
            config_yaml, count = re.subn(
                r"(?m)^(\s+image: )(?:docker.io/)?linuxkit/test-kernel-config:[^\s]+",
                lambda match: match[1] + config_image, config_fixture.read_text())
            if count != 1:
                raise ValueError("active config fixture must reference exactly one test-kernel-config image")
            tests.append(("config", config_yaml, "Kernel config test suite PASSED"))
        for name, yaml, expected in tests:
            yaml = re.sub(r"(?m)^(  image: )[^\s]+", lambda m: m[1] + image["local_reference"], yaml)
            definition = directory / (name + ".yml")
            definition.write_text(yaml)
            vm = directory / name
            lkt(args.cache, "build", "--docker", "--format", "kernel+initrd", "--name", vm, definition)
            try:
                # GNU timeout terminates the command's process group, including
                # QEMU, rather than leaving a VM behind after killing the CLI.
                output = run(["timeout", "--kill-after=10s", "300s", "linuxkit", "run", "qemu",
                              "--mem", "1024", "--cpus", "2", vm], capture=True)
            except subprocess.CalledProcessError as error:
                output = error.stdout or ""
                (directory / (name + ".log")).write_text(output)
                print(output)
                raise
            (directory / (name + ".log")).write_text(output)
            print(output)
            if expected not in output:
                raise ValueError("active kernel test failed: " + identifier + "/" + name)


def verify_publication(receipt):
    """Derive allowed references from the merged checkout, never from receipts."""
    expected = {}
    for recipe in plan.recipes(HERE, "make", (), "linuxkit"):
        query = ["linuxkit", "pkg", "show-tag", ".", "--canonical"]
        for flag in sorted(plan.SINGLE_FLAGS - {"--platforms"}):
            if flag in recipe["options"]:
                query.extend([flag, recipe["options"][flag]])
        reference = run(query, capture=True, cwd=HERE).strip()
        if not reference.startswith("docker.io/linuxkit/") or "-dirty" in reference:
            raise ValueError("publication requires clean official kernel references")
        expected[reference] = {"version": recipe["version"], "series": recipe["series"],
                               "variant": recipe["variant"],
                               "platforms": set(recipe["options"]["--platforms"].split(","))}
    if len(receipt["images"]) != len(expected):
        raise ValueError("publication catalog differs from merged inputs")
    for image in receipt["images"]:
        wanted = expected.get(image["reference"])
        if wanted is None or any(image[k] != wanted[k] for k in ("version", "series", "variant")) or \
                {p["platform"] for p in image["platforms"]} != wanted["platforms"]:
            raise ValueError("publication destination or inputs differ from merged checkout")
        if image["variant"] == "kernel" and len({pinned(b["reference"], b["root_digest"])
                                                 for b in image["builders"].values()}) != 1:
            raise ValueError("kernel platforms disagree on module-builder SDK")


def check_latest_revision(revision):
    branch = os.environ["KERNEL_UPSTREAM_BRANCH"]
    if branch not in ("master", "main"):
        raise ValueError("kernel publication requires a trusted branch")
    url = (os.environ.get("GITHUB_API_URL", "https://api.github.com") + "/repos/" +
           os.environ["GITHUB_REPOSITORY"] + "/commits/" + urllib.parse.quote(branch, safe=""))
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                                  "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        current = json.load(response)
    if current["sha"] != revision:
        raise ValueError("a newer revision superseded this kernel publication")


def publish(args):
    receipt = load_candidates(args.artifacts, check_run=False)
    expected_producer = receipt["producer"]
    if expected_producer["repository"] != os.environ["GITHUB_REPOSITORY"] or \
            expected_producer["revision"] != run(["git", "rev-parse", "HEAD"], capture=True).strip() or \
            expected_producer["run_id"] != os.environ["KERNEL_UPSTREAM_RUN_ID"] or \
            not 0 < int(expected_producer["attempt"]) <= int(os.environ["KERNEL_UPSTREAM_RUN_ATTEMPT"]) or \
            expected_producer["workflow"] != os.environ["GITHUB_REPOSITORY"] + "/.github/workflows/ci.yml@refs/heads/" + os.environ["KERNEL_UPSTREAM_BRANCH"]:
        raise ValueError("publication artifacts do not belong to the successful upstream run")
    verify_publication(receipt)
    check_latest_revision(expected_producer["revision"])
    args.cache.mkdir(parents=True, exist_ok=True)
    if receipt["archive_digest"]:
        lkt(args.cache, "cache", "import", args.artifacts / "images.tar")
    # Publish complete tested indexes first. Never run a build, including on a
    # cache miss. Purely reused groups already exist at their pinned digest.
    for image in receipt["images"]:
        if image["candidate"]:
            run(["linuxkit", "--registry-http2=false", "--cache", args.cache, "cache", "push", "--override",
                 "--timeout", "2h", "--progress", "plain", image["reference"]])
            if reg("image", "digest", image["reference"], capture=True).strip() != image["root_digest"]:
                raise ValueError("published kernel digest differs from tested output")
    for image in receipt["images"]:
        check_latest_revision(expected_producer["revision"])
        alias = image["reference"].rsplit(":", 1)[0] + ":" + image["version"]
        if image["variant"] == "debug":
            alias += "-dbg"
        reg("image", "copy", pinned(image["reference"], image["root_digest"]), alias)
        if reg("image", "digest", alias, capture=True).strip() != image["root_digest"]:
            raise ValueError("published version alias differs from tested output")
    for image in receipt["images"]:
        if image["variant"] == "kernel":
            check_latest_revision(expected_producer["revision"])
            builders = {pinned(b["reference"], b["root_digest"]) for b in image["builders"].values()}
            if len(builders) != 1:
                raise ValueError("kernel platforms disagree on module-builder SDK")
            alias = image["reference"].rsplit(":", 1)[0] + ":" + image["version"] + "-builder"
            sdk = builders.pop()
            reg("image", "copy", sdk, alias)
            if reg("image", "digest", alias, capture=True).strip() != sdk.split("@", 1)[1]:
                raise ValueError("published builder alias differs from tested SDK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("plan")
    prepare_parser.add_argument("--output", type=Path, required=True)
    prepare_parser.add_argument("--riscv-builder", choices=("amd64", "arm64"), default="amd64")
    prepare_parser.add_argument("--recovered", type=Path, default=Path("kernel-recovered"))
    prepare_parser.add_argument("--recovery-cache", type=Path, default=Path("kernel-recovery-cache"))
    worker_parser = commands.add_parser("worker")
    worker_parser.add_argument("--plan-dir", type=Path, required=True)
    worker_parser.add_argument("--id", required=True)
    worker_parser.add_argument("--input", type=Path, default=Path("kernel-input"))
    worker_parser.add_argument("--output", type=Path, required=True)
    worker_parser.add_argument("--cache", type=Path, required=True)
    assemble_parser = commands.add_parser("assemble")
    assemble_parser.add_argument("--plan-dir", type=Path, required=True)
    assemble_parser.add_argument("--inputs", type=Path, required=True)
    assemble_parser.add_argument("--output", type=Path, required=True)
    assemble_parser.add_argument("--cache", type=Path, required=True)
    stage_parser = commands.add_parser("stage")
    stage_parser.add_argument("--artifacts", type=Path, required=True)
    stage_parser.add_argument("--cache", type=Path, required=True)
    stage_parser.add_argument("--test-root", type=Path, default=ROOT / "test")
    stage_parser.add_argument("--examples-root", type=Path, default=ROOT / "examples")
    stage_parser.add_argument("--variants", default="kernel")
    active_parser = commands.add_parser("test-active")
    active_parser.add_argument("--artifacts", type=Path, required=True)
    active_parser.add_argument("--cache", type=Path, required=True)
    active_parser.add_argument("--output", type=Path, required=True)
    resolve_parser = commands.add_parser("resolve-test")
    resolve_parser.add_argument("--artifacts", type=Path, required=True)
    resolve_parser.add_argument("--reference", required=True)
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--artifacts", type=Path, required=True)
    publish_parser.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()
    try:
        {"plan": prepare, "worker": worker, "assemble": assemble, "stage": stage,
         "test-active": test_active, "resolve-test": resolve_test, "publish": publish}[args.command](args)
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as error:
        print("kernel CI: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
