#!/usr/bin/env python3
"""Tiny real OCI/BuildKit integration fixture; never compiles a kernel."""

import gzip
import argparse
import copy
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import subprocess
from unittest.mock import patch
import zipfile

import ci


IMAGE = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
REFERENCE = "docker.io/linuxkit/kernel:9.1.3-fixture"


def fixture_archive(path, architecture):
    blobs = {}

    def blob(value, media_type):
        data = value if isinstance(value, bytes) else json.dumps(value, separators=(",", ":")).encode()
        digest = ci.digest_bytes(data)
        blobs["blobs/sha256/" + digest.split(":")[1]] = data
        return {"digest": digest, "size": len(data), "mediaType": media_type}

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        marker = ("candidate-" + architecture + "\n").encode()
        header = tarfile.TarInfo("marker")
        header.size, header.mode = len(marker), 0o644
        archive.addfile(header, io.BytesIO(marker))
    layer = blob(gzip.compress(stream.getvalue(), mtime=0), LAYER)
    config = {"os": "linux", "architecture": architecture,
              "config": {"Labels": {ci.BUILD_IMAGE_LABEL: "linuxkit/gcc:fixture"}},
              "rootfs": {"type": "layers", "diff_ids": [ci.digest_bytes(stream.getvalue())]}}
    runtime = blob({"schemaVersion": 2, "mediaType": IMAGE,
                    "config": blob(config, CONFIG), "layers": [layer]}, IMAGE)
    runtime["platform"] = {"os": "linux", "architecture": architecture}
    runtime["annotations"] = {"example.com/preserve": architecture}
    att_config = dict(config, os="unknown", architecture="unknown")
    attestation = blob({"schemaVersion": 2, "mediaType": IMAGE,
                        "config": blob(att_config, CONFIG), "layers": [layer]}, IMAGE)
    attestation["platform"] = {"os": "unknown", "architecture": "unknown"}
    attestation["annotations"] = {"vnd.docker.reference.type": "attestation-manifest",
                                  "vnd.docker.reference.digest": runtime["digest"]}
    root = blob({"schemaVersion": 2, "mediaType": ci.INDEX,
                 "manifests": [runtime, attestation]}, ci.INDEX)
    root["annotations"] = {"org.opencontainers.image.ref.name": REFERENCE}
    files = {"oci-layout": json.dumps({"imageLayoutVersion": "1.0.0"}).encode(),
             "index.json": json.dumps({"schemaVersion": 2, "mediaType": ci.INDEX, "manifests": [root]}).encode(), **blobs}
    with tarfile.open(path, "w") as archive:
        for name, data in sorted(files.items()):
            header = tarfile.TarInfo(name)
            header.size, header.mode = len(data), 0o644
            archive.addfile(header, io.BytesIO(data))
    return root, runtime, attestation


def recover_fixture(root, candidates, value, origin):
    """Use real ZIP/OCI transport; substitute only GitHub metadata and Git trees."""
    from test_recovery import HEAD, MERGE, PR_ORIGIN, TREE, source_record

    receipt = ci.read_json(candidates / "receipt.json")
    receipt["producer"] = dict(PR_ORIGIN, repository=origin["repository"],
                               workflow=origin["repository"] + "/.github/workflows/ci.yml@refs/pull/42/merge")
    metadata = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
    source = source_record(value)
    archives = {}
    for artifact, files in ((source["metadata"], {"receipt.json": metadata}),
                            (source["archive"], {"receipt.json": metadata,
                                                   "images.tar": (candidates / "images.tar").read_bytes()})):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        archives[artifact["id"]] = stream.getvalue()
        artifact.update(digest=ci.digest_bytes(stream.getvalue()), size_in_bytes=len(stream.getvalue()))
    client = ci.recovery.GitHub(origin["repository"], "fixture-token")
    client.sources = lambda revision, branch: [source]
    client.commit = lambda revision: {"parents": [{"sha": origin["revision"]}, {"sha": HEAD}]}
    client.tree_entry = lambda revision, path: TREE
    client.open = lambda path: io.BytesIO(archives[int(path.split("/")[-2])])
    current = dict(origin, workflow=origin["repository"] + "/.github/workflows/ci.yml@refs/heads/master", run_id="456")
    args = argparse.Namespace(output=root / "recovered-plan", recovered=root / "recovered-workers",
                              recovery_cache=root / "recovery-cache", riscv_builder="amd64")
    environment = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master", "GH_TOKEN": "fixture-token",
                   "GITHUB_OUTPUT": str(root / "recovery-outputs"), "GITHUB_STEP_SUMMARY": str(root / "recovery-summary")}
    with patch.dict(os.environ, environment), patch.object(ci, "producer", return_value=current), \
            patch.object(ci.recovery, "GitHub", return_value=client), \
            patch.object(ci, "committed_input", return_value=TREE), \
            patch.object(ci.plan, "plan", return_value=copy.deepcopy(value)):
        ci.prepare(args)
        recovered = ci.read_json(args.output / "plan.json")
        assert recovered["has_recovered"] and not recovered["has_builds"]
        assert all(p["recovery"]["producer"]["revision"] == MERGE for p in recovered["outputs"])
        ci.assemble(argparse.Namespace(plan_dir=args.output, inputs=args.recovered,
                                      output=root / "recovered-candidates", cache=root / "recovered-assembled"))
        result = ci.load_candidates(root / "recovered-candidates")
    # Recovering every platform must reproduce the exact tested PR index, not
    # merely equivalent filesystems. Runtime and attestation blobs stay intact.
    assert result["images"][0]["root_digest"] == receipt["images"][0]["root_digest"]
    assert result["images"][0]["platforms"] == receipt["images"][0]["platforms"]


