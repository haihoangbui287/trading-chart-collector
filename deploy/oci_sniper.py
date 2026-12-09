"""Auto-retry OCI Always Free VM launcher ("slot sniper") for Oracle Cloud.

Reads credentials from ~/.oci/config (or OCI_CONFIG_FILE), locates the existing
VCN public subnet, opens/uses the local SSH public key (~/.ssh/oci_vps_rsa.pub),
and retries launching an Always Free Ubuntu instance (VM.Standard.A1.Flex first,
then VM.Standard.E2.1.Micro fallback) until Oracle Cloud grants capacity.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import oci


DEFAULT_INSTANCE_NAME = "trading-desk-vps"
DEFAULT_SUBNET_HINT = "public"
DEFAULT_SSH_PUBKEY = Path.home() / ".ssh" / "oci_vps_rsa.pub"
RESULT_PATH = Path.home() / ".oci" / "created_instance.json"


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _load_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _notify_telegram(repo_root: Path, text: str) -> None:
    env_vals = _load_env_file(repo_root / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN") or env_vals.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID") or env_vals.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as exc:
        _log(f"Telegram notify skipped: {exc}")


def _find_existing_instance(
    compute: oci.core.ComputeClient,
    compartment_id: str,
    name: str,
) -> oci.core.models.Instance | None:
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=compartment_id,
    ).data
    for inst in instances:
        if inst.display_name == name and inst.lifecycle_state not in {
            "TERMINATED",
            "TERMINATING",
        }:
            return inst
    return None


def _get_public_ip(
    compute: oci.core.ComputeClient,
    vnet: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
) -> str | None:
    vnic_attachments = compute.list_vnic_attachments(
        compartment_id=compartment_id,
        instance_id=instance_id,
    ).data
    for att in vnic_attachments:
        if att.lifecycle_state == "ATTACHED" and att.vnic_id:
            vnic = vnet.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                return vnic.public_ip
    return None


def _find_public_subnet_id(
    vnet: oci.core.VirtualNetworkClient,
    compartment_id: str,
) -> str:
    explicit = os.getenv("OCI_SUBNET_ID", "").strip()
    if explicit:
        return explicit
    vcns = vnet.list_vcns(compartment_id=compartment_id).data
    if not vcns:
        raise RuntimeError("No VCN found in root compartment.")
    for vcn in vcns:
        subnets = vnet.list_subnets(compartment_id=compartment_id, vcn_id=vcn.id).data
        for subnet in subnets:
            if not subnet.prohibit_public_ip_on_vnic:
                return subnet.id
    raise RuntimeError("No public subnet found in any VCN.")


def _find_ubuntu_image_id(
    compute: oci.core.ComputeClient,
    compartment_id: str,
    shape: str,
    arch_suffix: str,
) -> str:
    for os_ver in (f"24.04 Minimal{arch_suffix}", f"22.04 Minimal{arch_suffix}"):
        images = compute.list_images(
            compartment_id=compartment_id,
            operating_system="Canonical Ubuntu",
            operating_system_version=os_ver,
            shape=shape,
            sort_by="TIMECREATED",
            sort_order="DESC",
        ).data
        if images:
            return images[0].id
    images = compute.list_images(
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError(f"No Canonical Ubuntu image found for shape {shape}")
    return images[0].id


def _build_launch_details(
    compartment_id: str,
    availability_domain: str,
    subnet_id: str,
    image_id: str,
    ssh_pubkey: str,
    display_name: str,
    shape: str,
    ocpus: float | None = None,
    memory_gb: float | None = None,
) -> oci.core.models.LaunchInstanceDetails:
    shape_config = None
    if ocpus is not None and memory_gb is not None:
        shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus,
            memory_in_gbs=memory_gb,
        )
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment_id,
        availability_domain=availability_domain,
        display_name=display_name,
        shape=shape,
        shape_config=shape_config,
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
            boot_volume_size_in_gbs=50,
        ),
        metadata={"ssh_authorized_keys": ssh_pubkey},
    )


def _record_success(
    compute: oci.core.ComputeClient,
    vnet: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance: oci.core.models.Instance,
    repo_root: Path,
) -> None:
    _log(f"Instance created: {instance.id} ({instance.shape}, state={instance.lifecycle_state})")
    public_ip = None
    for _ in range(30):
        current = compute.get_instance(instance.id).data
        public_ip = _get_public_ip(compute, vnet, compartment_id, instance.id)
        if current.lifecycle_state == "RUNNING" and public_ip:
            break
        time.sleep(5)

    info = {
        "instance_id": instance.id,
        "display_name": instance.display_name,
        "shape": instance.shape,
        "public_ip": public_ip,
        "ssh_user": "ubuntu",
        "ssh_key": str(Path.home() / ".ssh" / "oci_vps_rsa"),
        "created_at": datetime.now().isoformat(),
    }
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULT_PATH.write_text(json.dumps(info, indent=2), encoding="utf-8")
    _log(f"SUCCESS! Public IP = {public_ip} | Info saved to {RESULT_PATH}")
    _notify_telegram(
        repo_root,
        (
            "🎉 ĐÃ SĂN ĐƯỢC VPS ORACLE FREE TIER!\n"
            f"• Tên: {instance.display_name} ({instance.shape})\n"
            f"• IP công khai: {public_ip or 'đang cấp'}\n"
            "• Bước tiếp theo: SSH/deploy web + bot lên VPS."
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Oracle Cloud Always Free slot sniper")
    parser.add_argument("--interval", type=int, default=75, help="Seconds between cycles")
    parser.add_argument("--once", action="store_true", help="Run a single attempt cycle and exit")
    parser.add_argument("--name", default=DEFAULT_INSTANCE_NAME, help="Instance display name")
    parser.add_argument(
        "--ssh-pubkey",
        default=str(DEFAULT_SSH_PUBKEY),
        help="Path to SSH public key file",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    config = oci.config.from_file(os.getenv("OCI_CONFIG_FILE", "~/.oci/config"))
    compartment_id = config["tenancy"]

    ssh_pubkey_path = Path(args.ssh_pubkey).expanduser()
    if not ssh_pubkey_path.exists():
        raise FileNotFoundError(f"Missing SSH public key at {ssh_pubkey_path}")
    ssh_pubkey = ssh_pubkey_path.read_text(encoding="utf-8").strip()

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    vnet = oci.core.VirtualNetworkClient(config)

    existing = _find_existing_instance(compute, compartment_id, args.name)
    if existing is not None:
        _log(f"Found existing instance {args.name} in state {existing.lifecycle_state}")
        _record_success(compute, vnet, compartment_id, existing, repo_root)
        return 0

    ads = identity.list_availability_domains(compartment_id).data
    if not ads:
        raise RuntimeError("No availability domains returned for tenancy.")
    subnet_id = _find_public_subnet_id(vnet, compartment_id)

    arm_image = _find_ubuntu_image_id(compute, compartment_id, "VM.Standard.A1.Flex", " aarch64")
    amd_image = _find_ubuntu_image_id(compute, compartment_id, "VM.Standard.E2.1.Micro", "")

    candidates = [
        ("VM.Standard.A1.Flex", 1.0, 6.0, arm_image),
        ("VM.Standard.E2.1.Micro", None, None, amd_image),
    ]

    _log(
        f"Sniper ready | region={config['region']} | subnet={subnet_id} | "
        f"ADs={[ad.name for ad in ads]}"
    )

    attempt = 0
    while True:
        attempt += 1
        for ad in ads:
            for idx, (shape, ocpus, mem_gb, image_id) in enumerate(candidates):
                if idx > 0:
                    time.sleep(15)
                try:
                    details = _build_launch_details(
                        compartment_id=compartment_id,
                        availability_domain=ad.name,
                        subnet_id=subnet_id,
                        image_id=image_id,
                        ssh_pubkey=ssh_pubkey,
                        display_name=args.name,
                        shape=shape,
                        ocpus=ocpus,
                        memory_gb=mem_gb,
                    )
                    resp = compute.launch_instance(details)
                    _record_success(compute, vnet, compartment_id, resp.data, repo_root)
                    return 0
                except oci.exceptions.ServiceError as exc:
                    msg = (exc.message or "").strip()
                    lower_msg = msg.lower()
                    if "out of host capacity" in lower_msg or "out of capacity" in lower_msg:
                        _log(f"Cycle #{attempt} [{shape} @ {ad.name}]: Out of host capacity")
                        continue
                    if exc.status == 429 or "toomanyrequests" in (exc.code or "").lower():
                        _log(f"Cycle #{attempt} [{shape}]: Rate limited (429), sleeping 90s...")
                        time.sleep(90)
                        continue
                    if "limit" in lower_msg or "quota" in lower_msg:
                        _log(f"Cycle #{attempt} [{shape}]: Limit/Quota message: {msg}")
                        continue
                    _log(f"Cycle #{attempt} [{shape}] OCI Error ({exc.status} {exc.code}): {msg}")
                    if exc.status in (401, 404):
                        return 2
                except Exception as exc:
                    _log(f"Cycle #{attempt} [{shape}] Unexpected error: {exc}")

        if args.once:
            _log("Single attempt (--once) completed with no free capacity.")
            return 1

        sleep_for = max(20, args.interval + random.randint(0, 12))
        _log(f"Waiting {sleep_for}s before next cycle...")
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
