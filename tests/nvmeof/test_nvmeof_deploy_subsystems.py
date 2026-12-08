"""Deploy NVMeoF gateways and create subsystems + listeners only.

No initiator connect, no IO, and no cleanup — intended for ESXi disconnected
deploy suites that leave the cluster running.

When suite config includes stretch ``location`` (or dc1/dc2 node lists), set
``ceph nvme-gw set-location`` so the cluster is ready for stretch namespaces.
"""

from ceph.ceph_admin.orch import Orch
from cli.ceph.nvme_gw import NvmeGw
from tests.nvmeof.workflows.gateway_entities import configure_gw_entities
from tests.nvmeof.workflows.nvme_service import NVMeService
from tests.nvmeof.workflows.nvme_utils import check_and_set_nvme_cli_image
from tests.nvmeof.workflows.stretch_ha import build_gw_location_map
from tests.rbd.rbd_utils import initial_rbd_config
from utility.log import Log

LOG = Log(__name__)


def _node_location_map(config):
    """Build node-id -> location from nested location.DC*.gw_nodes or dc1/dc2 lists."""
    loc_cfg = config.get("location") or {}
    node_to_loc = {}
    if loc_cfg:
        for loc_name, loc_data in loc_cfg.items():
            nodes = (
                loc_data.get("gw_nodes", loc_data)
                if isinstance(loc_data, dict)
                else loc_data
            )
            for node in nodes or []:
                node_to_loc[node] = loc_name
        return node_to_loc
    if not (
        config.get("dc1_nodes")
        or config.get("dc2_nodes")
        or config.get("set_gw_locations")
    ):
        return {}
    dc1 = config.get("dc1_nodes", ["node3", "node4", "node5"])
    dc2 = config.get("dc2_nodes", ["node7", "node8", "node9"])
    loc_dc1 = config.get("location_dc1", "DC1")
    loc_dc2 = config.get("location_dc2", "DC2")
    for node in dc1:
        node_to_loc[node] = loc_dc1
    for node in dc2:
        node_to_loc[node] = loc_dc2
    return node_to_loc


def _set_gateway_locations(ceph_cluster, nvme_service, config):
    """Apply stretch GW locations via ``ceph nvme-gw set-location``."""
    node_to_loc = _node_location_map(config)
    if not node_to_loc:
        return
    gw_location_map = build_gw_location_map(nvme_service.gateways, node_to_loc)
    if not gw_location_map:
        raise RuntimeError(
            f"Could not map any gateways to locations from config: {node_to_loc}"
        )
    orch = Orch(ceph_cluster, **{})
    nvme_gw = NvmeGw(orch.installer, "ceph")
    pool = nvme_service.nvme_metadata_pool
    group = nvme_service.group
    for gw_id, loc in gw_location_map.items():
        LOG.info("Setting gateway location %s -> %s", gw_id, loc)
        nvme_gw.set_location(gw_id, pool, group, loc)
    LOG.info("Stretch NVMe gateway locations set: %s", gw_location_map)


def run(ceph_cluster, **kwargs) -> int:
    """Configure NVMeoF entities from suite config and exit without teardown."""
    config = kwargs["config"]
    rbd_obj = initial_rbd_config(**kwargs)["rbd_reppool"]
    custom_config = kwargs.get("test_data", {}).get("custom-config")
    check_and_set_nvme_cli_image(ceph_cluster, config=custom_config)

    try:
        nvme_service = NVMeService(config, ceph_cluster)
        if config.get("install"):
            nvme_service.deploy()
        nvme_service.init_gateways()
        if config.get("subsystems"):
            configure_gw_entities(
                nvme_service, rbd_obj=rbd_obj, cluster=ceph_cluster
            )
        _set_gateway_locations(ceph_cluster, nvme_service, config)
        LOG.info("NVMeoF subsystems/listeners configured; skipping cleanup")
        return 0
    except Exception as err:  # noqa: BLE001
        LOG.error(err)
        return 1
