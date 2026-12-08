"""Disconnected image/repo mirroring for ESXi private-lab runs on cephprireg.

Runs on 10.64.0.248. Mirrors container images selected by run.py build options
into the local private registry and prepares cluster guests to use that
registry and an optional HTTP yum/dnf mirror.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional

from compute.esxi import discover_cephprireg_private_ip
from utility.log import Log

LOG = Log(__name__)

DEFAULT_REGISTRY_PORT = "5000"
DEFAULT_DOCKER_REGISTRY_IMAGE = "registry.redhat.io/rhel8/registry:2"


def _redact_cmd(cmd: list[str]) -> str:
    """Join a command for logs with credential flags masked."""
    redacted: list[str] = []
    hide_next = False
    for part in cmd:
        if hide_next:
            redacted.append("<masked>")
            hide_next = False
            continue
        if part in {"--dest-creds", "--src-creds", "--password", "-p"}:
            redacted.append(part)
            hide_next = True
            continue
        if part.startswith(("--dest-creds=", "--src-creds=", "--password=")):
            key, _, _val = part.partition("=")
            redacted.append(f"{key}=<masked>")
            continue
        redacted.append(part)
    return " ".join(redacted)


def _run(cmd: list[str], check: bool = True, env: Optional[dict] = None) -> str:
    LOG.info("exec: %s", _redact_cmd(cmd))
    proc = subprocess.run(
        cmd, capture_output=True, text=True, check=False, env=env or os.environ.copy()
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {_redact_cmd(cmd)}\n"
            f"{proc.stderr or proc.stdout}"
        )
    return (proc.stdout or "").strip()


def resolve_images_to_mirror(
    docker_registry: Optional[str],
    docker_image: Optional[str],
    docker_tag: Optional[str],
    extra_images: Optional[Iterable[str]] = None,
) -> List[str]:
    """Build the list of images to mirror from run.py options + env."""
    images: list[str] = []
    if docker_registry and docker_image:
        tag = docker_tag or "latest"
        images.append(f"{docker_registry}/{docker_image}:{tag}")

    env_images = os.environ.get("IMAGES")
    if env_images:
        try:
            parsed = json.loads(env_images)
            if isinstance(parsed, list):
                images.extend(str(i) for i in parsed)
            else:
                images.append(str(parsed))
        except json.JSONDecodeError:
            images.extend(i.strip() for i in env_images.split(",") if i.strip())

    if extra_images:
        images.extend(str(i) for i in extra_images)

    # Preserve order, drop empties/dupes
    seen = set()
    ordered = []
    for image in images:
        image = (image or "").strip()
        if not image or image in seen:
            continue
        seen.add(image)
        ordered.append(image)
    if not ordered:
        raise RuntimeError(
            "No images to mirror. Pass --docker-registry/--docker-image/--docker-tag "
            "or set IMAGES."
        )
    return ordered


def mirror_images_to_local_registry(
    images: List[str],
    dest_registry: Optional[str] = None,
    dest_port: str = DEFAULT_REGISTRY_PORT,
    src_username: Optional[str] = None,
    src_password: Optional[str] = None,
    dest_username: Optional[str] = None,
    dest_password: Optional[str] = None,
) -> dict:
    """Copy images into the local private registry with skopeo.

    Returns dict with registry_host, registry_url, images (dest refs).
    """
    private_ip = dest_registry or discover_cephprireg_private_ip()
    dest_username = dest_username or os.environ.get("PRIVATE_REG_USERNAME")
    dest_password = dest_password or os.environ.get("PRIVATE_REG_PASSWORD")
    if not (dest_username and dest_password):
        raise RuntimeError(
            "PRIVATE_REG_USERNAME and PRIVATE_REG_PASSWORD are required to "
            "mirror into the local registry."
        )

    src_username = src_username or os.environ.get("REGISTRY_USERNAME")
    src_password = (
        src_password
        or os.environ.get("REGISTRY_PASSWORD")
        or os.environ.get("IBM_ENTITLEMENT_KEY")
    )

    dest_host = f"{private_ip}:{dest_port}"
    mirrored = []
    for src in images:
        # Keep path after first slash as repo path under dest
        if "/" in src:
            path = src.split("/", 1)[1]
        else:
            path = src
        dest = f"{dest_host}/{path}"
        cmd = [
            "skopeo",
            "copy",
            "--remove-signatures",
            f"docker://{src}",
            f"docker://{dest}",
            f"--dest-creds={dest_username}:{dest_password}",
            "--dest-tls-verify=false",
        ]
        if src_username and src_password:
            cmd.append(f"--src-creds={src_username}:{src_password}")
        _run(cmd)
        mirrored.append(dest)
        LOG.info("Mirrored %s -> %s", src, dest)

    yum_repo_base = (
        os.environ.get("YUM_REPO_BASE")
        or f"http://{private_ip}/repo/yum-repo"
    ).rstrip("/")
    ibm_ceph_repo_base = (
        os.environ.get("IBM_CEPH_REPO_BASE")
        or f"http://{private_ip}/repo/IBM-CEPH-9.10.0-202611292035.ci.0"
    ).rstrip("/")
    return {
        "registry_host": private_ip,
        "registry_port": dest_port,
        "registry_url": dest_host,
        "registry_username": dest_username,
        "registry_password": dest_password,
        "images": mirrored,
        "cephprireg_private_ip": private_ip,
        "yum_repo_base": yum_repo_base,
        "ibm_ceph_repo_base": ibm_ceph_repo_base,
    }


def prepare_esxi_disconnected_build(
    docker_registry: Optional[str],
    docker_image: Optional[str],
    docker_tag: Optional[str],
    extra_images: Optional[Iterable[str]] = None,
) -> dict:
    """Resolve images from run.py options and mirror them locally."""
    images = resolve_images_to_mirror(
        docker_registry, docker_image, docker_tag, extra_images=extra_images
    )
    LOG.info("Mirroring %s image(s) for ESXi disconnected install", len(images))
    return mirror_images_to_local_registry(images)


def _registry_ca_pem() -> Optional[str]:
    """Return the private-registry CA PEM from the runner if present."""
    candidates = [
        os.environ.get("REGISTRY_CA_PATH", "").strip(),
        "/data/ceph-mirror/registry-certs/domain.crt",
        "/data/ceph-mirror/registry-certs/domain.cert",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return Path(path).read_text()
    return None


def configure_guest_for_private_registry(
    node,
    registry_host: str,
    registry_port: str,
    registry_username: str,
    registry_password: str,
    yum_repo_base: Optional[str] = None,
    host_map: Optional[dict] = None,
) -> None:
    """Point a cluster guest at cephprireg registry (+ optional yum mirror)."""
    registry = f"{registry_host}:{registry_port}"
    hosts_lines = [
        f"{registry_host} cephprireg",
        f"{registry_host} {registry}",
    ]
    if host_map:
        for name, ip in host_map.items():
            hosts_lines.append(f"{ip} {name}")
    hosts_blob = "\\n".join(hosts_lines)
    node.exec_command(
        sudo=True,
        cmd=(
            f"grep -q cephprireg /etc/hosts || "
            f"printf '{hosts_blob}\\n' >> /etc/hosts"
        ),
    )

    # Install registry CA so cephadm/podman pulls verify TLS without
    # --tls-verify=false (cephadm does not pass that flag).
    ca_pem = _registry_ca_pem()
    if ca_pem:
        for dest_dir in (
            f"/etc/containers/certs.d/{registry}",
            "/etc/containers/certs.d/cephprireg:5000",
        ):
            node.exec_command(sudo=True, cmd=f"mkdir -p {dest_dir}")
            node.exec_command(
                sudo=True,
                cmd=f"cat > {dest_dir}/ca.crt <<'EOF'\n{ca_pem}EOF",
            )
        node.exec_command(
            sudo=True,
            cmd=(
                "cat > /etc/pki/ca-trust/source/anchors/cephprireg-registry.crt "
                f"<<'EOF'\n{ca_pem}EOF\n"
                "update-ca-trust || true"
            ),
        )
    else:
        LOG.warning(
            "No registry CA found on runner; configuring %s as insecure", registry
        )

    # Also mark the private registry insecure as a fallback for self-signed TLS.
    node.exec_command(
        sudo=True,
        cmd=(
            "mkdir -p /etc/containers/registries.conf.d && "
            "cat > /etc/containers/registries.conf.d/cephprireg.conf <<'EOF'\n"
            "[[registry]]\n"
            f'location = "{registry}"\n'
            "insecure = true\n"
            "\n"
            "[[registry]]\n"
            'location = "cephprireg:5000"\n'
            "insecure = true\n"
            "EOF"
        ),
    )
    node.exec_command(
        sudo=True,
        cmd=(
            f"podman login {registry} -u {registry_username} -p {registry_password} "
            f"--tls-verify=false || true"
        ),
    )
    # podman login stores creds under XDG_RUNTIME_DIR; cephadm inventory/OSD
    # deploy needs a persistent auth file readable outside that session.
    auth_b64 = base64.b64encode(
        f"{registry_username}:{registry_password}".encode()
    ).decode()
    auth_payload = json.dumps({"auths": {registry: {"auth": auth_b64}}})
    node.exec_command(
        sudo=True,
        cmd=(
            "mkdir -p /etc/containers /root/.config/containers && "
            f"cat > /etc/containers/auth.json <<'EOF'\n{auth_payload}\nEOF\n"
            "cp /etc/containers/auth.json /root/.config/containers/auth.json && "
            "chmod 600 /etc/containers/auth.json "
            "/root/.config/containers/auth.json"
        ),
    )
    # Match cephadm's lowercased host inventory names.
    node.exec_command(
        sudo=True,
        cmd="hostnamectl set-hostname $(hostname -s | tr '[:upper:]' '[:lower:]') || true",
    )

    if yum_repo_base:
        yum_base = yum_repo_base.rstrip("/")
        # Accept either a parent mirror dir or a single baseurl.
        if yum_base.endswith("yum-repo"):
            repo_map = {
                "rhel-baseos": f"{yum_base}/rhel-10-for-x86_64-baseos-rpms",
                "rhel-appstream": f"{yum_base}/rhel-10-for-x86_64-appstream-rpms",
            }
        else:
            repo_map = {"ceph-disconnected": yum_base}
        for name, baseurl in repo_map.items():
            repo = (
                f"[{name}]\n"
                f"name={name} (cephprireg mirror)\n"
                f"baseurl={baseurl}\n"
                "enabled=1\n"
                "gpgcheck=0\n"
            )
            node.exec_command(
                sudo=True,
                cmd=f"cat > /etc/yum.repos.d/{name}.repo <<'EOF'\n{repo}EOF",
            )
        node.exec_command(
            sudo=True,
            cmd="subscription-manager config --rhsm.manage_repos=0 || true",
        )

    # IBM license acceptance when package is present
    node.exec_command(
        sudo=True,
        cmd=(
            "dnf install -y ibm-storage-ceph-license cephadm ceph-common 2>/dev/null || "
            "yum install -y ibm-storage-ceph-license cephadm ceph-common 2>/dev/null || true"
        ),
    )
    node.exec_command(
        sudo=True,
        cmd=(
            "mkdir -p /usr/share/ibm-storage-ceph-license && "
            "touch /usr/share/ibm-storage-ceph-license/accept || true"
        ),
    )
