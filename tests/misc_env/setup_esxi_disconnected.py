"""Prepare ESXi private-lab guests for disconnected Ceph bootstrap.

Configures /etc/hosts, private-registry login, optional yum mirror, and IBM
license acceptance on all cluster nodes. Expects run.py --cloud esxi to have
already mirrored images and populated test_data['esxi_disconnected'].
"""

from cephci.utils.esxi_disconnected import configure_guest_for_private_registry
from utility.log import Log

LOG = Log(__name__)


def run(**kw):
    """Configure guests for private registry / yum mirror access."""
    ceph_cluster = kw["ceph_cluster"]
    test_data = kw.get("test_data") or {}
    config = kw.get("config") or {}
    info = test_data.get("esxi_disconnected") or config.get("esxi_disconnected")
    if not info:
        raise RuntimeError(
            "esxi_disconnected metadata missing. Run with --cloud esxi so "
            "run.py mirrors images and injects registry details."
        )

    registry_host = info["cephprireg_private_ip"]
    registry_port = info.get("registry_port", "5000")
    username = info["registry_username"]
    password = info["registry_password"]
    yum_repo_base = (
        config.get("yum_repo_base")
        or info.get("yum_repo_base")
        or test_data.get("yum_repo_base")
    )

    host_map = {node.hostname: node.ip_address for node in ceph_cluster}
    for node in ceph_cluster:
        LOG.info("Configuring disconnected access on %s", node.hostname)
        configure_guest_for_private_registry(
            node,
            registry_host=registry_host,
            registry_port=registry_port,
            registry_username=username,
            registry_password=password,
            yum_repo_base=yum_repo_base,
            host_map=host_map,
        )
    return 0
