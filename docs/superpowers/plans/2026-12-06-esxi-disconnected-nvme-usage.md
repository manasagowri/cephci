# ESXi disconnected NVMe deploy — usage

Run from `cephprireg` (`10.64.0.248`).

## Environment

```bash
export GOVC_PASSWORD=...          # or SSHPASS
export GOVC_USERNAME=administrator@vsphere.local
export ESXI_ROOT_PASSWORD=...     # template root password; used once to install deploy key
export PRIVATE_REG_USERNAME=...
export PRIVATE_REG_PASSWORD=...
export IBM_ENTITLEMENT_KEY=...    # source registry login
export IMAGES='["cp.icr.io/cp/ibm-ceph/ceph-9-rhel9:latest"]'  # optional extras
```


## Inventory (template / datastore / sizing)

Pick an ESXi inventory for the guest RHEL version and fill placeholders:

- `conf/inventory/esxi-rhel-9.8.yaml`
- `conf/inventory/esxi-rhel-10.2.yaml`

Fields under `instance.create`: `esxi_template`, `esxi_datastore`, optional `esxi_host`, `vcpu`, `memory_mb`, `disk-size`, `private_key`.

Cluster confs keep topology (`nodeN` roles, `no-of-volumes`) and may override `esxi_host` per cluster.

## Example

```bash
python run.py \
  --cloud esxi \
  --product ibm \
  --platform rhel-9 \
  --release 9.1 \
  --build released \
  --docker-registry cp.icr.io \
  --docker-image cp/ibm-ceph/ceph-9-rhel9 \
  --docker-tag latest \
  --rhs-ceph-repo http://172.16.200.X/repo/path \
  --suite suites/tentacle/nvmeof/esxi_deploy_stretch.yaml \
  --cluster-conf conf/tentacle/nvmeof/esxi_stretch.yaml \
  --inventory conf/inventory/esxi-rhel-9.8.yaml \
  --instances-name stretch1
```

Suites (no Ceph/NVMe cleanup):

| Suite | Conf |
|-------|------|
| `suites/{tentacle,umbrella}/nvmeof/esxi_deploy_standalone.yaml` | `esxi_standalone.yaml` |
| `suites/{tentacle,umbrella}/nvmeof/esxi_deploy_rbd_mirror.yaml` | `esxi_rbd_mirror.yaml` |
| `suites/{tentacle,umbrella}/nvmeof/esxi_deploy_stretch.yaml` | `esxi_stretch.yaml` |

Cleanup VMs only:

```bash
python run.py --cleanup=myrun --cloud esxi --custom-config esxi_host=cali023
```
