"""Hold login routes while reconciling their durable workspace records."""

from contextlib import ExitStack
from dataclasses import dataclass

from tenon_contracts.slots.entry import Entry
from tenon_control.core.tasks.models import Workspace


@dataclass
class Route:
    module: Entry
    stack: ExitStack
    signature: tuple


class Links:
    def __init__(self, gateway):
        self.gateway = gateway
        self.active: dict[str, Route] = {}

    def remove(self, key):
        route = self.active.pop(key)
        try:
            route.module.close(key)
        finally:
            try:
                route.stack.close()
            finally:
                Workspace.objects.filter(pk=key).update(connection={})

    def tick(self):
        eligible = Workspace.objects.filter(
            request__status="running", cleanup_complete=False, node_port__isnull=False,
            stop_requested=False, ended_at__isnull=True,
        )
        workspaces = list(eligible.select_related("request__node", "request__user"))
        wanted = {str(row.pk) for row in workspaces}
        for key in set(self.active) - wanted:
            self.remove(key)
        failures = []
        for workspace in workspaces:
            key, node = str(workspace.pk), workspace.request.node
            signature = (node.name, workspace.node_port, workspace.ssh_port, workspace.request.login_user)
            current = self.active.get(key)
            if current and current.signature == signature:
                continue
            if current:
                self.remove(key)
            stack = ExitStack()
            entry = None
            try:
                transport = self.gateway.module(node, "transport")
                forward = stack.enter_context(
                    transport.open_port(self.gateway.endpoint(node), workspace.node_port)
                )
                entry = self.gateway.module(node, "entry")
                address = entry.open(key, workspace.request.login_user, forward, workspace.ssh_port)
                updated = eligible.filter(
                    pk=workspace.pk, request__node__name=node.name, node_port=workspace.node_port,
                    ssh_port=workspace.ssh_port, request__login_name=workspace.request.login_name,
                    request__user__username=workspace.request.user.username,
                ).update(connection=address.model_dump(mode="json"))
                if updated:
                    self.active[key] = Route(entry, stack, signature)
                else:
                    entry.close(key)
                    stack.close()
            except Exception as exc:
                Workspace.objects.filter(pk=workspace.pk).update(connection={})
                try:
                    if entry is not None:
                        entry.close(key)
                finally:
                    stack.close()
                failures.append(exc)
        if failures:
            raise failures[0]

    def close(self):
        for key in list(self.active):
            self.remove(key)
