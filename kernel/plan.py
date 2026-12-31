#!/usr/bin/env python3
"""Plan missing kernel outputs without compiling, pulling layers, or publishing."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from retag import make_environment, run


HERE = Path(__file__).resolve().parent
SINGLE_FLAGS = {"--platforms", "--build-yml", "--hash", "--tag", "--org",
                "--hash-commit", "--hash-path"}
REQUIRED_FLAGS = {"--platforms", "--build-yml", "--hash", "--tag"}
HOSTS = {"amd64": "amd64", "arm64": "arm64"}


def build_arguments(words):
    """Accept the existing explicit Make recipes; fail on unplanned overrides."""
    values = {}
    files = []
    index = 4  # linuxkit pkg build .
    while index < len(words):
        flag, equal, value = words[index].partition("=")
        if flag not in SINGLE_FLAGS and flag != "--build-arg-file":
            raise ValueError("unsupported planning build option: " + words[index])
        if not equal:
            index += 1
            if index >= len(words):
                raise ValueError("missing value for " + flag)
            value = words[index]
        if not value:
            raise ValueError("empty value for " + flag)
        if flag == "--build-arg-file":
            files.append(value)
        elif flag in values:
            raise ValueError("duplicate build option: " + flag)
        else:
            values[flag] = value
        index += 1
    if REQUIRED_FLAGS - values.keys():
        raise ValueError("recipe lacks explicit platforms, build YAML, hash, or tag")
    return values, files


def recipes(directory, make, variables, linuxkit):
    """Use Make's actual commands, hash, active-series discovery, and platforms."""
    for value in variables:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", value, re.DOTALL):
            raise ValueError("--make-var must be NAME=VALUE: " + value)
    environment = make_environment()
    environment.pop("GNUMAKEFLAGS", None)
    output = run([make, "--no-print-directory", "-n", "build", *variables],
                 directory, environment)
    active = {path.resolve(): path.parent.name for path in directory.glob("*/build-args")
              if not (path.parent / "deprecated").exists()}
    found = []
    for line in output.splitlines():
        words = shlex.split(line)
        if not words:
            continue
        # GNU Make may print automatic removal of intermediate pattern targets
        # after the dry-run recipes. It is not another image-producing command.
        intermediate = ("buildkernel-", "buildkerneldeps-", "buildplainkernel-",
                        "builddebugkernel-", "buildtools-", "buildtool-")
        if words[0] == "rm" and len(words) > 1 and all(word.startswith(intermediate) for word in words[1:]):
            continue
        if len(words) < 4 or words[1:4] != ["pkg", "build", "."] or Path(words[0]).name != "linuxkit":
            raise ValueError("unsupported build command: " + line)
        values, files = build_arguments(words)
        if "{{.Hash}}" not in values["--tag"]:
            raise ValueError("kernel planning requires a hash-qualified tag template")
        sources = [directory / filename for filename in files
                   if (directory / filename).resolve() in active]
        if len(sources) != 1:
            raise ValueError("expected one active series build-args file: " + line)
        source = sources[0]
        args = dict(line.split("=", 1) for line in source.read_text().splitlines()
                    if line and not line.startswith("#") and "=" in line)
        series, version = active[source.resolve()], args["KERNEL_VERSION"]
        yaml = Path(values["--build-yml"]).name
        if yaml == "build-kernel.yml":
            variant = "debug" if any(Path(f).name == "build-args-debug" for f in files) else "kernel"
        elif yaml in ("build-bcc.yml", "build-perf.yml"):
            variant = yaml.removeprefix("build-").removesuffix(".yml")
        else:
            raise ValueError("unsupported kernel variant recipe: " + yaml)
        org = values.get("--org", os.environ.get("LINUXKIT_PKG_ORG", ""))
        if org and "--org" not in values:
            words.extend(["--org", org])
            values["--org"] = org
        words[0] = linuxkit
        found.append({"series": series, "version": version, "variant": variant,
                      "input_hash": values["--hash"], "argv": words,
                      "options": values})
    if not found:
        raise ValueError("no kernel build recipes found")
    return found


def platform_name(platform):
    result = platform["os"] + "/" + platform["architecture"]
    if platform.get("variant"):
        result += "/" + platform["variant"]
    return result


def check_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("registry plan lacks a valid SHA-256 content digest")
    return value


