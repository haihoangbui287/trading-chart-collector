import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from deploy import oci_sniper


def _resp(data):
    return SimpleNamespace(data=data, has_next_page=False, next_page=None)


def _make_instance(
    inst_id: str,
    name: str,
    shape: str,
    state: str = "RUNNING",
    ocpus: float | None = None,
    memory_gb: float | None = None,
):
    shape_config = (
        SimpleNamespace(ocpus=ocpus, memory_in_gbs=memory_gb)
        if (ocpus is not None or memory_gb is not None)
        else None
    )
    return SimpleNamespace(
        id=inst_id,
        display_name=name,
        shape=shape,
        lifecycle_state=state,
        shape_config=shape_config,
    )


def _make_volume(vol_id: str, size_gb: int, state: str = "AVAILABLE"):
    return SimpleNamespace(id=vol_id, size_in_gbs=size_gb, lifecycle_state=state)


class _FakeServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _make_fake_oci_module():
    class _FakeLaunchShapeCfg:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _FakeVnicDetails:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _FakeSourceDetails:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _FakeLaunchDetails:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    def _list_all(fn, **kwargs):
        return fn(**kwargs)

    return SimpleNamespace(
        config=SimpleNamespace(from_file=MagicMock()),
        pagination=SimpleNamespace(list_call_get_all_results=_list_all),
        exceptions=SimpleNamespace(ServiceError=_FakeServiceError),
        identity=SimpleNamespace(IdentityClient=MagicMock()),
        core=SimpleNamespace(
            ComputeClient=MagicMock(),
            VirtualNetworkClient=MagicMock(),
            BlockstorageClient=MagicMock(),
            models=SimpleNamespace(
                LaunchInstanceShapeConfigDetails=_FakeLaunchShapeCfg,
                CreateVnicDetails=_FakeVnicDetails,
                InstanceSourceViaImageDetails=_FakeSourceDetails,
                LaunchInstanceDetails=_FakeLaunchDetails,
            ),
        ),
    )


