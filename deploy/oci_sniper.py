"""Auto-retry OCI Always Free Max-Capacity Hunter ("slot sniper") for Oracle Cloud.

Reads credentials from ~/.oci/config (or OCI_CONFIG_FILE), verifies the account
is operating in its Home Region ($0.00/month Always Free compute guarantee),
audits live instances and boot/block storage in real time, and safely claims any
remaining Always Free quota without rebooting existing VMs or exceeding Free Tier
ceilings (2 A1 OCPUs, 12 GB A1 RAM, 2 E2.1.Micro VMs, 200 GB total storage).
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
from typing import Any

try:
    import oci
except ImportError:  # pragma: no cover - allows unit tests without oci SDK installed
    oci = None  # type: ignore[assignment]


FREE_MAX_A1_OCPUS = 2.0
FREE_MAX_A1_MEM_GB = 12.0
FREE_MAX_E2_MICRO_COUNT = 2
FREE_MAX_TOTAL_STORAGE_GB = 200
BOOT_VOL_GB = 50

A1_SHAPE = "VM.Standard.A1.Flex"
E2_SHAPE = "VM.Standard.E2.1.Micro"
ARM_DEFAULT_NAMES = ("trading-desk-vps", "trading-desk-arm-2", "trading-desk-arm-3")
E2_DEFAULT_NAMES = ("trading-desk-micro-1", "trading-desk-micro-2", "trading-desk-micro-3")

DEFAULT_INSTANCE_NAME = "trading-desk-vps"
DEFAULT_SUBNET_HINT = "public"
DEFAULT_SSH_PUBKEY = Path.home() / ".ssh" / "oci_vps_rsa.pub"
RESULT_PATH = Path.home() / ".oci" / "created_instance.json"
RESULTS_LIST_PATH = Path.home() / ".oci" / "created_instances.json"

_INACTIVE_STATES = {"TERMINATED", "TERMINATING"}


class _MissingOciServiceError(Exception):
    pass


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


def _list_all(api_call: Any, **kwargs: Any) -> list[Any]:
    if oci is not None and hasattr(oci, "pagination") and hasattr(api_call, "__name__"):
        return oci.pagination.list_call_get_all_results(api_call, **kwargs).data
    results: list[Any] = []
    page: str | None = None
    while True:
        call_kwargs = dict(kwargs)
        if page is not None:
            call_kwargs["page"] = page
        resp = api_call(**call_kwargs)
        results.extend(getattr(resp, "data", None) or [])
        if not getattr(resp, "has_next_page", False) or not getattr(resp, "next_page", None):
            break
        page = resp.next_page
    return results


def clamp_free_limits(
    max_a1_ocpu: float = FREE_MAX_A1_OCPUS,
    max_a1_mem: float = FREE_MAX_A1_MEM_GB,
    max_e2_micro: int = FREE_MAX_E2_MICRO_COUNT,
    max_storage_gb: int = FREE_MAX_TOTAL_STORAGE_GB,
    boot_gb: int = BOOT_VOL_GB,
) -> tuple[float, float, int, int, int]:
    """Clamp user-supplied limits so they can never exceed Always Free ceilings."""
    safe_a1_ocpu = max(0.0, min(float(max_a1_ocpu), FREE_MAX_A1_OCPUS))
    safe_a1_mem = max(0.0, min(float(max_a1_mem), FREE_MAX_A1_MEM_GB))
    safe_e2 = max(0, min(int(max_e2_micro), FREE_MAX_E2_MICRO_COUNT))
    safe_storage = max(0, min(int(max_storage_gb), FREE_MAX_TOTAL_STORAGE_GB))
    safe_boot = max(BOOT_VOL_GB, min(int(boot_gb), FREE_MAX_TOTAL_STORAGE_GB))
    return safe_a1_ocpu, safe_a1_mem, safe_e2, safe_storage, safe_boot


def verify_home_region(
    identity: Any,
    compartment_id: str,
    configured_region: str,
) -> str:
    """Ensure configured_region matches the tenancy's Home Region ($0.00 Free Tier)."""
    subscriptions = identity.list_region_subscriptions(compartment_id).data or []
    home = next((sub for sub in subscriptions if getattr(sub, "is_home_region", False)), None)
    if home is None:
        raise RuntimeError("Could not determine tenancy home region from region subscriptions.")
    home_region = getattr(home, "region_name", "")
    if configured_region != home_region:
        raise RuntimeError(
            f"Configured region '{configured_region}' is not the tenancy home region "
            f"'{home_region}'. Always Free compute is only $0.00/month in the home region."
        )
    return home_region


