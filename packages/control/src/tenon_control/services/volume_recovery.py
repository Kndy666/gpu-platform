"""Admit an administrator's recovery task on a retained work volume."""

import re
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as tr, override
from pydantic import ValidationError as InvalidHandoff

from tenon_contracts.handoffs import Volume
from tenon_control.core.accounts.models import UserProfile
from tenon_control.core.identity import validate_login_name
from tenon_control.core.nodes.models import ComputeNode
from tenon_control.core.policies import DEFAULT_SYSTEM_STORAGE_GIB, SYSTEM_STORAGE
from tenon_control.core.quotas.accounting import RESOURCE_ERRORS, definitions
from tenon_control.core.requests.models import ResourceRequest
from tenon_control.core.retention.models import ImageArtifact, VolumeAllocation
from tenon_control.core.services import TERMINAL, audit, available_volume_pools, reserve_volume
from tenon_control.core.tasks.lifecycle import VOLUME_RECOVERY
from tenon_control.core.tasks.models import Workspace
from tenon_control.core.volumes import DISCARD_PENDING, RESIZING, resize_problem, volume_busy
from .boundary import find, staff_only
from .errors import message
from .resources import reserve_resources, resource_reservation_plan

RECOVERY_RESOURCES = {"cpu": 2, "memory": 4, SYSTEM_STORAGE: DEFAULT_SYSTEM_STORAGE_GIB}
INVALID_WORK_VOLUME = tr("Only retained work volumes with a usable storage attachment can be recovered.")


def check_work_volume(volume, busy):
    if volume.state == RESIZING:
        resize_problem("volume_resize_pending")
    if volume.kind != "work" or volume.state != "bound" or not volume.request_id:
        raise ValidationError(INVALID_WORK_VOLUME, code="volume_not_recoverable")
    if volume.deletion_error == DISCARD_PENDING:
        raise ValidationError(message(DISCARD_PENDING), code=DISCARD_PENDING)
    if busy:
        raise ValidationError(
            tr("The volume is in use. Stop its tasks and wait for resource release."), code="volume_in_use",
        )
    source = volume.request
    try:
        handoff = Volume.model_validate(volume.handoff)
    except InvalidHandoff:
        handoff = None
    if (
        source.status not in TERMINAL or source.user_id != volume.user_id
        or source.node_id != volume.node_id or not handoff or handoff.id != str(volume.pk)
        or handoff.owner != str(volume.user_id) or handoff.node_id != volume.node.name
        or not handoff.form or not handoff.location or handoff.location != volume.location
        or handoff.size_gib != volume.size_gib or handoff.size_gib <= 0
        or handoff.mount_path != "/workspace" or handoff.read_only
    ):
        raise ValidationError(INVALID_WORK_VOLUME, code="volume_not_recoverable")


def recovery_inputs(volume, *, busy, lock=False):
    check_work_volume(volume, busy)
    node, user = volume.node, volume.user
    if (
        not node.enabled or node.maintenance or node.state != "online"
        or (node.last_seen and node.last_seen < timezone.now() - timedelta(minutes=2))
    ):
        raise ValidationError(message("node_unavailable"), code="node_unavailable")
    images = ImageArtifact.objects.filter(
        node=node, architecture=node.architecture, verified=True, state="ready",
    ).filter(Q(owner=user) | Q(shared=True)).exclude(reference="", node_image_id="")
    homes = VolumeAllocation.objects.filter(node=node, user=user, kind="home").exclude(state="deleted")
    if lock:
        homes, images = homes.select_for_update(), images.select_for_update()
    home = homes.first()
    if home and home.state == RESIZING:
        resize_problem("volume_resize_pending")
    if home and (home.state not in {"reserved", "bound"} or home.deletion_error == DISCARD_PENDING):
        raise ValidationError(
            tr("The home volume is being deleted. Wait for deletion to finish."), code="recovery_home_unavailable",
        )
    image = images.filter(pk=volume.request.image_id).first() or images.filter(shared=True).order_by(
        "-created_at", "pk"
    ).first()
    if not image:
        raise ValidationError(
            tr("This server has no ready image for recovery. Make a shared image available and try again."),
            code="recovery_image_unavailable",
        )
    login_name = user.username
    if home and isinstance(home.handoff, dict) and isinstance(mount_path := home.handoff.get("mount_path"), str):
        if mount_path.startswith("/home/"):
            login_name = mount_path.removeprefix("/home/")
    return home, image, validate_login_name(login_name)


