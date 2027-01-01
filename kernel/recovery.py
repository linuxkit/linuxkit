"""GitHub metadata and archive validation for kernel PR artifact recovery."""

import functools
import hashlib
import json
from pathlib import PurePosixPath
import re
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import plan


METADATA = "kernel-candidate-metadata"
ARTIFACT = "kernel-candidates"
WORKFLOW = ".github/workflows/ci.yml"
REQUIRED_JOBS = {"Kernel CI", "Kernel Build Tests", "Plan Kernel Builds",
                 "Kernel Artifact Transport Tests", "Assemble Kernel Candidates",
                 "Kernel Tests", "LinuxKit Build Tests"}
IDENTITY = ("id", "series", "version", "variant", "input_hash", "platform", "reference", "cwd", "argv")


class Unavailable(ValueError):
    """An absent or invalid artifact may fall back to an approved build."""


class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        if urllib.parse.urlsplit(url).scheme != "https":
            raise ValueError("artifact download redirected outside HTTPS")
        redirected = super().redirect_request(request, fp, code, message, headers, url)
        if redirected is not None:
            redirected.remove_header("Authorization")
        return redirected


class GitHub:
    def __init__(self, repository, token, api_url="https://api.github.com"):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not token:
            raise ValueError("PR recovery requires a repository and read-only GitHub token")
        if urllib.parse.urlsplit(api_url).scheme != "https":
            raise ValueError("GitHub API URL must use HTTPS")
        self.repository = repository
        self.base = api_url.rstrip("/") + "/repos/" + repository + "/"
        self.token = token
        self.opener = urllib.request.build_opener(Redirect())

    def open(self, path):
        request = urllib.request.Request(self.base + path, headers={
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        # Never forward the repository token to the signed artifact-storage URL.
        request.add_unredirected_header("Authorization", "Bearer " + self.token)
        return self.opener.open(request, timeout=60)

    @functools.lru_cache(maxsize=512)
    def get(self, path):
        with self.open(path) as response:
            return json.load(response)

    def pages(self, path, key=None):
        separator = "&" if "?" in path else "?"
        for page in range(1, 101):
            value = self.get(path + separator + "per_page=100&page=" + str(page))
            entries = value[key] if key else value
            if not isinstance(entries, list):
                raise ValueError("invalid paginated GitHub response")
            yield from entries
            if len(entries) < 100:
                return
        raise ValueError("GitHub response exceeds recovery pagination limit")

    def sources(self, revision, branch):
        """Only consider CI hosted here for the PR merged by this branch commit."""
        pulls = self.pages("commits/" + revision + "/pulls")
        workflow = None
        for summary in pulls:
            pull = self.get("pulls/" + str(int(summary["number"])))
            if not pull.get("merged") or pull.get("merge_commit_sha") != revision or \
                    pull["base"]["ref"] != branch or pull["base"]["repo"]["full_name"] != self.repository or \
                    not pull["head"].get("repo"):
                continue
            if workflow is None:
                workflow = self.get("actions/workflows/ci.yml")
                if workflow["path"] != WORKFLOW:
                    raise ValueError("unexpected kernel CI workflow")
            path = ("actions/workflows/" + str(int(workflow["id"])) + "/runs?" +
                    urllib.parse.urlencode({"event": "pull_request", "status": "success",
                                            "head_sha": pull["head"]["sha"]}))
            for run in self.pages(path, "workflow_runs"):
                associations = run.get("pull_requests", [])
                # GitHub omits this array for fork PRs. The server-reported
                # source repository and head SHA still bind the run to the
                # already-merged PR, independently of artifact assertions.
                associated = (any(p["number"] == pull["number"] and p["head"]["sha"] == run["head_sha"]
                                  for p in associations) if associations else
                              pull["head"]["repo"]["id"] != run.get("repository", {}).get("id"))
                if run.get("event") != "pull_request" or run.get("status") != "completed" or \
                        run.get("conclusion") != "success" or run.get("workflow_id") != workflow["id"] or \
                        run.get("path") != WORKFLOW or run.get("head_sha") != pull["head"]["sha"] or \
                        run.get("repository", {}).get("full_name") != self.repository or \
                        run.get("head_repository", {}).get("id") != pull["head"]["repo"]["id"] or not associated:
                    continue
                jobs = {}
                for job in self.pages("actions/runs/" + str(int(run["id"])) + "/jobs?filter=all", "jobs"):
                    if job["run_id"] != run["id"]:
                        raise ValueError("GitHub returned a job from another run")
                    attempt = job.get("run_attempt", 1)
                    if 0 < attempt <= run["run_attempt"] and \
                            attempt >= jobs.get(job["name"], {}).get("run_attempt", 0):
                        jobs[job["name"]] = job
                if any(jobs.get(name, {}).get("conclusion") != "success" or
                       jobs[name].get("status") != "completed" for name in REQUIRED_JOBS):
                    continue
                artifacts = {}
                for artifact in self.pages("actions/runs/" + str(int(run["id"])) + "/artifacts", "artifacts"):
                    if artifact["name"] not in (METADATA, ARTIFACT) or artifact.get("expired"):
                        continue
                    owner = artifact.get("workflow_run", {})
                    if owner.get("id") != run["id"] or owner.get("head_sha") != run["head_sha"] or \
                            owner.get("repository_id") != run["repository"]["id"]:
                        continue
                    plan.check_digest(artifact.get("digest"))
                    if artifact["name"] in artifacts:
                        raise ValueError("duplicate kernel artifacts in a producing run")
                    artifacts[artifact["name"]] = artifact
                if METADATA in artifacts and ARTIFACT in artifacts:
                    yield {"run": run, "pull": pull, "metadata": artifacts[METADATA],
                           "archive": artifacts[ARTIFACT], "jobs": jobs}

    @functools.lru_cache(maxsize=256)
    def commit(self, revision):
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise Unavailable("invalid producer Git revision")
        try:
            return self.get("git/commits/" + revision)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise Unavailable("producer Git revision is unavailable") from error
            raise

    @functools.lru_cache(maxsize=1024)
    def tree_entry(self, revision, path):
        tree = self.commit(revision)["tree"]["sha"]
        for number, component in enumerate(PurePosixPath(path).parts):
            entries = self.get("git/trees/" + tree)
            if entries.get("truncated"):
                raise ValueError("GitHub truncated a build-input tree")
            entry = next((p for p in entries["tree"] if p["path"] == component), None)
            if entry is None or entry["type"] not in ("tree", "blob"):
                raise Unavailable("producer lacks build input " + path)
            tree = entry["sha"]
            if number < len(PurePosixPath(path).parts) - 1 and entry["type"] != "tree":
                raise Unavailable("producer build input traverses a non-directory")
        return {key: entry[key] for key in ("mode", "type", "sha")}

    def download(self, artifact, destination, *, metadata=False):
        limit = 16 * 1024 * 1024 if metadata else 32 * 1024 * 1024 * 1024
        if artifact.get("expired") or not 0 < artifact.get("size_in_bytes", 0) <= limit:
            raise Unavailable("artifact is expired, empty, or too large")
        expected = plan.check_digest(artifact.get("digest"))
        destination.mkdir(parents=True, exist_ok=True)
        archive = destination / "download.zip"
        try:
            try:
                response = self.open("actions/artifacts/" + str(int(artifact["id"])) + "/zip")
            except urllib.error.HTTPError as error:
                if error.code in (404, 410):
                    raise Unavailable("artifact expired or was deleted") from error
                raise
            hasher, size = hashlib.sha256(), 0
            with response, archive.open("wb") as target:
                while data := response.read(1024 * 1024):
                    size += len(data)
                    if size > limit:
                        raise Unavailable("artifact download exceeds size limit")
                    hasher.update(data)
                    target.write(data)
            if "sha256:" + hasher.hexdigest() != expected:
                raise Unavailable("GitHub artifact checksum mismatch")
            try:
                with zipfile.ZipFile(archive) as source:
                    names = [info.filename for info in source.infolist()]
                    allowed = {"receipt.json"} if metadata else {"receipt.json", "images.tar"}
                    if set(names) != allowed or len(names) != len(allowed) or \
                            sum(info.file_size for info in source.infolist()) > limit:
                        raise Unavailable("unexpected or oversized artifact ZIP contents")
                    for info in source.infolist():
                        if stat.S_ISLNK(info.external_attr >> 16) or info.is_dir():
                            raise Unavailable("artifact ZIP contains a link or directory")
                        if info.filename == "receipt.json" and info.file_size > 16 * 1024 * 1024:
                            raise Unavailable("candidate receipt exceeds size limit")
                        with source.open(info) as contents, (destination / info.filename).open("wb") as target:
                            shutil.copyfileobj(contents, target, 1024 * 1024)
            except (zipfile.BadZipFile, RuntimeError) as error:
                raise Unavailable("invalid GitHub artifact ZIP") from error
        finally:
            archive.unlink(missing_ok=True)


def input_paths(item):
    """Match committed production inputs without executing producer code."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.x", item["series"]):
        raise Unavailable("unsupported series input path")
    values, files = plan.build_arguments(item["argv"])
    roots = ["kernel/common", "kernel/" + item["series"]]
    paths = set(roots)
    for value in [values["--build-yml"], *files]:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise Unavailable("build input is outside the supported kernel context")
        name = str(PurePosixPath("kernel") / path)
        if not any(name == root or name.startswith(root + "/") for root in roots):
            paths.add(name)
    return sorted(paths)


def validate_producer(client, source, receipt):
    run, pull = source["run"], source["pull"]
    origin = receipt.get("producer", {})
    if receipt.get("schema_version") != 1 or origin.get("repository") != client.repository or \
            origin.get("run_id") != str(run["id"]) or \
            not 0 < int(origin.get("attempt", 0)) <= run["run_attempt"] or \
            origin.get("workflow") != client.repository + "/" + WORKFLOW + "@refs/pull/" + str(pull["number"]) + "/merge":
        raise Unavailable("candidate receipt has a different producer")
    # Actions records the PR head; the default checkout uses its merge commit.
    # Bind that checkout to the authoritative PR head, then compare actual trees.
    revision = origin.get("revision", "")
    commit = client.commit(revision)
    if revision != run["head_sha"] and (len(commit["parents"]) != 2 or
                                       commit["parents"][1]["sha"] != run["head_sha"]):
        raise Unavailable("producer checkout is not this PR head or its merge commit")
    if receipt.get("archive_digest") is not None:
        approval = source["jobs"].get("Approve Missing Kernel Builds", {})
        if not receipt["plan"].get("has_builds") or approval.get("conclusion") != "success":
            raise Unavailable("producer lacks successful missing-build approval")
        for item in receipt["plan"]["outputs"]:
            if item["status"] != "build":
                continue
            prefix = "Build Kernels" if item["variant"] in ("kernel", "debug") else "Build Kernel Tools"
            identifier = re.compile(r"(?:\(|, )" + re.escape(item["id"]) + r"(?:,|\))")
            if not any(job["name"].startswith(prefix + " (") and identifier.search(job["name"]) and
                       job["status"] == "completed" and job["conclusion"] == "success"
                       for job in source["jobs"].values()):
                raise Unavailable("producer lacks successful worker job " + item["id"])
    return origin