def get_tenancy_free_usage(
    compute: Any,
    blockstorage: Any,
    compartment_id: str,
    ads: list[Any],
) -> dict[str, Any]:
    """Audit live compute instances and boot/block storage in the compartment."""
    instances = _list_all(compute.list_instances, compartment_id=compartment_id)

    used_a1_ocpu = 0.0
    used_a1_mem_gb = 0.0
    used_e2_micro = 0
    active_instances: list[dict[str, Any]] = []
    existing_names: set[str] = set()

    for inst in instances:
        state = getattr(inst, "lifecycle_state", "")
        if state in _INACTIVE_STATES:
            continue
        shape = getattr(inst, "shape", "")
        name = getattr(inst, "display_name", "") or ""
        shape_cfg = getattr(inst, "shape_config", None)
        raw_ocpus = getattr(shape_cfg, "ocpus", None) if shape_cfg is not None else None
        raw_mem = getattr(shape_cfg, "memory_in_gbs", None) if shape_cfg is not None else None
        ocpus = float(raw_ocpus) if raw_ocpus is not None else None
        memory_gb = float(raw_mem) if raw_mem is not None else None

        if shape == A1_SHAPE:
            used_a1_ocpu += ocpus or 0.0
            used_a1_mem_gb += memory_gb or 0.0
        elif shape == E2_SHAPE:
            used_e2_micro += 1

        if name:
            existing_names.add(name)

        active_instances.append(
            {
                "id": getattr(inst, "id", None),
                "name": name,
                "shape": shape,
                "state": state,
                "ocpus": ocpus,
                "memory_gb": memory_gb,
            }
        )

    seen_volume_ids: set[str] = set()
    used_storage_gb = 0

    def _accumulate_volumes(volumes: list[Any]) -> None:
        nonlocal used_storage_gb
        for vol in volumes:
            if getattr(vol, "lifecycle_state", "") in _INACTIVE_STATES:
                continue
            vol_id = getattr(vol, "id", None)
            if vol_id is not None:
                if vol_id in seen_volume_ids:
                    continue
                seen_volume_ids.add(vol_id)
            used_storage_gb += int(getattr(vol, "size_in_gbs", 0) or 0)

    _accumulate_volumes(_list_all(blockstorage.list_volumes, compartment_id=compartment_id))
    for ad in ads:
        ad_name = ad.name if hasattr(ad, "name") else str(ad)
        _accumulate_volumes(
            _list_all(
                blockstorage.list_boot_volumes,
                availability_domain=ad_name,
                compartment_id=compartment_id,
            )
        )

    return {
        "used_a1_ocpu": used_a1_ocpu,
        "used_a1_mem_gb": used_a1_mem_gb,
        "used_e2_micro": used_e2_micro,
        "used_storage_gb": used_storage_gb,
        "active_instances": active_instances,
        "existing_names": existing_names,
    }


def _pick_unused_name(candidates: tuple[str, ...], existing_names: set[str], fallback_prefix: str) -> str:
    for candidate in candidates:
        if candidate not in existing_names:
            return candidate
    idx = 1
    while f"{fallback_prefix}-{idx}" in existing_names:
        idx += 1
    return f"{fallback_prefix}-{idx}"