def can_recover_volume(volume, *, busy):
    try:
        home, _, _ = recovery_inputs(volume, busy=busy)
        if home is None and not any(available_volume_pools(volume.node_id, volume.user.profile.home_size_gib)):
            return False
        resource_reservation_plan(volume.user, volume.node, None, RECOVERY_RESOURCES)
    except ValidationError:
        return False
    return True


@staff_only
@transaction.atomic
def recover_volume(actor, pk, duration_hours=4):
    if type(duration_hours) is not int or not 1 <= duration_hours <= 24:
        raise ValidationError(tr("Choose a recovery duration from 1 to 24 hours."), code="validation_error")
    candidate = find(VolumeAllocation.objects.only("user_id", "node_id"), pk=pk)
    # The owner lock serializes home allocation and unbound collection. The node lock
    # serializes capacity reservations and pool reports before we lock the volume rows.
    profile = UserProfile.objects.select_for_update().get(user_id=candidate.user_id)
    node = ComputeNode.objects.select_for_update().get(pk=candidate.node_id)
    volume = find(VolumeAllocation.objects.select_for_update(), pk=pk)
    volume.node = node
    home, image, login_name = recovery_inputs(volume, busy=volume_busy(volume), lock=True)
    source = volume.request
    now = timezone.now()
    sizes = {"home": home.size_gib if home else profile.home_size_gib, "work": volume.size_gib}
    reference = image.reference
    if re.fullmatch("sha256:[0-9a-f]{64}", image.digest):
        reference = reference.split("@")[0] + "@" + image.digest
    with override(profile.language or settings.LANGUAGE_CODE):
        purpose = tr("Recovery for work volume %(volume)s (task %(task)s)") % {
            "volume": volume.pk, "task": source.pk,
        }
    task = ResourceRequest(
        node=node, user=volume.user, image=image, image_reference=reference, login_name=login_name,
        purpose=purpose, mode="interactive",
        status="approved", reviewed_by=actor, review_reason="volume_recovery", reviewed_at=now,
        starts_at=now, ends_at=now + timedelta(hours=duration_hours), volume_sizes=sizes,
    )
    try:
        resources = reserve_resources(task.user, node, str(task.pk), RECOVERY_RESOURCES, enforce_quota=False)
    except ValidationError as exc:
        code = "resource_unavailable" if exc.code == "resource_not_requestable" else exc.code
        text = RESOURCE_ERRORS.get(code)
        if text is None:
            raise
        raise ValidationError(text, code=code) from exc
    if home is None:
        try:
            reserve_volume(task.user, sizes["home"], "home", node=node)
        except ValidationError as exc:
            raise ValidationError(
                tr("There is too little space to prepare the home volume on this server."),
                code="recovery_home_capacity_unavailable",
            ) from exc
    resources.update({
        key: sizes[row.resource.volume_kind]
        for key, row in definitions(node).items()
        if row.resource.accounting == "volume" and row.resource.volume_kind
    })
    task.resource_quantities = {key: str(amount) for key, amount in resources.items()}
    task.save()
    Workspace.objects.create(request=task, allocations={VOLUME_RECOVERY: True})
    volume.request, volume.retain_until, volume.notified_at = task, None, None
    # A canceled recovery can end before it starts. Preserve the retained attachment in that case too.
    volume.handoff.setdefault("metadata", {})["preserve_unbound"] = True
    volume.save(update_fields=["request", "retain_until", "notified_at", "handoff"])
    audit(
        actor, "volume_recovered", task.pk, work_volume_id=volume.pk, source=source.pk, node=node.name,
        username=task.user.username, size_gib=volume.size_gib, ends_at=task.ends_at,
    )
    return task
