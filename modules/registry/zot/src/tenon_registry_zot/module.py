"""Owner-scoped OCI registry access and streamed OCI archive transfers."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit
from threading import Lock

import requests

from tenon_contracts.handoffs import Image, Snapshot
from tenon_contracts.module import ModuleDescriptor, SlotError
from tenon_contracts.resources import ResourceDefinition, ResourceUsage
from tenon_contracts.slots.registry import Registry
from tenon_contracts.texts import LocalizedText
from .options import Options
from .pools import ImagePlacement

from .accounts import Accounts

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def archive_json(data):
    try:
        document = json.loads(data)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise SlotError("image.archive_invalid") from exc
    if not isinstance(document, dict):
        raise SlotError("image.archive_invalid")
    return document


@contextmanager
def image_archive(path):
    try:
        with tarfile.open(path) as archive:
            yield archive
    except tarfile.TarError as exc:
        raise SlotError("image.archive_invalid") from exc


def image_descriptor(value):
    if (not isinstance(value, dict) or not isinstance(value.get("digest"), str)
            or type(value.get("size")) is not int or value["size"] < 0):
        raise SlotError("image.archive_invalid")
    return value


def image_blobs(manifest):
    # A scratch build can encode its empty layer collection as JSON null.
    if "layers" not in manifest:
        raise SlotError("image.archive_invalid")
    layers = manifest["layers"]
    if layers is None:
        layers = []
    if not isinstance(layers, list):
        raise SlotError("image.archive_invalid")
    return [image_descriptor(blob) for blob in [manifest.get("config"), *layers]]


class Module(Registry):
    options_model = Options
    descriptor = ModuleDescriptor(
        parameters=Options.model_json_schema(),
        name="zot",
        slot="registry",
        version="0.4.0",
        side="node",
        provides={"image": {"oci-registry"}},
        accepts={"snapshot": {"oci-archive"}, "build_result": {"oci-archive"}},
        texts={
            "image.archive_invalid": LocalizedText(
                en="The image archive is invalid or failed integrity verification.",
                zh_hans="镜像归档无效或未通过完整性校验。",
            ),
            "image.changed": LocalizedText(
                en="An image used by this build has changed. Select the image again.",
                zh_hans="此构建使用的镜像已变更，请重新选择镜像。",
            ),
            "image.storage_unavailable": LocalizedText(
                en="The node registry does not have enough free storage for this image.",
                zh_hans="节点镜像仓库可用空间不足，无法保存此镜像。",
            ),
        },
        resources=[
            ResourceDefinition(
                key="image_storage", unit="GiB", requestable=False, accounting="image",
                label=LocalizedText(en="Image storage", zh_hans="镜像空间")
            )
        ],
    )

    def __init__(self, context, session=None, reload=None):
        super().__init__(context)
        self.root = context.state_directory / "registry"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.records = self.root / "images"
        self.records.mkdir(mode=0o700, exist_ok=True)
        self.placement = ImagePlacement(self.root, Options.model_validate(context.options), self.records)
        self.archive_lock = Lock()
        self.active_archives: set[Path] = set()
        self.archive_scan_due = 0.0
        self.session = session or requests.Session()
        self.session.trust_env = False
        from .install import registry_url

        self.base = registry_url(context.options).rstrip("/")
        self.verify = context.options.get("ca", str(self.root / "tls.crt"))
        self.accounts = Accounts(self.root, context.options, reload or self.reload)

    def reload(self):
        subprocess.run(
            ["docker", "restart", self.context.options.get("container_name", "tenon-registry")],
            check=True,
            timeout=60,
            capture_output=True,
        )

    @classmethod
    def install(cls, context):
        from .install import install

        install(context)

    @classmethod
    def check_host(cls, context):
        from .install import check_host

        return check_host(context)

    @classmethod
    def compose(cls, context):
        from .install import compose

        return compose(context)

    def path(self, image_id):
        return self.records / (hashlib.sha256(image_id.encode()).hexdigest() + ".json")

    def credentials(self, owner):
        return self.accounts.identity(owner)["writer"]

    def request(self, method, path, owner, **kwargs):
        identity = self.credentials(owner)
        url = urljoin(self.base + "/", path)
        if urlsplit(url)[:2] != urlsplit(self.base)[:2]:
            raise ValueError("registry.invalid_upload_location")
        response = self.session.request(
            method,
            url,
            auth=(identity["username"], identity["password"]),
            verify=self.verify,
            timeout=(5, 120),
            allow_redirects=False,
            **kwargs,
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise ValueError("registry.redirect_rejected")
        return response

    def repo(self, owner, image_id=None, *, pool=None):
        suffix = hashlib.sha256(image_id.encode()).hexdigest() if image_id else "images"
        namespace = "user-" + hashlib.sha256(owner.encode()).hexdigest()[:32]
        pools = self.placement.options.pools
        if pool and pools and pool != pools[0].name:
            return f"pool-{pool}/{namespace}/{suffix}"
        return f"{namespace}/{suffix}"

    def image_repo(self, image):
        return image.metadata.get("repository", self.repo(image.owner))

    def get(self, image_id, owner):
        try:
            image = Image.model_validate_json(self.path(image_id).read_text())
        except FileNotFoundError:
            raise SlotError("image.unavailable") from None
        if image.owner != owner:
            raise SlotError("image.unavailable")
        identity = self.accounts.reader("image:" + image_id, [self.image_repo(image)])
        ca = Path(self.verify) if isinstance(self.verify, str) else None
        return image.model_copy(
            update={
                "metadata": {**image.metadata, **({"ca_certificate": ca.read_text()} if ca and ca.is_file() else {})},
                "credentials": {
                    "server": urlsplit(self.base).netloc,
                    "username": identity["username"],
                    "password": identity["password"],
                }
            }
        )

    def build_images(self, owner, references, build_id):
        from .install import build_mirrors

        images = []
        for reference in references:
            image = self.get(reference.id, reference.owner)
            if image.node_id != self.context.node_id or reference.node_id != self.context.node_id:
                raise SlotError("image.wrong_node")
            if reference.digest and image.digest != reference.digest:
                raise SlotError("image.changed")
            images.append(image)
        if not images:
            return []
        # Store the recipient only for revocation; credentials stay in the registry's private directory.
        grants = self.root / "build-access"
        grants.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(build_id.encode()).hexdigest()
        path = grants / key
        if path.exists() and path.read_text() != owner:
            raise SlotError("image.unavailable")
        path.write_text(owner)
        path.chmod(0o600)
        identity = self.accounts.reader("build:" + owner + ":" + build_id,
                                        [self.image_repo(image) for image in images])
        credentials = {"server": urlsplit(self.base).netloc,
                       "username": identity["username"], "password": identity["password"]}
        return [image.model_copy(update={
            "credentials": credentials,
            "metadata": {**image.metadata, "registry_mirrors": build_mirrors(self.context.options)},
        }) for image in images]

    def release_build_access(self, build_id):
        path = self.root / "build-access" / hashlib.sha256(build_id.encode()).hexdigest()
        if path.exists():
            self.accounts.reader("build:" + path.read_text() + ":" + build_id, [], remove=True)
            path.unlink()

    def save(self, image):
        path = self.path(image.id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(image.model_copy(update={"credentials": {}}).model_dump_json())
        temporary.chmod(0o600)
        temporary.replace(path)

    def store(self, source, owner, image_id):
        if source.owner != owner or source.node_id != self.context.node_id:
            raise SlotError("image.unavailable")
        if source.form != "oci-archive":
            raise ValueError("registry.unsupported_source_form")
        location = source.location if isinstance(source, Snapshot) else source.reference
        architecture = source.metadata.get("architecture", self.context.options.get("architecture", "amd64"))

        return self.ingest(image_id, owner, architecture, source=Path(location))

    @contextmanager
    def archive_directory(self, prefix):
        with self.archive_lock:
            temporary = tempfile.TemporaryDirectory(dir=self.root, prefix=prefix)
            path = Path(temporary.name)
            self.active_archives.add(path)
        try:
            yield path
        finally:
            with self.archive_lock:
                self.active_archives.remove(path)
                temporary.cleanup()

    def clean_temporary_archives(self):
        if time.monotonic() < self.archive_scan_due:
            return
        cutoff = time.time() - 4 * 3600
        with self.archive_lock:
            for pattern in ("import-*", "export-*"):
                for path in self.root.glob(pattern):
                    if path in self.active_archives or path.is_symlink() or not path.is_dir():
                        continue
                    if path.stat().st_mtime < cutoff and all(
                        item.lstat().st_mtime < cutoff for item in path.rglob("*")
                    ):
                        shutil.rmtree(path)
            self.archive_scan_due = time.monotonic() + 15 * 60

    def delete(self, image_id, owner):
        if not self.path(image_id).exists():
            return
        image = self.get(image_id, owner)
        tag = image.metadata["tag"]
        try:
            self.request("DELETE", f"/v2/{self.image_repo(image)}/manifests/{quote(tag, safe='')}", owner)
        except requests.HTTPError as error:
            if error.response.status_code != 404:
                raise
        self.accounts.reader("image:" + image_id, [], remove=True)
        self.path(image_id).unlink()

    def resources(self):
        images = [Image.model_validate_json(path.read_text()) for path in self.records.glob("*.json")]
        return ResourceUsage(
            total={"image_storage": self.context.options.get("budget_gib", 300)},
            used={"image_storage": Decimal(sum(image.size_bytes for image in images)) / 2**30},
        )

    def export_image(self, image_id, owner):
        image = self.get(image_id, owner)
        repo = self.image_repo(image)
        with self.archive_directory("export-") as root:
            blobs = root / "blobs" / "sha256"
            blobs.mkdir(parents=True)
            response = self.request(
                "GET", f"/v2/{repo}/manifests/{image.digest}", owner, headers={"Accept": OCI_MANIFEST}
            )
            manifest = response.content
            if "sha256:" + hashlib.sha256(manifest).hexdigest() != image.digest:
                raise ValueError("registry.digest_mismatch")
            (blobs / image.digest.split(":")[1]).write_bytes(manifest)
            content = json.loads(manifest)
            for descriptor in image_blobs(content):
                digest = self.digest(descriptor["digest"])
                with self.request("GET", f"/v2/{repo}/blobs/sha256:{digest}", owner, stream=True) as response:
                    with (blobs / digest).open("wb") as target:
                        checksum = hashlib.sha256()
                        for chunk in response.iter_content(1024 * 1024):
                            checksum.update(chunk)
                            target.write(chunk)
                if checksum.hexdigest() != digest:
                    raise ValueError("registry.digest_mismatch")
            (root / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}))
            (root / "index.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "mediaType": OCI_INDEX,
                        "manifests": [
                            {
                                "mediaType": OCI_MANIFEST,
                                "digest": image.digest,
                                "size": len(manifest),
                                "platform": {"architecture": image.architecture, "os": "linux"},
                            }
                        ],
                    }
                )
            )
            archive_path = root / "image.tar"
            with tarfile.open(archive_path, "w") as archive:
                for path in [root / "oci-layout", root / "index.json", root / "blobs"]:
                    archive.add(path, arcname=path.name)
            with archive_path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    yield chunk

    @staticmethod
    def digest(value):
        import re

        if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
            raise SlotError("image.archive_invalid")
        return value.split(":")[1]

    def import_image(self, image_id, owner, architecture, chunks):
        return self.ingest(image_id, owner, architecture, chunks=chunks)

    def import_archive(self, image_id, owner, architecture, archive):
        return self.ingest(image_id, owner, architecture, source=archive)

    def ingest(self, image_id, owner, architecture, *, chunks=(), source=None):
        if architecture not in {"amd64", "arm64"}:
            raise ValueError("registry.invalid_architecture")
        if architecture != self.context.options.get("architecture", architecture):
            raise SlotError("image.architecture_mismatch")
        if self.path(image_id).exists():
            return self.get(image_id, owner)
        self.credentials(owner)
        workspace = self.archive_directory("import-") if source is None else nullcontext()
        with workspace as directory:
            archive_path = source
            if archive_path is None:
                assert directory is not None
                archive_path = directory / "image.tar"
                remaining = shutil.disk_usage(directory).free
                with archive_path.open("wb") as stream:
                    for chunk in chunks:
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise SlotError("image.storage_unavailable")
                        stream.write(chunk)
            with image_archive(archive_path) as archive:
                members = {}
                for member in archive:
                    path = Path(member.name)
                    if (
                        path.is_absolute()
                        or ".." in path.parts
                        or member.issym()
                        or member.islnk()
                        or member.isdev()
                    ):
                        raise SlotError("image.archive_invalid")
                    if member.isdir():
                        continue
                    if not member.isfile() or member.name in members:
                        raise SlotError("image.archive_invalid")
                    members[member.name] = member

                rewritten_blobs: dict[str, bytes] = {}

                def extract(name):
                    if name not in members:
                        raise SlotError("image.archive_invalid")
                    stream = archive.extractfile(members[name])
                    if stream is None:
                        raise SlotError("image.archive_invalid")
                    return stream

                def read_blob(digest):
                    if digest in rewritten_blobs:
                        return io.BytesIO(rewritten_blobs[digest])
                    return extract("blobs/sha256/" + self.digest(digest))

                with extract("index.json") as index_stream:
                    index_data = index_stream.read(16 * 1024 * 1024 + 1)
                    if len(index_data) > 16 * 1024 * 1024:
                        raise SlotError("image.archive_invalid")
                    index = archive_json(index_data)

                def select_manifest(index, depth=0):
                    entries = index.get("manifests")
                    if depth > 8 or not isinstance(entries, list):
                        raise SlotError("image.archive_invalid")
                    for entry in entries:
                        descriptor = image_descriptor(entry)
                        platform = descriptor.get("platform", {})
                        if not isinstance(platform, dict):
                            raise SlotError("image.archive_invalid")
                        if platform.get("architecture", architecture) != architecture or platform.get("os", "linux") != "linux":
                            continue
                        with read_blob(descriptor["digest"]) as stream:
                            manifest = stream.read(16 * 1024 * 1024 + 1)
                        if len(manifest) > 16 * 1024 * 1024:
                            raise SlotError("image.archive_invalid")
                        if len(manifest) != descriptor["size"] or hashlib.sha256(manifest).hexdigest() != self.digest(descriptor["digest"]):
                            raise SlotError("image.archive_invalid")
                        content = archive_json(manifest)
                        if "manifests" in content:
                            nested = select_manifest(content, depth + 1)
                            if nested:
                                return nested
                        elif "layers" in content:
                            return descriptor, manifest, content
                    return None

                selected = select_manifest(index)
                if selected is None:
                    raise SlotError("image.architecture_mismatch")
                descriptor, manifest, content = selected
                config, *_ = image_blobs(content)
                normalized = False
                if content["layers"] is None:
                    content["layers"] = []
                    normalized = True
                with read_blob(config["digest"]) as stream:
                    configuration_data = stream.read(16 * 1024 * 1024 + 1)
                    if len(configuration_data) > 16 * 1024 * 1024:
                        raise SlotError("image.archive_invalid")
                    if (len(configuration_data) != config["size"]
                            or "sha256:" + hashlib.sha256(configuration_data).hexdigest() != config["digest"]):
                        raise SlotError("image.archive_invalid")
                    configuration = archive_json(configuration_data)
                if configuration.get("architecture") != architecture:
                    raise SlotError("image.architecture_mismatch")
                rootfs = configuration.get("rootfs", {})
                if not isinstance(rootfs, dict):
                    raise SlotError("image.archive_invalid")
                if not content["layers"] and "diff_ids" in rootfs and rootfs["diff_ids"] is None:
                    rootfs["diff_ids"] = []
                    configuration_data = json.dumps(configuration, separators=(",", ":")).encode()
                    configuration_digest = "sha256:" + hashlib.sha256(configuration_data).hexdigest()
                    rewritten_blobs[configuration_digest] = configuration_data
                    content["config"] = {**content["config"], "digest": configuration_digest,
                                         "size": len(configuration_data)}
                    normalized = True
                if normalized:
                    manifest = json.dumps(content, separators=(",", ":")).encode()
                    descriptor = {**descriptor, "digest": "sha256:" + hashlib.sha256(manifest).hexdigest(),
                                  "size": len(manifest)}
                size = 0
                blobs = image_blobs(content)
                for blob in blobs:
                    digest = self.digest(blob["digest"])
                    with read_blob(blob["digest"]) as stream:
                        checksum, actual_size = hashlib.sha256(), 0
                        while chunk := stream.read(1024 * 1024):
                            checksum.update(chunk)
                            actual_size += len(chunk)
                        if checksum.hexdigest() != digest or actual_size != blob["size"]:
                            raise SlotError("image.archive_invalid")
                    size += actual_size
                pool = self.placement.reserve(
                    image_id, owner, descriptor["digest"], size + len(manifest) + 4096
                )
                repo = self.repo(owner, image_id, pool=pool)
                for blob in blobs:
                    response = self.request("POST", f"/v2/{repo}/blobs/uploads/", owner)
                    location = response.headers["Location"]
                    location += ("&" if "?" in location else "?") + urlencode({"digest": blob["digest"]})
                    with read_blob(blob["digest"]) as stream:
                        self.request(
                            "PUT",
                            location,
                            owner,
                            data=stream,
                            headers={
                                "Content-Type": "application/octet-stream",
                                "Content-Length": str(blob["size"]),
                            },
                        )
                tag = hashlib.sha256(image_id.encode()).hexdigest()
                self.request(
                    "PUT",
                    f"/v2/{repo}/manifests/{tag}",
                    owner,
                    data=manifest,
                    headers={"Content-Type": content.get("mediaType", OCI_MANIFEST)},
                )
                image = Image(
                    id=image_id,
                    owner=owner,
                    node_id=self.context.node_id,
                    form="oci-registry",
                    reference=urlsplit(self.base).netloc + "/" + repo + ":" + tag,
                    architecture=architecture,
                    size_bytes=size,
                    digest=descriptor["digest"],
                    metadata={"tag": tag, "repository": repo, **({"pool": pool} if pool else {})},
                )
                self.save(image)
                self.placement.release(image_id)
        return self.get(image_id, owner)
