#!/usr/bin/env python3
"""Retag published kernels from a Git revision to the current build's tags."""

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def run(args, cwd, env=None):
    return subprocess.run(
        args, cwd=cwd, env=env, check=True, text=True, stdout=subprocess.PIPE
    ).stdout.strip()


def make_environment():
    # The parent may have -n, -j/jobserver descriptors, or command-line variable
    # overrides. Each revision must evaluate its own default build independently.
    env = os.environ.copy()
    for key in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL"):
        env.pop(key, None)
    return env


def make_dry_run():
    flags = shlex.split(os.environ.get("MAKEFLAGS", ""))
    # Make versions serialize short options either as bare letters or as -n,
    # sometimes after long options. Stop at the command-line variable section.
    # Query/touch modes must not publish tags either.
    for flag in flags:
        if flag == "--":
            break
        if flag.startswith("--"):
            if flag in ("--just-print", "--dry-run", "--recon", "--question", "--touch"):
                return True
        elif "=" not in flag and any(letter in flag.lstrip("-") for letter in "nqt"):
            return True
    return False


def option(words, name):
    for index, word in enumerate(words):
        if word == name:
            if index + 1 == len(words):
                break
            return words[index + 1]
        if word.startswith(name + "="):
            return word.split("=", 1)[1]
    raise ValueError("build command is missing " + name + ": " + shlex.join(words))


def build_images(directory, make):
    output = run([make, "--no-print-directory", "-n", "build"], directory, make_environment())
    images = {}
    for line in output.splitlines():
        words = shlex.split(line)
        if len(words) < 3 or [Path(words[0]).name, *words[1:3]] != ["linuxkit", "pkg", "build"]:
            continue
        build_yml = option(words, "--build-yml")
        image_hash = option(words, "--hash")
        template = option(words, "--tag")
        if "{{.Hash}}" not in template:
            raise ValueError("unsupported build tag template: " + template)
        # The YAML identifies the variant; the template identifies the exact
        # release (including -dbg). Neither identity includes the changing hash.
        key = (str(Path(build_yml)), template)
        command = [words[0], "pkg", "show-tag", ".", "--build-yml", build_yml,
                   "--hash", image_hash, "--tag", template]
        if any(word == "--org" or word.startswith("--org=") for word in words):
            command.extend(["--org", option(words, "--org")])
        image = run(command, directory)
        if not image or len(image.splitlines()) != 1:
            raise ValueError("expected one image from: " + shlex.join(command))
        if key in images:
            raise ValueError("duplicate build variant: " + str(key))
        images[key] = image
    if not images:
        raise ValueError("no linuxkit pkg build commands found in " + str(directory))
    return images


def copy_commands(source, destination):
    for key in sorted(source.keys() - destination.keys()):
        print("Skipping source-only image: " + source[key], file=sys.stderr)
    for key, target in destination.items():
        if key not in source:
            print("Skipping destination-only image: " + target, file=sys.stderr)
        elif source[key] != target:
            yield ["linuxkit", "pkg", "remote-tag", source[key], target]


def plan(directory, revision, make):
    root = Path(run(["git", "rev-parse", "--show-toplevel"], directory))
    commit = run(["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"], root)
    destination = build_images(directory, make)
    if any(image.endswith("-dirty") for image in destination.values()):
        print("Destination uses -dirty tags; commit changes first to use clean build tags.", file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="linuxkit-retag-") as temporary:
        checkout = Path(temporary) / "source"
        # A private local clone avoids branch switches, changes to the original
        # index, and worktree registration in the original repository's .git.
        run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(root), str(checkout)], root)
        run(["git", "update-ref", "--no-deref", "HEAD", commit], checkout)
        run(["git", "read-tree", commit], checkout)
        relative = directory.relative_to(root)
        # Only materialize kernel/: the rest of this repository can be large.
        run(["git", "restore", "--worktree", "--", str(relative)], checkout)
        source = build_images(checkout / relative, make)
    return list(copy_commands(source, destination))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="revision", default="master", help="source Git revision (default: master)")
    parser.add_argument("--make", default="make", help="make executable")
    parser.add_argument("--dry-run", action="store_true", help="print commands without executing them")
    args = parser.parse_args()
    try:
        commands = plan(Path(__file__).resolve().parent, args.revision, args.make)
        if not commands:
            print("No tags need copying.", file=sys.stderr)
        for command in commands:
            print(shlex.join(command), flush=True)
            if not (args.dry_run or make_dry_run()):
                subprocess.run(command, check=True)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("retag: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
