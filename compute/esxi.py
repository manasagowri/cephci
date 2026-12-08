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
from pathlib import Path
from typing import List, Optional

import paramiko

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
DEFAULT_DEPLOY_KEY = "~/.ssh/id_ed25519_esxi_deploy"
IP_WAIT_ATTEMPTS = 90
IP_WAIT_INTERVAL = 10
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


def ensure_deploy_key(private_key_path: str | None = None) -> str:
    """Return a private key path, generating an ed25519 deploy key if needed."""
    path = expanduser(private_key_path or DEFAULT_DEPLOY_KEY)
    pub = f"{path}.pub"
    if not os.path.exists(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-f",
                path,
                "-C",
                "cephci-esxi-deploy",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        LOG.info("Created ESXi deploy key at %s", path)
    if not os.path.exists(pub):
        out = subprocess.run(
            ["ssh-keygen", "-y", "-f", path],
            check=True,
            capture_output=True,
            text=True,
        )
        Path(pub).write_text(out.stdout.strip() + "\n")
    return path


def _ssh_exec_checked(client: paramiko.SSHClient, cmd: str) -> str:
    """Run ``cmd`` over an open Paramiko client and require exit status 0."""
    _stdin, stdout, stderr = client.exec_command(cmd)
    rc = stdout.channel.recv_exit_status()
    out = stdout.read().decode(errors="replace")
    err = stderr.read().decode(errors="replace")
    if rc != 0:
        raise EsxiPlanError(f"Remote command failed (rc={rc}): {cmd}\n{err or out}")
    return out


def authorize_key_with_password(
    ip: str,
    password: str,
    public_key: str,
    username: str = "root",
    timeout: int = 120,
) -> None:
    """Install ``public_key`` for root and cephuser using password auth once.

    CephCI SSH is key-only after this; password is only for first access to
    templates that ship without the runner's authorized_keys.
    """
    key = public_key.strip()
    end = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < end:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                hostname=ip,
                username=username,
                password=password,
                allow_agent=False,
                look_for_keys=False,
                timeout=15,
            )
            # Single script: root key + cephuser account/key, then verify.
            cmd = f"""set -euo pipefail
KEY={json.dumps(key)}
mkdir -p /root/.ssh && chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
grep -qxF "$KEY" /root/.ssh/authorized_keys || echo "$KEY" >> /root/.ssh/authorized_keys
id -u cephuser >/dev/null 2>&1 || useradd -m -s /bin/bash cephuser
mkdir -p /home/cephuser
install -d -m 700 -o cephuser -g cephuser /home/cephuser/.ssh
touch /home/cephuser/.ssh/authorized_keys
chmod 600 /home/cephuser/.ssh/authorized_keys
chown cephuser:cephuser /home/cephuser/.ssh/authorized_keys
grep -qxF "$KEY" /home/cephuser/.ssh/authorized_keys || echo "$KEY" >> /home/cephuser/.ssh/authorized_keys
chown -R cephuser:cephuser /home/cephuser/.ssh
echo 'cephuser ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/cephuser
chmod 440 /etc/sudoers.d/cephuser
grep -qxF "$KEY" /root/.ssh/authorized_keys
grep -qxF "$KEY" /home/cephuser/.ssh/authorized_keys
test -d /home/cephuser/.ssh
"""
            _ssh_exec_checked(client, cmd)
            LOG.info(
                "Authorized deploy key for root and cephuser on %s via password bootstrap",
                ip,
            )
            return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            LOG.warning("Password bootstrap SSH to %s failed: %s", ip, exc)
            time.sleep(5)
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    raise EsxiPlanError(
        f"Could not authorize SSH key on {ip} with ESXI_ROOT_PASSWORD: {last_err}"
    )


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


# Management addresses for the private lab. Short names resolve to VLAN IPs
# that do not serve the vSphere API.
CALI_MGMT_IP = {
    "cali021": "10.64.0.180",
    "cali022": "10.64.0.181",
    "cali023": "10.64.0.182",
    "cali024": "10.64.0.183",
    "cali025": "10.64.0.184",
    "cali026": "10.64.0.185",
    "cali027": "10.64.0.186",
}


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


def placement_host(esxi_host: str) -> str:
    """Return the ESXi management address govc -host should use."""
    raw = (esxi_host or "").strip()
    return CALI_MGMT_IP.get(raw.lower(), raw)


def api_endpoint() -> tuple[str, str | None]:
    """vCenter API from GOVC_URL. Placement host is not the API endpoint."""
    raw = os.environ.get("GOVC_URL", "").strip()
    if not raw:
        raise EsxiPlanError(
            "Set GOVC_URL to the vCenter address (for example 10.64.0.250)"
        )
    return govc_url(raw), None