def plan_next_targets(
    usage: dict[str, Any],
    arm_image: str,
    amd_image: str,
    max_a1_ocpu: float = FREE_MAX_A1_OCPUS,
    max_a1_mem: float = FREE_MAX_A1_MEM_GB,
    max_e2_micro: int = FREE_MAX_E2_MICRO_COUNT,
    max_storage_gb: int = FREE_MAX_TOTAL_STORAGE_GB,
    boot_gb: int = BOOT_VOL_GB,
    preferred_arm_name: str | None = None,
) -> list[dict[str, Any]]:
    """Compute safe launch targets strictly within clamped Always Free limits."""
    cap_a1_ocpu, cap_a1_mem, cap_e2, cap_storage, safe_boot_gb = clamp_free_limits(
        max_a1_ocpu=max_a1_ocpu,
        max_a1_mem=max_a1_mem,
        max_e2_micro=max_e2_micro,
        max_storage_gb=max_storage_gb,
        boot_gb=boot_gb,
    )

    rem_a1_ocpu = max(0.0, cap_a1_ocpu - float(usage.get("used_a1_ocpu", 0.0)))
    rem_a1_mem = max(0.0, cap_a1_mem - float(usage.get("used_a1_mem_gb", 0.0)))
    rem_e2 = max(0, cap_e2 - int(usage.get("used_e2_micro", 0)))
    rem_storage = max(0, cap_storage - int(usage.get("used_storage_gb", 0)))

    if rem_storage < safe_boot_gb:
        return []

    existing_names = set(usage.get("existing_names") or ())
    targets: list[dict[str, Any]] = []

    if rem_a1_ocpu >= 1.0 and rem_a1_mem >= 6.0:
        req_ocpu = float(min(2, int(rem_a1_ocpu)))
        req_mem = float(min(12, int(rem_a1_mem)))
        req_mem = min(req_mem, req_ocpu * 6.0)

        arm_candidates = ARM_DEFAULT_NAMES
        if preferred_arm_name and preferred_arm_name not in ARM_DEFAULT_NAMES:
            arm_candidates = (preferred_arm_name, *ARM_DEFAULT_NAMES)
        elif preferred_arm_name and preferred_arm_name != ARM_DEFAULT_NAMES[0]:
            arm_candidates = (
                preferred_arm_name,
                *(n for n in ARM_DEFAULT_NAMES if n != preferred_arm_name),
            )
        arm_name = _pick_unused_name(arm_candidates, existing_names, "trading-desk-arm")
        existing_names.add(arm_name)
        targets.append(
            {
                "shape": A1_SHAPE,
                "ocpus": req_ocpu,
                "memory_gb": req_mem,
                "image_id": arm_image,
                "name": arm_name,
                "boot_gb": safe_boot_gb,
            }
        )

    if rem_e2 >= 1:
        e2_name = _pick_unused_name(E2_DEFAULT_NAMES, existing_names, "trading-desk-micro")
        targets.append(
            {
                "shape": E2_SHAPE,
                "ocpus": None,
                "memory_gb": None,
                "image_id": amd_image,
                "name": e2_name,
                "boot_gb": safe_boot_gb,
            }
        )

    return targets


def format_quota_status(
    usage: dict[str, Any],
    max_a1_ocpu: float,
    max_a1_mem: float,
    max_e2_micro: int,
    max_storage_gb: int,
) -> str:
    return (
        f"Quota Used: A1 {usage['used_a1_ocpu']}/{max_a1_ocpu} OCPU "
        f"({usage['used_a1_mem_gb']}/{max_a1_mem} GB) | "
        f"E2.1.Micro {usage['used_e2_micro']}/{max_e2_micro} | "
        f"Storage {usage['used_storage_gb']}/{max_storage_gb} GB ($0.00/mo Free Tier)"
    )


