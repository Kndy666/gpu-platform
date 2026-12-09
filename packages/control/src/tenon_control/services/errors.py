"""Resolve structured execution errors for the selected user language."""

import json
from django.utils.translation import gettext as _, get_language
from tenon_contracts.texts import LocalizedText


NODE_ERRORS = {
    "command.invalid": LocalizedText(
        en="The operation request contains invalid parameters.", zh_hans="操作请求包含无效参数。",
    ),
    "command.failed": LocalizedText(
        en="The node could not complete this operation. Check the execution logs for details.",
        zh_hans="节点未能完成此操作，请查看执行日志了解详情。",
    ),
    "operation.pending": LocalizedText(
        en="The operation is still in progress. Check back shortly.",
        zh_hans="操作正在进行中，请稍后查看。",
    ),
    "storage.resize_insufficient_space": LocalizedText(
        en="The existing data does not fit in the requested volume capacity.",
        zh_hans="现有数据超出目标存储卷的容量。",
    ),
    "storage.copy_failed": LocalizedText(
        en="The volume copy failed.", zh_hans="存储卷复制失败。",
    ),
    "storage.capacity_unavailable": LocalizedText(
        en="There is not enough available space for this volume.", zh_hans="可用空间不足，无法分配此存储卷。",
    ),
    "task.unavailable": LocalizedText(
        en="The requested task is unavailable.", zh_hans="所请求的任务不可用。",
    ),
    "task.conflict": LocalizedText(
        en="A task with this ID already exists with a different configuration.",
        zh_hans="该任务已存在，且配置与本次请求不一致。",
    ),
    "task.wrong_node": LocalizedText(
        en="This task belongs to another node.", zh_hans="此任务属于其他节点。",
    ),
    "image.unavailable": LocalizedText(
        en="This image is unavailable. Choose another image from the catalog.",
        zh_hans="此镜像不可用，请从目录中选择其他镜像。",
    ),
    "image.wrong_node": LocalizedText(
        en="This image belongs to another node.", zh_hans="此镜像属于其他节点。",
    ),
    "image.architecture_mismatch": LocalizedText(
        en="This image cannot run on the target node's CPU architecture.",
        zh_hans="此镜像与目标节点的 CPU 架构不兼容。",
    ),
    "build.conflict": LocalizedText(
        en="A build with this ID already exists with a different configuration.",
        zh_hans="该构建已存在，且配置与本次请求不一致。",
    ),
    "peer.unavailable": LocalizedText(
        en="Direct SSH between dev environments is unavailable.",
        zh_hans="开发环境间的直连 SSH 暂不可用。",
    ),
    "datasets.not_directory": LocalizedText(
        en="The requested dataset item is a file.", zh_hans="所请求的数据集条目是文件。",
    ),
    "datasets.item_unavailable": LocalizedText(
        en="The requested dataset item is unavailable.", zh_hans="所请求的数据集条目不可用。",
    ),
    "datasets.source_changed": LocalizedText(
        en="The source dataset file changed during sync. Retry the sync.",
        zh_hans="源数据集文件在同步过程中发生了变化，请重新同步。",
    ),
}


def message(code, node=None, parameters=None):
    if code in NODE_ERRORS:
        return NODE_ERRORS[code].resolve(get_language() or "en")
    known = {
        "feature_disabled": _("This server does not offer this feature. Choose a server that supports it."),
        "node_unavailable": _("This server is unavailable. Select another server or try again later."),
        "volume_discard_pending": _("The server is checking whether this volume has backing storage."),
        "volume_not_resizable": _("Only bound home volumes with a usable storage attachment can be resized."),
        "volume_resize_pending": _("The home volume is being resized. Wait for resizing to finish."),
        "volume_resize_invalid_size": _("Enter a whole number of GiB greater than zero."),
        "volume_resize_same_size": _("Choose a capacity different from the current volume capacity."),
        "volume_resize_in_use": _("Stop the volume's tasks and wait for cleanup and snapshots to finish before shrinking it."),
        "volume_resize_dispatching": _("Wait for the volume's pending tasks to start or cancel them before expanding it."),
        "volume_resize_pool_unavailable": _("The current storage pool is unavailable or its capacity report is out of date."),
        "volume_resize_capacity_unavailable": _("There is too little available space to resize this volume."),
        "image_quota_exceeded": _("There is too little image space left. Delete unused images or ask an administrator to increase the quota."),
        "image_architecture_mismatch": _("This image cannot run on the destination server. Choose a server with a matching architecture."),
        "image_unavailable": _("This image is unavailable. Choose another image from the catalog."),
        "bandwidth_invalid": _("Bandwidth must be zero or greater."),
        "sync_conflicting_request": _("Wait for the current image copy to finish before changing its sharing mode."),
        "sync_target_is_source": _("Choose a destination server different from the source."),
        "dataset_path_invalid": _("Enter a path relative to the shared datasets folder."),
        "sync_failed": _("The copy failed. Check the source and destination servers, then retry synchronization."),
        "sync_size_exceeded": _("The copy needs more space than requested. Check the image size and available space before retrying."),
        "sync_delivery_uncertain": _("The destination server is checking the copy. Check synchronization progress again shortly."),
        "task_canceled": _("Task canceled."),
        "build_result_missing_image": _("The build finished without an image. Check the build log before retrying."),
    }
    if code in known:
        return known[code]
    for module in node.capabilities.get("modules", []) if node else []:
        text = module.get("texts", {}).get(code)
        if text:
            return (
                LocalizedText.model_validate(text)
                .resolve(get_language() or "en")
                .format(**(parameters or {}))
            )
    return _("The operation failed. Review the execution logs for details.")


def execution_error(value, node=None):
    if not value:
        return ""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return message(value, node)
    else:
        parsed = value
    if isinstance(parsed, dict) and "code" in parsed:
        return message(parsed["code"], node, parsed.get("parameters"))
    return message("", node)