def clone_commands(
    name: str,
    template: str,
    vcpu: int,
    memory_mb: int,
    volume_count: int,
    volume_size_gb: int,
    datastore: str,
    host: str | None = None,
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

    clone = [
        "govc",
        "vm.clone",
        f"-vm={template_name}",
        f"-ds={store}",
        "-on=false",
        f"-c={vcpu}",
        f"-m={memory_mb}",
        f"-net={PORT_GROUP}",
    ]
    if host:
        clone.append(f"-host={placement_host(host)}")
    clone.append(guest)
    commands = [clone]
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
    # Customize resets the NIC to disconnected. Connect after customize and
    # again after power-on so DHCP can answer.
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
    commands.append(["govc", "device.connect", f"-vm={guest}", "ethernet-0"])
    commands.append(["govc", "vm.power", "-on", guest])
    commands.append(["govc", "device.connect", f"-vm={guest}", "ethernet-0"])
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
    """Return the vCenter API URL. esxi_host is placement, not the API."""
    _ = esxi_host
    return api_endpoint()


def wait_for_private_ip(name: str, env: dict) -> str:
    LOG.info("Waiting for a %s DHCP address on %s", PORT_GROUP, name)
    for attempt in range(IP_WAIT_ATTEMPTS):
        try:
            output = run_govc(
                ["govc", "vm.ip", "-wait=5s", "-a", "-v4", name],
                env,
                check=False,
            )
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
        self.private_key = expanduser(
            params.get("root_private_key") or ensure_deploy_key()
        )
        password = (
            params.get("root_password")
            or os.environ.get("ESXI_ROOT_PASSWORD")
            or os.environ.get("TEMPLATE_ROOT_PASSWORD")
        )
        if password:
            pub = Path(f"{self.private_key}.pub")
            if not pub.exists():
                ensure_deploy_key(self.private_key)
            authorize_key_with_password(
                self.params.get("ip"),
                password,
                pub.read_text().strip(),
            )
        elif not os.path.exists(self.private_key):
            raise ResourceNotFoundError(
                f"No SSH key at {self.private_key} for ESXi node "
                f"{self.params.get('ip')}. Set ESXI_ROOT_PASSWORD to bootstrap "
                f"keys onto the guest, or point private_key at an authorized key."
            )
        self.root_connection = SSHConnectionManager(
            self.params.get("ip"),
            "root",
            look_for_keys=True,
            private_key_file_path=self.private_key,
        )
        self.rssh = self.root_connection.get_client
        # Password bootstrap already installs cephuser's key; re-verify over
        # root key auth and repair if the guest raced during first boot.
        self._ensure_cephuser()
        _ssh_exec_checked(self.rssh(), "touch /ceph-qa-ready")

    def _ensure_cephuser(self, name: str = "cephuser", attempts: int = 5) -> None:
        """Create cephuser if needed and always authorize the deploy key.

        Paramiko ``exec_command`` does not raise on non-zero exit; always check
        ``recv_exit_status`` and verify the authorized_keys file exists.
        """
        pub = Path(f"{self.private_key}.pub")
        if not pub.exists():
            ensure_deploy_key(self.private_key)
        key = pub.read_text().strip()
        LOG.info("Ensuring %s account and deploy key on %s", name, self.ip_address)
        cmd = f"""set -euo pipefail
KEY={json.dumps(key)}
id -u {name} >/dev/null 2>&1 || useradd -m -s /bin/bash {name}
mkdir -p /home/{name}
install -d -m 700 -o {name} -g {name} /home/{name}/.ssh
touch /home/{name}/.ssh/authorized_keys
chmod 600 /home/{name}/.ssh/authorized_keys
chown {name}:{name} /home/{name}/.ssh/authorized_keys
grep -qxF "$KEY" /home/{name}/.ssh/authorized_keys || echo "$KEY" >> /home/{name}/.ssh/authorized_keys
chown -R {name}:{name} /home/{name}/.ssh
echo '{name} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/{name}
chmod 440 /etc/sudoers.d/{name}
test -s /home/{name}/.ssh/authorized_keys
grep -qxF "$KEY" /home/{name}/.ssh/authorized_keys
"""
        last_err: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                _ssh_exec_checked(self.rssh(), cmd)
                return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                LOG.warning(
                    "cephuser key install on %s failed (attempt %s/%s): %s",
                    self.ip_address,
                    attempt,
                    attempts,
                    exc,
                )
                time.sleep(3)
        raise EsxiPlanError(
            f"Failed to install deploy key for {name} on {self.ip_address}: {last_err}"
        )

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
        host=esxi_host,
    ):
        run_govc(command, env)
    return wait_for_private_ip(name, env)


def discover_cephprireg_private_ip() -> str:
    """Discover this host's 172.16.200 address (registry / jump).

    Unlike guest DHCP checks, the registry may use any address on the
    private subnet (cephprireg is typically 172.16.200.2).
    """
    override = os.environ.get("CEPHPRIREG_PRIVATE_IP", "").strip()
    if override:
        return override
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
            if ip.startswith(PRIVATE_PREFIX) and not ip.endswith(".0"):
                return ip
    raise ConfigError(
        "Could not discover cephprireg private IP on 172.16.200.0/24. "
        "Set CEPHPRIREG_PRIVATE_IP."
    )