def _get_public_ip(
    compute: Any,
    vnet: Any,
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
    vnet: Any,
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
    compute: Any,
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
    boot_gb: int = BOOT_VOL_GB,
) -> Any:
    if oci is None:
        raise RuntimeError("The 'oci' Python package is required to build launch details.")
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
            boot_volume_size_in_gbs=boot_gb,
        ),
        metadata={"ssh_authorized_keys": ssh_pubkey},
    )


def _persist_created_instance(info: dict[str, Any]) -> None:
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULT_PATH.write_text(json.dumps(info, indent=2), encoding="utf-8")

    RESULTS_LIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing_list: list[dict[str, Any]] = []
    if RESULTS_LIST_PATH.exists():
        try:
            loaded = json.loads(RESULTS_LIST_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing_list = [item for item in loaded if isinstance(item, dict)]
        except Exception:
            existing_list = []

    instance_id = info.get("instance_id")
    updated = False
    for idx, entry in enumerate(existing_list):
        if instance_id and entry.get("instance_id") == instance_id:
            existing_list[idx] = info
            updated = True
            break
    if not updated:
        existing_list.append(info)

    RESULTS_LIST_PATH.write_text(json.dumps(existing_list, indent=2), encoding="utf-8")


def _record_success(
    compute: Any,
    vnet: Any,
    compartment_id: str,
    instance: Any,
    repo_root: Path,
) -> dict[str, Any]:
    _log(f"Instance created: {instance.id} ({instance.shape}, state={instance.lifecycle_state})")
    public_ip = None
    for _ in range(30):
        current = compute.get_instance(instance.id).data
        public_ip = _get_public_ip(compute, vnet, compartment_id, instance.id)
        if current.lifecycle_state == "RUNNING" and public_ip:
            break
        time.sleep(5)

    shape_cfg = getattr(instance, "shape_config", None)
    info = {
        "instance_id": instance.id,
        "display_name": instance.display_name,
        "shape": instance.shape,
        "ocpus": getattr(shape_cfg, "ocpus", None) if shape_cfg is not None else None,
        "memory_gb": getattr(shape_cfg, "memory_in_gbs", None) if shape_cfg is not None else None,
        "public_ip": public_ip,
        "ssh_user": "ubuntu",
        "ssh_key": str(Path.home() / ".ssh" / "oci_vps_rsa"),
        "created_at": datetime.now().isoformat(),
    }
    _persist_created_instance(info)
    _log(
        f"SUCCESS! Public IP = {public_ip} | Saved to {RESULT_PATH} and {RESULTS_LIST_PATH}"
    )
    _notify_telegram(
        repo_root,
        (
            "🎉 ĐÃ SĂN ĐƯỢC VPS ORACLE FREE TIER!\n"
            f"• Tên: {instance.display_name} ({instance.shape})\n"
            f"• IP công khai: {public_ip or 'đang cấp'}\n"
            "• Bước tiếp theo: SSH/deploy web + bot lên VPS."
        ),
    )
    return info


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Oracle Cloud Always Free Max-Capacity Hunter ($0.00/month strict)",
    )
    parser.add_argument("--interval", type=int, default=75, help="Seconds between cycles")
    parser.add_argument("--once", action="store_true", help="Run a single attempt cycle and exit")
    parser.add_argument(
        "--name",
        default=DEFAULT_INSTANCE_NAME,
        help="Preferred first ARM instance display name if unused",
    )
    parser.add_argument(
        "--ssh-pubkey",
        default=str(DEFAULT_SSH_PUBKEY),
        help="Path to SSH public key file",
    )
    parser.add_argument(
        "--max-a1-ocpu",
        type=float,
        default=FREE_MAX_A1_OCPUS,
        help=f"Max A1 OCPUs to use (clamped to <= {FREE_MAX_A1_OCPUS})",
    )
    parser.add_argument(
        "--max-a1-mem",
        type=float,
        default=FREE_MAX_A1_MEM_GB,
        help=f"Max A1 memory GB to use (clamped to <= {FREE_MAX_A1_MEM_GB})",
    )
    parser.add_argument(
        "--max-e2-micro",
        type=int,
        default=FREE_MAX_E2_MICRO_COUNT,
        help=f"Max E2.1.Micro instances (clamped to <= {FREE_MAX_E2_MICRO_COUNT})",
    )
    parser.add_argument(
        "--max-storage-gb",
        type=int,
        default=FREE_MAX_TOTAL_STORAGE_GB,
        help=f"Max combined boot+block storage GB (clamped to <= {FREE_MAX_TOTAL_STORAGE_GB})",
    )
    parser.add_argument(
        "--boot-gb",
        type=int,
        default=BOOT_VOL_GB,
        help=f"Boot volume size GB per new VM (default {BOOT_VOL_GB})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if oci is None:
        raise RuntimeError("The 'oci' Python package is required (pip install oci).")

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cap_a1_ocpu, cap_a1_mem, cap_e2, cap_storage, safe_boot_gb = clamp_free_limits(
        max_a1_ocpu=args.max_a1_ocpu,
        max_a1_mem=args.max_a1_mem,
        max_e2_micro=args.max_e2_micro,
        max_storage_gb=args.max_storage_gb,
        boot_gb=args.boot_gb,
    )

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
    blockstorage = oci.core.BlockstorageClient(config)

    home_region = verify_home_region(identity, compartment_id, config["region"])

    ads = identity.list_availability_domains(compartment_id).data
    if not ads:
        raise RuntimeError("No availability domains returned for tenancy.")

    initial_usage = get_tenancy_free_usage(compute, blockstorage, compartment_id, ads)
    _log(
        format_quota_status(
            initial_usage,
            max_a1_ocpu=cap_a1_ocpu,
            max_a1_mem=cap_a1_mem,
            max_e2_micro=cap_e2,
            max_storage_gb=cap_storage,
        )
    )

    subnet_id = _find_public_subnet_id(vnet, compartment_id)
    arm_image = _find_ubuntu_image_id(compute, compartment_id, A1_SHAPE, " aarch64")
    amd_image = _find_ubuntu_image_id(compute, compartment_id, E2_SHAPE, "")

    initial_targets = plan_next_targets(
        initial_usage,
        arm_image=arm_image,
        amd_image=amd_image,
        max_a1_ocpu=cap_a1_ocpu,
        max_a1_mem=cap_a1_mem,
        max_e2_micro=cap_e2,
        max_storage_gb=cap_storage,
        boot_gb=safe_boot_gb,
        preferred_arm_name=args.name,
    )
    if not initial_targets:
        _log("All Always Free capacity is already claimed. Exiting cleanly.")
        return 0

    _log(
        f"Hunter ready | home_region={home_region} | subnet={subnet_id} | "
        f"ADs={[getattr(ad, 'name', str(ad)) for ad in ads]} | "
        f"planned={[t['name'] + ':' + t['shape'] for t in initial_targets]}"
    )

    attempt = 0
    service_error_cls = getattr(
        getattr(oci, "exceptions", None),
        "ServiceError",
        _MissingOciServiceError,
    )
    while True:
        attempt += 1
        if attempt == 1:
            cycle_targets = initial_targets
        else:
            cycle_usage = get_tenancy_free_usage(compute, blockstorage, compartment_id, ads)
            _log(
                format_quota_status(
                    cycle_usage,
                    max_a1_ocpu=cap_a1_ocpu,
                    max_a1_mem=cap_a1_mem,
                    max_e2_micro=cap_e2,
                    max_storage_gb=cap_storage,
                )
            )
            cycle_targets = plan_next_targets(
                cycle_usage,
                arm_image=arm_image,
                amd_image=amd_image,
                max_a1_ocpu=cap_a1_ocpu,
                max_a1_mem=cap_a1_mem,
                max_e2_micro=cap_e2,
                max_storage_gb=cap_storage,
                boot_gb=safe_boot_gb,
                preferred_arm_name=args.name,
            )
            if not cycle_targets:
                _log("All Always Free capacity claimed! Exiting cleanly.")
                return 0

        for ad in ads:
            ad_name = getattr(ad, "name", str(ad))
            for idx, candidate in enumerate(cycle_targets):
                if idx > 0:
                    time.sleep(15)

                live_usage = get_tenancy_free_usage(compute, blockstorage, compartment_id, ads)
                live_targets = plan_next_targets(
                    live_usage,
                    arm_image=arm_image,
                    amd_image=amd_image,
                    max_a1_ocpu=cap_a1_ocpu,
                    max_a1_mem=cap_a1_mem,
                    max_e2_micro=cap_e2,
                    max_storage_gb=cap_storage,
                    boot_gb=safe_boot_gb,
                    preferred_arm_name=args.name,
                )
                live_target = next(
                    (t for t in live_targets if t["shape"] == candidate["shape"]),
                    None,
                )
                if live_target is None:
                    _log(
                        f"Cycle #{attempt} [{candidate['shape']} @ {ad_name}]: "
                        "Skipped after live quota re-check."
                    )
                    continue

                shape = live_target["shape"]
                try:
                    details = _build_launch_details(
                        compartment_id=compartment_id,
                        availability_domain=ad_name,
                        subnet_id=subnet_id,
                        image_id=live_target["image_id"],
                        ssh_pubkey=ssh_pubkey,
                        display_name=live_target["name"],
                        shape=shape,
                        ocpus=live_target["ocpus"],
                        memory_gb=live_target["memory_gb"],
                        boot_gb=live_target["boot_gb"],
                    )
                    resp = compute.launch_instance(details)
                    _record_success(compute, vnet, compartment_id, resp.data, repo_root)
                except service_error_cls as exc:
                    msg = (getattr(exc, "message", None) or str(exc) or "").strip()
                    lower_msg = msg.lower()
                    status = getattr(exc, "status", None)
                    code = (getattr(exc, "code", None) or "").lower()
                    if "out of host capacity" in lower_msg or "out of capacity" in lower_msg:
                        _log(f"Cycle #{attempt} [{shape} @ {ad_name}]: Out of host capacity")
                        continue
                    if status == 429 or "toomanyrequests" in code:
                        _log(f"Cycle #{attempt} [{shape}]: Rate limited (429), sleeping 90s...")
                        time.sleep(90)
                        continue
                    if "limit" in lower_msg or "quota" in lower_msg:
                        _log(f"Cycle #{attempt} [{shape}]: Limit/Quota message: {msg}")
                        continue
                    _log(f"Cycle #{attempt} [{shape}] OCI Error ({status} {getattr(exc, 'code', '')}): {msg}")
                    if status in (401, 404):
                        return 2
                except Exception as exc:
                    _log(f"Cycle #{attempt} [{shape}] Unexpected error: {exc}")

        post_usage = get_tenancy_free_usage(compute, blockstorage, compartment_id, ads)
        remaining_targets = plan_next_targets(
            post_usage,
            arm_image=arm_image,
            amd_image=amd_image,
            max_a1_ocpu=cap_a1_ocpu,
            max_a1_mem=cap_a1_mem,
            max_e2_micro=cap_e2,
            max_storage_gb=cap_storage,
            boot_gb=safe_boot_gb,
            preferred_arm_name=args.name,
        )
        if not remaining_targets:
            _log("All Always Free capacity claimed! Exiting cleanly.")
            return 0

        if args.once:
            _log(
                "Single attempt (--once) completed with remaining Always Free targets: "
                f"{[t['name'] + ':' + t['shape'] for t in remaining_targets]}"
            )
            return 1

        sleep_for = max(20, args.interval + random.randint(0, 12))
        _log(f"Waiting {sleep_for}s before next cycle...")
        time.sleep(sleep_for)


if __name__ == "__main__":
    sys.exit(main())
