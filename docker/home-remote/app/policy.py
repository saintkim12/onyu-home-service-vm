import re

from .config import HOST_ENDPOINTS, PROTECTED_CONTAINERS, SELF_CONTAINER, SELF_STACK

ENDPOINT_HOST = {eid: host for host, eid in HOST_ENDPOINTS.items()}
CONTAINER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
CONTAINER_VERBS = {"container.restart": "restart", "container.stop": "stop", "container.start": "start"}


def allowed_container_actions(name):
    if name == SELF_CONTAINER:
        return ["container.restart"]
    if name in PROTECTED_CONTAINERS:
        return ["container.restart", "container.start"]
    return ["container.restart", "container.stop", "container.start"]


def can_redeploy(stack_name, git_url, status, endpoint_id):
    return (
        stack_name != SELF_STACK
        and endpoint_id in ENDPOINT_HOST
        and bool(git_url)
        and status == 1
    )