def main():
    for binary in ("linuxkit", "regctl", "docker"):
        if shutil.which(binary) is None:
            raise SystemExit("fixture requires " + binary)
    # Allow the same fixture to be run manually outside GitHub Actions.
    for key, value in {"GITHUB_REPOSITORY": "linuxkit/linuxkit", "GITHUB_WORKFLOW_REF": "local/fixture",
                       "GITHUB_RUN_ID": "local", "GITHUB_RUN_ATTEMPT": "1"}.items():
        os.environ.setdefault(key, value)
    with tempfile.TemporaryDirectory(prefix="kernel-ci-integration-") as temporary:
        root = Path(temporary)
        plan_dir = root / "plan"
        plan_dir.mkdir()
        origin = ci.producer()
        outputs, originals = [], {}
        for arch in ("amd64", "arm64"):
            item = {"id": "9.1.x-kernel-" + arch, "series": "9.1.x", "version": "9.1.3", "variant": "kernel",
                    "platform": "linux/" + arch, "build_platform": "linux/" + arch,
                    "reference": REFERENCE, "status": "build", "input_hash": "fixture", "dependencies": [],
                    "cwd": "kernel", "argv": ["linuxkit", "pkg", "build", ".", "--platforms", "linux/" + arch,
                                             "--build-yml", "common/build-kernel.yml", "--hash", "fixture",
                                             "--tag", "9.1.3-{{.Hash}}"]}
            outputs.append(item)
        value = {"schema_version": 1, "outputs": outputs, "reused": [], "has_builds": True,
                 "has_kernel_builds": True, "has_tool_builds": False,
                 "kernel_matrix": {"include": outputs}, "tool_matrix": {"include": []}}
        ci.write_json(plan_dir / "plan.json", value)
        ci.write_json(plan_dir / "run.json", origin)
        for item in outputs:
            directory = root / "workers" / ("kernel-output-" + item["id"])
            directory.mkdir(parents=True)
            descriptor, runtime, attestation = fixture_archive(directory / "image.tar", item["platform"].split("/")[1])
            originals[runtime["digest"]] = runtime
            originals[attestation["digest"]] = attestation
            ci.write_json(directory / "receipt.json", {"schema_version": 1, "producer": origin,
                          "plan_digest": ci.digest_file(plan_dir / "plan.json"), "output": item,
                          "root_digest": descriptor["digest"], "manifest_digest": runtime["digest"],
                          "archive_digest": ci.digest_file(directory / "image.tar")})
        # Only the synthetic compiler label lookup is substituted. All archive
        # inspection, blob transport, assembly and validation use the real CLIs.
        original_reg = ci.reg

        def registry(*args, **kwargs):
            if args == ("image", "digest", "linuxkit/gcc:fixture"):
                return "sha256:" + "f" * 64 + "\n"
            return original_reg(*args, **kwargs)

        candidates = root / "candidates"
        with patch.object(ci, "reg", side_effect=registry):
            ci.assemble(argparse.Namespace(plan_dir=plan_dir, inputs=root / "workers",
                                          output=candidates, cache=root / "assembled"))
        receipt = ci.load_candidates(candidates)
        merged = receipt["images"][0]
        source = ci.ocidir(root / "assembled") + "@" + merged["root_digest"]
        manifest = ci.raw_manifest(source)
        assert {d["digest"]: d for d in manifest["manifests"]} == originals
        assert {p["platform"] for p in merged["platforms"]} == {"linux/amd64", "linux/arm64"}
        recover_fixture(root, candidates, value, origin)

        # Exercise the job-local registry path used by Docker module builds and
        # redirected runtime fixtures. Remove only containers created here.
        containers = []
        start = ci.start_registry

        def start_fixture_registry():
            container = start()
            containers.append(container)
            return container

        test_root = root / "tests"
        test_root.mkdir()
        (test_root / "test.yml").write_text("kernel:\n  image: linuxkit/kernel:9.1.3\n")
        docker_image = "linuxkit-kernel-ci-fixture:" + root.name
        try:
            with patch.object(ci, "start_registry", side_effect=start_fixture_registry):
                ci.stage(argparse.Namespace(artifacts=candidates, cache=root / "staged-cache",
                                            test_root=test_root, variants="kernel"))
            staged = ci.read_json(candidates / "staged.json")["images"][0]
            assert staged["local_reference"] in (test_root / "test.yml").read_text()
            direct = root / "direct"
            direct.mkdir()
            (direct / "Dockerfile").write_text("FROM " + staged["local_reference"] + " AS source\n"
                                              "FROM scratch\nCOPY --from=source /marker /marker\n")
            ci.run(["docker", "build", "--progress=plain", "--tag", docker_image, direct])
            container = ci.run(["docker", "create", docker_image, "/unused"], capture=True).strip()
            containers.append(container)
            ci.run(["docker", "cp", container + ":/marker", root / "docker-marker"])
            assert (root / "docker-marker").read_text() == "candidate-" + ci.native_platform().split("/")[1] + "\n"
        finally:
            for container in containers:
                subprocess.run(["docker", "rm", "--force", container], check=False)
            subprocess.run(["docker", "image", "rm", docker_image], check=False)

        cache = root / "dependent-cache"
        ci.lkt(cache, "cache", "import", candidates / "images.tar")
        package = root / "dependent"
        package.mkdir()
        (package / "build.yml").write_text("image: kernel-ci-context\n")
        (package / "Dockerfile").write_text("FROM " + REFERENCE + " AS source\nFROM scratch\nCOPY --from=source /marker /marker\n")
        # Force applies only to this tiny scratch COPY fixture. Its nonexistent
        # kernel tag must be resolved from the imported OCI cache, not Hub.
        builder = "linuxkit-kernel-ci-transport"
        config = ci.ROOT / ".github/kernel-buildkit.toml"
        try:
            ci.run(["linuxkit", "pkg", "builder", "du", "--platforms", ci.native_platform(),
                    "--builder-name", builder, "--builder-config", config])
            ci.run(["docker", "update", "--cpus", "2", "--memory", "1g", "--memory-swap", "1g", builder])
            ci.run(["linuxkit", "pkg", "build", package, "--cache", cache, "--force",
                    "--platforms", ci.native_platform(), "--hash", "fixture", "--tag", "fixture",
                    "--builder-name", builder, "--builder-config", config, "--progress", "plain"])
            filesystem = root / "result.tar"
            ci.lkt(cache, "cache", "export", "--format", "filesystem", "--outfile", filesystem,
                   "--platform", ci.native_platform(), "linuxkit/kernel-ci-context:fixture")
            with tarfile.open(filesystem) as archive:
                marker = next(m for m in archive.getmembers() if m.name.lstrip("./") == "marker")
                assert archive.extractfile(marker).read().decode() == "candidate-" + ci.native_platform().split("/")[1] + "\n"
        finally:
            # Only this fixture's dedicated builder is removed.
            subprocess.run(["docker", "rm", "--force", builder], check=False)
            subprocess.run(["docker", "volume", "rm", builder + "-state"], check=False)
        print("Validated: PR artifact recovery, exact multi-platform indexes, attestation descriptors, receipts, local-registry staging, and unpublished OCI BuildKit input")


if __name__ == "__main__":
    main()
