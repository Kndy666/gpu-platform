"""Evict specific, re-pullable task image references from the local runtime."""

import json
import re
from collections import defaultdict


def repository(reference):
    reference = reference.split("@", 1)[0]
    return reference.rsplit(":", 1)[0] if ":" in reference.rsplit("/", 1)[-1] else reference


def identity(reference):
    reference = reference.split("://", 1)[-1]
    if "@" in reference:
        return reference.rsplit("@", 1)[1]
    return reference


def cache_key(reference, digest):
    if "/" not in reference or reference.startswith("-") or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return None
    return reference, digest


class ImageCache:
    def __init__(self, runner):
        self.run = runner

    def command(self, *args, timeout=10):
        return self.run(["k3s", *args], capture_output=True, text=True, check=True, timeout=timeout).stdout

    def images(self):
        return json.loads(self.command("crictl", "images", "-o", "json"))["images"]

    def local_references(self):
        lines = self.command("ctr", "--namespace", "k8s.io", "images", "ls").splitlines()
        if not lines or lines[0].split()[:3] != ["REF", "TYPE", "DIGEST"]:
            raise ValueError("Invalid containerd image inventory")
        return {row[0]: row[2] for line in lines[1:] if line.strip() and (row := line.split())}

    def protected(self):
        pods = json.loads(self.command("kubectl", "get", "pods", "-A", "-o", "json", "--request-timeout=5s"))["items"]
        references: set[str] = set()
        for pod in pods:
            if pod.get("status", {}).get("phase") in {"Failed", "Succeeded"}:
                continue
            for spec_key, status_key in (("containers", "containerStatuses"),
                                         ("initContainers", "initContainerStatuses"),
                                         ("ephemeralContainers", "ephemeralContainerStatuses")):
                references.update(out["image"] for out in pod["spec"].get(spec_key, []))
                for status in pod.get("status", {}).get(status_key, []):
                    references.update(status[field] for field in ("image", "imageID") if status.get(field))
        containers = json.loads(self.command("crictl", "ps", "-a", "-o", "json"))["containers"]
        for item in containers:
            references.update(item[field] for field in ("imageRef", "imageId") if item.get(field))
            if image := item["image"].get("image"):
                references.add(image)
        native = self.command("ctr", "--namespace", "k8s.io", "containers", "ls").splitlines()
        if not native or native[0].split()[:2] != ["CONTAINER", "IMAGE"]:
            raise ValueError("Invalid containerd container inventory")
        references.update(line.split()[1] for line in native[1:] if line.strip())
        return references

    def plan(self, requests, protected=()):
        if not requests:
            return set(), set()
        targets = self.local_references()
        images = self.images()
        protected = set(protected) | self.protected()
        in_use = protected | {identity(name) for name in protected}
        known_ids = {image["id"] for image in images}
        protected_digests = {target for ref, target in targets.items() if ref in in_use or target in in_use}
        for image in images:
            aliases = {image["id"], *(image.get("repoTags") or []), *(image.get("repoDigests") or [])}
            if image.get("pinned") or aliases & in_use:
                protected_digests.update(targets[alias] for alias in aliases if alias in targets)

        by_digest = defaultdict(set)
        for name, target in targets.items():
            by_digest[target].add(name)
        requested = defaultdict(set)
        for reference, digest in requests:
            requested[digest].add(reference)

        remove = set()
        wait: set[tuple[str, str]] = set()
        for digest, references in requested.items():
            # Match the containerd target as well as the tag. A later pull may
            # have moved a mutable tag away from this task's image.
            aliases = references | {f"{repository(ref)}@{digest}" for ref in references}
            cached = by_digest.get(digest, set())
            selected = cached & aliases
            if cached - selected <= known_ids:
                selected = cached
            if selected and digest in protected_digests:
                wait.update((ref, digest) for ref in references)
            else:
                remove.update(selected)
        return remove, wait

    def evict(self, requests, protected=(), *, timeout=12):
        remove, wait = self.plan(requests, protected)
        if remove:
            self.command("ctr", "--namespace", "k8s.io", "images", "rm", "--sync", *sorted(remove), timeout=timeout)
        return remove, wait