def plan(directory, make="make", variables=(), linuxkit="linuxkit", riscv_builder="amd64", timeout="1m"):
    if riscv_builder not in HOSTS:
        raise ValueError("RISC-V build host must be amd64 or arm64")
    outputs = []
    seen = set()
    for recipe in recipes(directory, make, variables, linuxkit):
        values = recipe["options"]
        targets = values["--platforms"].split(",")
        query = [linuxkit, "pkg", "plan", ".", "--timeout", timeout]
        # These flags determine exactly the same reference as pkg show-tag/build.
        # Build-arg files are already accounted for by Make's explicit hash; keep
        # their original arguments in the executable build recipe below.
        for key in sorted(SINGLE_FLAGS):
            if key in values:
                query.extend([key, values[key]])
        resolved = json.loads(run(query, directory))
        if not isinstance(resolved, dict) or resolved.get("schema_version") != 1 or len(resolved.get("images", [])) != 1:
            raise ValueError("expected one image from pkg plan")
        image = resolved["images"][0]
        platforms = {platform_name(p["platform"]): p for p in image["platforms"]}
        if len(platforms) != len(image["platforms"]) or set(platforms) != set(targets):
            raise ValueError("registry plan platform coverage differs from the build recipe")
        for target in targets:
            if target not in ("linux/amd64", "linux/arm64", "linux/riscv64"):
                raise ValueError("no build-host policy for kernel target " + target)
            architecture = target.split("/")[1]
            identifier = "-".join((recipe["series"], recipe["variant"], architecture))
            if identifier in seen:
                raise ValueError("duplicate planned output: " + identifier)
            seen.add(identifier)
            availability = platforms[target]
            if not isinstance(availability["exists"], bool):
                raise ValueError("invalid existence result from pkg plan")
            argv = recipe["argv"].copy()
            for index, word in enumerate(argv):
                if word == "--platforms":
                    argv[index + 1] = target
                elif word.startswith("--platforms="):
                    argv[index] = "--platforms=" + target
            item = {key: recipe[key] for key in ("series", "version", "variant", "input_hash")}
            item.update(id=identifier, platform=target, reference=image["reference"],
                        build_platform="linux/" + HOSTS.get(architecture, riscv_builder),
                        status="reuse" if availability["exists"] else "build",
                        cwd="kernel", argv=argv, dependencies=[])
            if availability["exists"]:
                item["root_digest"] = check_digest(image["root_digest"])
                item["manifest_digest"] = check_digest(availability["manifest_digest"])
            outputs.append(item)
    outputs.sort(key=lambda item: item["id"])
    regular = {(p["series"], p["version"], p["platform"]): p
               for p in outputs if p["variant"] == "kernel"}
    for item in outputs:
        if item["status"] == "build" and item["variant"] in ("bcc", "perf"):
            key = item["series"], item["version"], item["platform"]
            if key not in regular:
                raise ValueError("tool output lacks its matching regular kernel: " + item["id"])
            dependency = regular[key]
            # The current tool Dockerfiles hard-code this source repository.
            # Do not claim that an organization override supplies that input.
            expected = "docker.io/linuxkit/kernel:" + item["version"] + "-" + item["input_hash"]
            if dependency["reference"] != expected:
                raise ValueError("tool recipe requires " + expected + "; its planned regular-kernel reference differs")
            item["dependencies"] = [dependency["id"]]
    kernel_jobs = [p for p in outputs if p["status"] == "build" and p["variant"] in ("kernel", "debug")]
    tool_jobs = [p for p in outputs if p["status"] == "build" and p["variant"] in ("bcc", "perf")]
    return {"schema_version": 1, "outputs": outputs,
            "reused": [p["id"] for p in outputs if p["status"] == "reuse"],
            "has_builds": bool(kernel_jobs or tool_jobs),
            "has_kernel_builds": bool(kernel_jobs), "has_tool_builds": bool(tool_jobs),
            "kernel_matrix": {"include": kernel_jobs}, "tool_matrix": {"include": tool_jobs}}


def write_plan(value, filename):
    if filename == "-":
        json.dump(value, sys.stdout, indent=2)
        print()
        return
    destination = Path(filename)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, prefix=".kernel-plan-", delete=False) as out:
            temporary = Path(out.name)
            json.dump(value, out, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-dir", type=Path, default=HERE, help="kernel source directory")
    parser.add_argument("--make", default="make", help="make executable")
    parser.add_argument("--make-var", action="append", default=[], metavar="NAME=VALUE", help="explicit Make override (repeatable)")
    parser.add_argument("--linuxkit", default="linuxkit", help="LinuxKit executable for registry planning and build recipes")
    parser.add_argument("--riscv-builder", choices=("amd64", "arm64"), default="amd64", help="native host used to cross-compile RISC-V")
    parser.add_argument("--registry-timeout", default="1m", help="metadata lookup deadline per image")
    parser.add_argument("--output", default="-", help="output JSON file, or '-' for stdout")
    args = parser.parse_args()
    try:
        value = plan(args.kernel_dir.resolve(), args.make, args.make_var, args.linuxkit,
                     args.riscv_builder, args.registry_timeout)
        write_plan(value, args.output)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print("kernel plan: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