class TestOciSniper(unittest.TestCase):
    def test_verify_home_region_passes_and_rejects_non_home(self) -> None:
        identity = MagicMock()
        identity.list_region_subscriptions.return_value = _resp(
            [
                SimpleNamespace(region_name="us-ashburn-1", is_home_region=False),
                SimpleNamespace(region_name="ap-singapore-1", is_home_region=True),
            ]
        )

        self.assertEqual(
            oci_sniper.verify_home_region(identity, "ocid1.tenancy.oc1..test", "ap-singapore-1"),
            "ap-singapore-1",
        )

        with self.assertRaises(RuntimeError) as ctx:
            oci_sniper.verify_home_region(identity, "ocid1.tenancy.oc1..test", "us-ashburn-1")
        self.assertIn("ap-singapore-1", str(ctx.exception))

    def test_verify_home_region_missing_home_raises(self) -> None:
        identity = MagicMock()
        identity.list_region_subscriptions.return_value = _resp(
            [SimpleNamespace(region_name="ap-singapore-1", is_home_region=False)]
        )
        with self.assertRaises(RuntimeError):
            oci_sniper.verify_home_region(identity, "ocid1.tenancy.oc1..test", "ap-singapore-1")

    def test_auditor_and_planner_with_existing_trading_desk_vps(self) -> None:
        ads = [SimpleNamespace(name="AD-1")]
        compute = MagicMock()
        compute.list_instances.return_value = _resp(
            [
                _make_instance(
                    "ocid1.instance.1",
                    "trading-desk-vps",
                    "VM.Standard.A1.Flex",
                    state="RUNNING",
                    ocpus=1.0,
                    memory_gb=6.0,
                ),
                _make_instance(
                    "ocid1.instance.old",
                    "terminated-box",
                    "VM.Standard.A1.Flex",
                    state="TERMINATED",
                    ocpus=2.0,
                    memory_gb=12.0,
                ),
            ]
        )

        blockstorage = MagicMock()
        blockstorage.list_volumes.return_value = _resp(
            [_make_volume("ocid1.volume.term", 100, state="TERMINATING")]
        )
        blockstorage.list_boot_volumes.return_value = _resp(
            [
                _make_volume("ocid1.bootvolume.1", 50, state="AVAILABLE"),
                # Duplicate ID must be deduplicated
                _make_volume("ocid1.bootvolume.1", 50, state="AVAILABLE"),
                _make_volume("ocid1.bootvolume.term", 50, state="TERMINATED"),
            ]
        )

        usage = oci_sniper.get_tenancy_free_usage(compute, blockstorage, "comp-1", ads)
        self.assertEqual(usage["used_a1_ocpu"], 1.0)
        self.assertEqual(usage["used_a1_mem_gb"], 6.0)
        self.assertEqual(usage["used_e2_micro"], 0)
        self.assertEqual(usage["used_storage_gb"], 50)
        self.assertEqual(usage["existing_names"], {"trading-desk-vps"})
        self.assertEqual(len(usage["active_instances"]), 1)
        self.assertEqual(usage["active_instances"][0]["id"], "ocid1.instance.1")

        targets = oci_sniper.plan_next_targets(usage, arm_image="img-arm", amd_image="img-amd")
        self.assertEqual(len(targets), 2)
        self.assertEqual(
            targets[0],
            {
                "shape": "VM.Standard.A1.Flex",
                "ocpus": 1.0,
                "memory_gb": 6.0,
                "image_id": "img-arm",
                "name": "trading-desk-arm-2",
                "boot_gb": 50,
            },
        )
        self.assertEqual(
            targets[1],
            {
                "shape": "VM.Standard.E2.1.Micro",
                "ocpus": None,
                "memory_gb": None,
                "image_id": "img-amd",
                "name": "trading-desk-micro-1",
                "boot_gb": 50,
            },
        )
        self.assertEqual(200 - usage["used_storage_gb"], 150)

    def test_planner_returns_empty_when_full_always_free_quota_used(self) -> None:
        usage = {
            "used_a1_ocpu": 2.0,
            "used_a1_mem_gb": 12.0,
            "used_e2_micro": 2,
            "used_storage_gb": 200,
            "active_instances": [],
            "existing_names": {
                "trading-desk-vps",
                "trading-desk-arm-2",
                "trading-desk-micro-1",
                "trading-desk-micro-2",
            },
        }
        self.assertEqual(
            oci_sniper.plan_next_targets(usage, arm_image="img-arm", amd_image="img-amd"),
            [],
        )

    def test_planner_refuses_any_launch_when_storage_headroom_below_boot_gb(self) -> None:
        ads = [SimpleNamespace(name="AD-1")]
        compute = MagicMock()
        compute.list_instances.return_value = _resp(
            [
                _make_instance(
                    "ocid1.instance.1",
                    "trading-desk-vps",
                    "VM.Standard.A1.Flex",
                    state="RUNNING",
                    ocpus=1.0,
                    memory_gb=6.0,
                )
            ]
        )
        blockstorage = MagicMock()
        # 120 GB unattached block volume + 50 GB boot volume = 170 GB used (only 30 GB free)
        blockstorage.list_volumes.return_value = _resp(
            [_make_volume("ocid1.volume.unattached", 120, state="AVAILABLE")]
        )
        blockstorage.list_boot_volumes.return_value = _resp(
            [_make_volume("ocid1.bootvolume.1", 50, state="AVAILABLE")]
        )

        usage = oci_sniper.get_tenancy_free_usage(compute, blockstorage, "comp-1", ads)
        self.assertEqual(usage["used_storage_gb"], 170)
        targets = oci_sniper.plan_next_targets(usage, arm_image="img-arm", amd_image="img-amd")
        self.assertEqual(targets, [])

    def test_unsafe_max_limits_are_clamped_to_free_tier_ceilings(self) -> None:
        fresh_usage = {
            "used_a1_ocpu": 0.0,
            "used_a1_mem_gb": 0.0,
            "used_e2_micro": 0,
            "used_storage_gb": 0,
            "active_instances": [],
            "existing_names": set(),
        }
        targets = oci_sniper.plan_next_targets(
            fresh_usage,
            arm_image="img-arm",
            amd_image="img-amd",
            max_a1_ocpu=4.0,
            max_a1_mem=24.0,
            max_e2_micro=5,
            max_storage_gb=500,
        )
        self.assertEqual(targets[0]["ocpus"], 2.0)
        self.assertEqual(targets[0]["memory_gb"], 12.0)

        # Storage 200 GB already used: --max-storage-gb 500 must still clamp to 200 and block launch
        full_disk_usage = dict(fresh_usage, used_storage_gb=200)
        self.assertEqual(
            oci_sniper.plan_next_targets(
                full_disk_usage,
                arm_image="img-arm",
                amd_image="img-amd",
                max_a1_ocpu=4.0,
                max_storage_gb=500,
            ),
            [],
        )

        # CLI flags clamped via clamp_free_limits
        args = oci_sniper.build_arg_parser().parse_args(
            ["--max-a1-ocpu", "4", "--max-a1-mem", "24", "--max-e2-micro", "4", "--max-storage-gb", "500"]
        )
        clamped = oci_sniper.clamp_free_limits(
            max_a1_ocpu=args.max_a1_ocpu,
            max_a1_mem=args.max_a1_mem,
            max_e2_micro=args.max_e2_micro,
            max_storage_gb=args.max_storage_gb,
            boot_gb=args.boot_gb,
        )
        self.assertEqual(clamped, (2.0, 12.0, 2, 200, 50))

    def test_main_mid_cycle_recheck_prevents_exceeding_200gb_and_persists_instances(self) -> None:
        fake_oci = _make_fake_oci_module()
        fake_oci.config.from_file.return_value = {
            "tenancy": "ocid1.tenancy.oc1..root",
            "region": "ap-singapore-1",
        }

        identity = MagicMock()
        identity.list_region_subscriptions.return_value = _resp(
            [SimpleNamespace(region_name="ap-singapore-1", is_home_region=True)]
        )
        identity.list_availability_domains.return_value = _resp([SimpleNamespace(name="AD-1")])

        vnet = MagicMock()
        vnet.list_vcns.return_value = _resp([SimpleNamespace(id="vcn-1")])
        vnet.list_subnets.return_value = _resp(
            [SimpleNamespace(id="subnet-pub-1", prohibit_public_ip_on_vnic=False)]
        )
        vnet.get_vnic.return_value = _resp(SimpleNamespace(public_ip="129.150.10.20"))

        compute = MagicMock()
        compute.list_images.side_effect = [
            _resp([SimpleNamespace(id="img-arm-ubuntu")]),
            _resp([SimpleNamespace(id="img-amd-ubuntu")]),
        ]
        # Sequence of tenancy instance states:
        # 1. initial_usage: 1 A1 (1 OCPU, 6 GB) + 2 E2? No, 1 A1 + 1 E2 + 1 unattached 50GB = 150 GB used
        # 2. before A1 candidate: same (150 GB used)
        # 3. after A1 launches, before E2 candidate: now 200 GB used -> E2 must be skipped!
        # 4. post-cycle check: 200 GB used -> plan_next_targets == [] -> exits 0!
        existing_a1 = _make_instance(
            "ocid1.inst.existing",
            "trading-desk-vps",
            "VM.Standard.A1.Flex",
            ocpus=1.0,
            memory_gb=6.0,
        )
        new_a1 = _make_instance(
            "ocid1.inst.new_arm2",
            "trading-desk-arm-2",
            "VM.Standard.A1.Flex",
            ocpus=1.0,
            memory_gb=6.0,
        )
        compute.list_instances.side_effect = [
            _resp([existing_a1]),
            _resp([existing_a1]),
            _resp([existing_a1, new_a1]),
            _resp([existing_a1, new_a1]),
        ]
        compute.launch_instance.return_value = _resp(new_a1)
        compute.get_instance.return_value = _resp(new_a1)
        compute.list_vnic_attachments.return_value = _resp(
            [SimpleNamespace(lifecycle_state="ATTACHED", vnic_id="vnic-1")]
        )

        blockstorage = MagicMock()
        # 100 GB block volume + 50 GB existing boot volume = 150 GB initially; then +50 GB boot vol = 200 GB
        blockstorage.list_volumes.return_value = _resp(
            [_make_volume("ocid1.vol.block1", 100)]
        )
        blockstorage.list_boot_volumes.side_effect = [
            _resp([_make_volume("ocid1.boot.1", 50)]),
            _resp([_make_volume("ocid1.boot.1", 50)]),
            _resp([_make_volume("ocid1.boot.1", 50), _make_volume("ocid1.boot.2", 50)]),
            _resp([_make_volume("ocid1.boot.1", 50), _make_volume("ocid1.boot.2", 50)]),
        ]

        fake_oci.identity.IdentityClient.return_value = identity
        fake_oci.core.ComputeClient.return_value = compute
        fake_oci.core.VirtualNetworkClient.return_value = vnet
        fake_oci.core.BlockstorageClient.return_value = blockstorage

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pubkey = tmp / "oci_vps_rsa.pub"
            pubkey.write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQTest", encoding="utf-8")
            result_path = tmp / "created_instance.json"
            results_list_path = tmp / "created_instances.json"

            with (
                patch.object(oci_sniper, "oci", fake_oci),
                patch.object(oci_sniper, "RESULT_PATH", result_path),
                patch.object(oci_sniper, "RESULTS_LIST_PATH", results_list_path),
                patch.object(oci_sniper, "_notify_telegram"),
                patch("deploy.oci_sniper.time.sleep"),
            ):
                rc = oci_sniper.main(
                    [
                        "--once",
                        "--ssh-pubkey",
                        str(pubkey),
                        "--max-a1-ocpu",
                        "4",
                        "--max-storage-gb",
                        "500",
                    ]
                )

            self.assertEqual(rc, 0)
            # Only A1 launched; E2 skipped after mid-cycle re-check saw 200 GB used
            self.assertEqual(compute.launch_instance.call_count, 1)
            launch_details = compute.launch_instance.call_args[0][0]
            self.assertEqual(launch_details.display_name, "trading-desk-arm-2")
            self.assertEqual(launch_details.shape, "VM.Standard.A1.Flex")
            self.assertEqual(launch_details.shape_config.ocpus, 1.0)
            self.assertEqual(launch_details.shape_config.memory_in_gbs, 6.0)
            self.assertEqual(launch_details.source_details.boot_volume_size_in_gbs, 50)

            latest = json.loads(result_path.read_text(encoding="utf-8"))
            all_created = json.loads(results_list_path.read_text(encoding="utf-8"))
            self.assertEqual(latest["instance_id"], "ocid1.inst.new_arm2")
            self.assertEqual(latest["public_ip"], "129.150.10.20")
            self.assertEqual(len(all_created), 1)
            self.assertEqual(all_created[0]["display_name"], "trading-desk-arm-2")

    def test_main_once_exits_1_on_capacity_error_and_0_when_quota_full(self) -> None:
        fake_oci = _make_fake_oci_module()
        fake_oci.config.from_file.return_value = {
            "tenancy": "ocid1.tenancy.oc1..root",
            "region": "ap-singapore-1",
        }
        identity = MagicMock()
        identity.list_region_subscriptions.return_value = _resp(
            [SimpleNamespace(region_name="ap-singapore-1", is_home_region=True)]
        )
        identity.list_availability_domains.return_value = _resp([SimpleNamespace(name="AD-1")])

        vnet = MagicMock()
        vnet.list_vcns.return_value = _resp([SimpleNamespace(id="vcn-1")])
        vnet.list_subnets.return_value = _resp(
            [SimpleNamespace(id="subnet-pub-1", prohibit_public_ip_on_vnic=False)]
        )

        compute = MagicMock()
        compute.list_images.side_effect = [
            _resp([SimpleNamespace(id="img-arm-ubuntu")]),
            _resp([SimpleNamespace(id="img-amd-ubuntu")]),
        ]
        compute.list_instances.return_value = _resp([])
        compute.launch_instance.side_effect = _FakeServiceError(
            500, "InternalError", "Out of host capacity."
        )

        blockstorage = MagicMock()
        blockstorage.list_volumes.return_value = _resp([])
        blockstorage.list_boot_volumes.return_value = _resp([])

        fake_oci.identity.IdentityClient.return_value = identity
        fake_oci.core.ComputeClient.return_value = compute
        fake_oci.core.VirtualNetworkClient.return_value = vnet
        fake_oci.core.BlockstorageClient.return_value = blockstorage

        with tempfile.TemporaryDirectory() as tmpdir:
            pubkey = Path(tmpdir) / "oci_vps_rsa.pub"
            pubkey.write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQTest", encoding="utf-8")

            with (
                patch.object(oci_sniper, "oci", fake_oci),
                patch("deploy.oci_sniper.time.sleep"),
            ):
                rc = oci_sniper.main(["--once", "--ssh-pubkey", str(pubkey)])
            self.assertEqual(rc, 1)

            # Now simulate full quota already claimed -> --once must exit 0 without launch
            compute.launch_instance.reset_mock()
            compute.launch_instance.side_effect = None
            compute.list_images.side_effect = [
                _resp([SimpleNamespace(id="img-arm-ubuntu")]),
                _resp([SimpleNamespace(id="img-amd-ubuntu")]),
            ]
            compute.list_instances.return_value = _resp(
                [
                    _make_instance(
                        "ocid1.inst.a1",
                        "trading-desk-vps",
                        "VM.Standard.A1.Flex",
                        ocpus=2.0,
                        memory_gb=12.0,
                    ),
                    _make_instance("ocid1.inst.e1", "trading-desk-micro-1", "VM.Standard.E2.1.Micro"),
                    _make_instance("ocid1.inst.e2", "trading-desk-micro-2", "VM.Standard.E2.1.Micro"),
                ]
            )
            blockstorage.list_boot_volumes.return_value = _resp(
                [
                    _make_volume("b1", 100),
                    _make_volume("b2", 50),
                    _make_volume("b3", 50),
                ]
            )

            with (
                patch.object(oci_sniper, "oci", fake_oci),
                patch("deploy.oci_sniper.time.sleep"),
            ):
                rc_full = oci_sniper.main(["--once", "--ssh-pubkey", str(pubkey)])
            self.assertEqual(rc_full, 0)
            compute.launch_instance.assert_not_called()


if __name__ == "__main__":
    unittest.main()
