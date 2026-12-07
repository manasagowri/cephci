"""ESXi / govc private-lab cloud provider for disconnected Ceph installs.

Creates guests on PG-Private-Lab (172.16.200.0/24) via govc. Intended to run
from cephprireg (10.64.0.248). Clone command patterns follow
ceph-plugin-automation lab_plan.clone_commands.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from copy import deepcopy
from os.path import expanduser
from typing import List, Optional

from ceph.ceph import SSHConnectionManager
from cli.exceptions import ConfigError, ResourceNotFoundError
from utility.log import Log

LOG = Log(__name__)

PORT_GROUP = "PG-Private-Lab"
PRIVATE_PREFIX = "172.16.200."
PRIVATE_LAST_MIN = 51
PRIVATE_LAST_MAX = 200
VCENTER_CLONE_ON_HOST = "10.64.0.252"
DEFAULT_SUBNET = "172.16.200.0/24"
IP_WAIT_ATTEMPTS = 90
IP_WAIT_INTERVAL = 10
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class EsxiPlanError(ValueError):
    """Requested ESXi lab action cannot be planned or executed."""


def validate_guest_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise EsxiPlanError(f"Invalid guest name: {name!r}")
    return name


def govc_url(host: str) -> str:
    raw = (host or "").strip()
    if not raw:
        raise EsxiPlanError("ESXi / vCenter address is required")
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return f"https://{raw}/sdk"


def vcenter_host(vcenter: str) -> str:
    raw = (vcenter or "").strip()
    if raw.startswith("https://"):
        raw = raw[len("https://") :]
    elif raw.startswith("http://"):
        raw = raw[len("http://") :]
    return raw.split("/")[0].split(":")[0]


def govc_env(url: str, username: str | None = None) -> dict:
    password = os.environ.get("GOVC_PASSWORD") or os.environ.get("SSHPASS")
    if not password:
        raise EsxiPlanError("Set GOVC_PASSWORD or SSHPASS before creating VMs")
    env = os.environ.copy()
    env["GOVC_URL"] = url
    env["GOVC_USERNAME"] = username or os.environ.get(
        "GOVC_USERNAME", "administrator@vsphere.local"
    )
    env["GOVC_PASSWORD"] = password
    env["GOVC_INSECURE"] = "1"
    return env


def clone_commands(
    name: str,
    template: str,
    vcpu: int,
    memory_mb: int,
    volume_count: int,
    volume_size_gb: int,
    datastore: str,
) -> list[list[str]]:
    """govc commands to clone one guest. Never customizes a password."""
    guest = validate_guest_name(name)
    template_name = validate_guest_name(template)
    store = (datastore or "").strip()
    if not store:
        raise EsxiPlanError("A datastore is required")
    if vcpu < 1 or memory_mb < 512:
        raise EsxiPlanError("vCPU and memory are too small")
    if volume_count < 0:
        raise EsxiPlanError("Volume count cannot be negative")
    if volume_count and volume_size_gb < 1:
        raise EsxiPlanError("Volume size must be at least 1 GB")

    commands = [
        [
            "govc",
            "vm.clone",
            f"-vm={template_name}",
            f"-ds={store}",
            "-on=false",
            f"-c={vcpu}",
            f"-m={memory_mb}",
            f"-net={PORT_GROUP}",
            guest,
        ],
    ]
    for index in range(volume_count):
        commands.append(
            [
                "govc",
                "vm.disk.create",
                f"-vm={guest}",
                f"-ds={store}",
                f"-name={guest}/data{index + 1}",
                f"-size={volume_size_gb}G",
            ]
        )
    commands.append(
        [
            "govc",
            "vm.network.change",
            f"-vm={guest}",
            f"-net={PORT_GROUP}",
            "ethernet-0",
        ]
    )
    commands.append(["govc", "device.connect", f"-vm={guest}", "ethernet-0"])
    commands.append(
        [
            "govc",
            "vm.customize",
            f"-vm={guest}",
            "-name",
            guest,
            "-ip",
            "dhcp",
        ]
    )
    commands.append(["govc", "vm.power", "-on", guest])
    return commands


def acceptable_private_ip(addresses: list[str]) -> str | None:
    """Return the lab DHCP address, or raise if a 10.64 address was offered."""
    private = None
    saw_lab_net = False
    for raw in addresses:
        ip = raw.strip()
        if not ip:
            continue
        if ip.startswith("10.64."):
            saw_lab_net = True
            continue
        parts = ip.split(".")
        if len(parts) == 4 and ip.startswith(PRIVATE_PREFIX):
            try:
                last = int(parts[3])
            except ValueError:
                continue
            if PRIVATE_LAST_MIN <= last <= PRIVATE_LAST_MAX:
                private = ip
    if private:
        return private
    if saw_lab_net:
        raise EsxiPlanError(
            "Guest received a 10.64 address on PG-Private-Lab. "
            "Another DHCP server answered."
        )
    return None


def hosts_disconnected(payload: object) -> bool:
    states: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "connectionState" in node:
                states.append(str(node["connectionState"]).lower())
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    if not states:
        return False
    return all(state != "connected" for state in states)


def run_govc(cmd: list[str], env: dict, check: bool = True) -> str:
    LOG.info("govc: %s", " ".join(cmd))
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise EsxiPlanError(
            f"{' '.join(cmd)} failed ({proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return (proc.stdout or "").strip()


def resolve_clone_url(esxi_host: str) -> tuple[str, str | None]:
    """Return (GOVC_URL, optional ESXi username override).

    When conf points at the lab vCenter and hosts are disconnected, clone
    directly on the ESXi host (ESXI_URL or the conf esxi_host itself).
    """
    url = govc_url(esxi_host)
    if vcenter_host(esxi_host) != VCENTER_CLONE_ON_HOST:
        return url, None

    try:
        env = govc_env(url)
        payload = json.loads(run_govc(["govc", "host.info", "-json"], env) or "{}")
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Could not read host connection state: %s", exc)
        return url, None

    if not hosts_disconnected(payload):
        return url, None

    fallback = os.environ.get("ESXI_URL", "").strip() or esxi_host
    LOG.info(
        "Cloning on ESXi host %s because vCenter hosts are disconnected",
        fallback,
    )
    return govc_url(fallback), os.environ.get("ESXI_USERNAME", "root")


def wait_for_private_ip(name: str, env: dict) -> str:
    LOG.info("Waiting for a %s DHCP address on %s", PORT_GROUP, name)
    for attempt in range(IP_WAIT_ATTEMPTS):
        try:
            output = run_govc(["govc", "vm.ip", "-a", "-v4", name], env, check=False)
        except EsxiPlanError:
            output = ""
        addresses = output.split()
        if addresses:
            chosen = acceptable_private_ip(addresses)
            if chosen:
                return chosen
        LOG.info(
            "No 172.16.200.51-200 address yet for %s (attempt %s)",
            name,
            attempt + 1,
        )
        time.sleep(IP_WAIT_INTERVAL)
    raise EsxiPlanError(f"Timed out waiting for a private address on {name}")


def destroy_vms_matching(pattern: str, esxi_host: str) -> int:
    """Destroy powered-on/off VMs whose name contains pattern. Returns count."""
    url, username = resolve_clone_url(esxi_host)
    env = govc_env(url, username)
    listing = run_govc(["govc", "ls", "vm/*"], env, check=False)
    destroyed = 0
    for line in listing.splitlines():
        path = line.strip()
        if not path:
            continue
        vm_name = path.rsplit("/", 1)[-1]
        if pattern not in vm_name:
            continue
        LOG.info("Destroying ESXi VM %s", vm_name)
        run_govc(["govc", "vm.destroy", vm_name], env, check=False)
        destroyed += 1
    return destroyed


class CephEsxiNode:
    """Represent a private-lab ESXi guest after clone + DHCP."""

    def __init__(self, **params) -> None:
        self._roles: list = list()
        self.osd_scenario: Optional[int] = None
        self.keypair: Optional[str] = None
        self.params = params
        self.location = params.get("location")
        self.private_key = params.get("root_private_key")
        if not self.private_key:
            raise ResourceNotFoundError(
                f"No 'root_private_key' configured for ESXi node "
                f"{self.params.get('ip')}. Set cluster/node root_private_key "
                f"or ESXI_ROOT_KEY."
            )
        self.private_key = expanduser(self.private_key)
        self.root_connection = SSHConnectionManager(
            self.params.get("ip"),
            "root",
            look_for_keys=True,
            private_key_file_path=self.private_key,
        )
        self.rssh = self.root_connection.get_client
        try:
            _, _out, err = self.rssh().exec_command(command="id -u cephuser")
            if err.readlines():
                self._create_user(name="cephuser")
            else:
                LOG.debug("Reusing existing user account of cephuser.")
        except BaseException:  # noqa: BLE001
            self._create_user(name="cephuser")

        self.rssh().exec_command(
            'echo "cephuser ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/cephuser'
        )
        self.rssh().exec_command(command="touch /ceph-qa-ready")

    def _create_user(self, name: str = "cephuser") -> None:
        LOG.info("Creating user account with %s ...", name)
        self.rssh().exec_command(command=f"useradd {name}")
        key_file = "~/.ssh/authorized_keys"
        create_dir = f"install -d -m 700  -o {name} -g {name} /home/{name}/.ssh"
        copy_file = f"install -m 600 -o {name} -g {name} {key_file} /home/{name}/.ssh/"
        bash_script = f"if [ -f {key_file} ] ; then {create_dir}; {copy_file} ; fi"
        self.rssh().exec_command(command=f"chown {name}:{name} /home/{name}")
        self.rssh().exec_command(command=bash_script)

    def shutdown(self, wait: bool = False) -> None:
        raise NotImplementedError("ESXi node shutdown is not implemented.")

    def power_on(self) -> None:
        raise NotImplementedError("ESXi node power on is not implemented.")

    @property
    def ip_address(self) -> str:
        return self.params.get("ip")

    @property
    def node_type(self) -> str:
        return "esxi"

    @property
    def hostname(self) -> str:
        return self.params.get("hostname")

    @property
    def volumes(self):
        return self.params.get("volumes", [])

    @property
    def no_of_volumes(self) -> int:
        return len(self.volumes) if self.volumes else 0

    @property
    def subnet(self) -> str:
        return self.params.get("subnet") or DEFAULT_SUBNET

    @property
    def role(self) -> List:
        return self._roles

    @role.setter
    def role(self, roles: list) -> None:
        self._roles = deepcopy(roles)

    @property
    def shortname(self) -> str:
        return self.hostname.split(".")[0]

    @property
    def id(self):
        return self.params.get("id")


def create_esxi_vm(
    name: str,
    esxi_host: str,
    template: str,
    datastore: str,
    vcpu: int,
    memory_mb: int,
    volume_count: int,
    volume_size_gb: int,
) -> str:
    """Clone, customize, power on, and return private IP."""
    url, username = resolve_clone_url(esxi_host)
    env = govc_env(url, username)
    for command in clone_commands(
        name,
        template,
        vcpu,
        memory_mb,
        volume_count,
        volume_size_gb,
        datastore,
    ):
        run_govc(command, env)
    return wait_for_private_ip(name, env)


def discover_cephprireg_private_ip() -> str:
    """Discover this host's 172.16.200 address (registry / jump)."""
    proc = subprocess.run(
        ["ip", "-4", "-o", "addr", "show"],
        capture_output=True,
        text=True,
        check=False,
    )
    for line in (proc.stdout or "").splitlines():
        for token in line.split():
            if "/" not in token:
                continue
            ip = token.split("/", 1)[0]
            if acceptable_private_ip([ip]):
                return ip
    override = os.environ.get("CEPHPRIREG_PRIVATE_IP", "").strip()
    if override:
        return override
    raise ConfigError(
        "Could not discover cephprireg private IP on 172.16.200.0/24. "
        "Set CEPHPRIREG_PRIVATE_IP."
    )
