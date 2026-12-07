"""Deploy NVMeoF gateways and create subsystems + listeners only.

No initiator connect, no IO, and no cleanup — intended for ESXi disconnected
deploy suites that leave the cluster running.
"""

from tests.nvmeof.workflows.gateway_entities import configure_gw_entities
from tests.nvmeof.workflows.nvme_service import NVMeService
from tests.nvmeof.workflows.nvme_utils import check_and_set_nvme_cli_image
from tests.rbd.rbd_utils import initial_rbd_config
from utility.log import Log

LOG = Log(__name__)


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
        LOG.info("NVMeoF subsystems/listeners configured; skipping cleanup")
        return 0
    except Exception as err:  # noqa: BLE001
        LOG.error(err)
        return 1
