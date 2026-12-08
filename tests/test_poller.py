"""Host selection (spec §8, §9) against a mocked AWS: garbage collection,
reuse, the launch loop, and the setup of a launched instance. Each test
checks the alias that comes back and the calls that were made, in order."""
import contextlib
import unittest
from unittest import mock

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run_remote"))

import localstate  # pylint: disable=wrong-import-position
import models  # pylint: disable=wrong-import-position
from aws import build, config, ec2, gpu_instance_types, poller  # pylint: disable=wrong-import-position
from aws.definition import Definition  # pylint: disable=wrong-import-position
from openshift import pods as ocp_pods  # pylint: disable=wrong-import-position

GPU = {"g6.xlarge": {"gpu_count": 1, "regions": ["us-east-1", "us-west-2"],
                     "prices": {"us-east-1": 0.8, "us-west-2": 1.2}}}
CPU = {"m7i.large": {"gpu_count": 0, "regions": ["us-east-1", "us-west-2"],
                     "prices": {"us-east-1": 0.10, "us-west-2": 0.12}}}
WARM = {"ImageId": "ami-warm", "RootDeviceName": "/dev/sda1"}


def definition(ami, build_id, user, root_volume_size=30, label=None):
    return Definition(
        ami=ami, path=Path("/defs") / (label or ami.split("/")[-1]), owner="123", name="Stock-*", user=user,
        root_volume_size=root_volume_size, max_reboots=0, build_id=build_id,
    )


# An image built from a definition in a project, and the one that ships.
ISABELLE = definition("./ami/isabelle", "id-isabelle", "fedora")
RHEL = definition("rhel-10-cuda", "id-rhel", "ec2-user", root_volume_size=200)


def filters(**keys):
    return [models.InstanceFilter(**keys)]


def instance(alias, build_id, region="us-east-1", instance_type="m7i.large", root_volume_size=30):
    tags = [{"Key": "ssh-alias", "Value": alias}]
    if build_id:
        tags.append({"Key": config.BUILD_ID_TAG, "Value": build_id})
    return region, {
        "State": {"Name": "running"}, "InstanceType": instance_type, "PublicIpAddress": "9.9.9.9",
        "SecurityGroups": [{"GroupId": "sg-x"}], "Tags": tags, "TestRootVolumeSize": root_volume_size,
    }


# pylint: disable-next=too-many-arguments
def request(instance_filters, image, *, root_volume_size=None, instances=(), warm=None,
            claim_ok=lambda alias: True, hook_fails=False, launch=lambda region: "i-1"):
    """Runs poller.request_instance with AWS mocked. Returns (the alias or
    the error, the calls made as short strings).

    The launch loop has no limit (spec §8.7.4), so `launch` must succeed
    for some candidate: the mock stops a test that would spin forever."""
    calls = []

    def record(name, result=None):
        def function(*args, **_kwargs):
            calls.append((name, args))
            return result(*args) if callable(result) else result
        return function

    attempts = []

    def guarded_launch(region, *_args):
        attempts.append(region)
        if len(attempts) > 50:
            raise AssertionError("the launch loop is spinning: no candidate of this test can launch")
        return launch(region)

    def idle_hook(alias):
        calls.append(("idle_hook", (alias,)))
        if hook_fails:
            raise RuntimeError("hook failed")

    patches = [
        (gpu_instance_types, "ensure_fresh", lambda: dict(GPU)),
        (gpu_instance_types, "ensure_cpu_types", lambda names: {name: CPU[name] for name in names}),
        (ec2, "list_regions", lambda *a: ["us-east-1", "us-west-2"]),
        (ec2, "managed_instances", lambda region: [i for r, i in instances if r == region]),
        (ec2, "all_managed_instances", lambda regions: list(instances)),
        (ec2, "client_for", lambda region: "client-" + region),
        (ec2, "collect_security_groups", record("gc_groups")),
        (ec2, "ensure_key_pair", lambda *a: None),
        (ec2, "key_pair_name", lambda: "run-remote-abc"),
        (ec2, "create_security_group", record("create_group", lambda client, alias, ports: "sg-" + client[-9:])),
        (ec2, "delete_security_group", record("delete_group", True)),
        (ec2, "set_instance_ports", record("set_ports")),
        (ec2, "find_stock_ami", record("find_stock", ("ami-stock", "/dev/sda1"))),
        (ec2, "try_run_instance", record("run", lambda region, *args: (sizes.append(args[5][0]["Ebs"]["VolumeSize"]),
                                                                        guarded_launch(region))[1])),
        (ec2, "wait_for_running", lambda region, instance_id: (instance_id, "1.2.3.4", region)),
        (ec2, "terminate_instance", record("terminate")),
        (build, "collect_amis", record("gc_amis")),
        (build, "current_warm", lambda client, build_id: warm),
        (build, "wait_for_ssh", lambda alias: None),
        (build, "run_build", record("build")),
        (build, "register_ami", record("register")),
        (build, "touch_last_used", record("touch")),
        (build, "install_idle_hook", idle_hook),
        (localstate, "write_instance_alias", record("write_alias")),
        (localstate, "remove_alias", record("remove_alias")),
        (localstate, "aliases", lambda: ["automanaged-1", "ocp-0"]),
        (localstate, "alias_region", lambda alias: "us-east-1"),
        (localstate, "public_key", lambda: "key"),
        (ocp_pods, "load_pod_types", lambda: {}),
        (poller.time, "sleep", lambda seconds: None),
        (poller, "_root_volume_size", lambda inst, client: inst["TestRootVolumeSize"]),
    ]
    sizes = []

    def claim(alias):
        calls.append(("claim", (alias,)))
        return claim_ok(alias)

    with contextlib.ExitStack() as stack:
        for target, name, value in patches:
            stack.enter_context(mock.patch.object(target, name, value))
        stack.enter_context(mock.patch("builtins.print", lambda *a, **k: None))
        try:
            outcome = poller.request_instance(instance_filters, image, root_volume_size, [8000], claim)
        except RuntimeError as error:
            outcome = f"ERROR: {error}"

    brief = []
    for name, args in calls:
        if name == "run":
            brief.append(f"run({args[0]},{args[2]},{sizes.pop(0)}GB)")
        elif name in ("claim", "idle_hook", "remove_alias"):
            brief.append(f"{name}({args[0]})")
        elif name == "write_alias":
            brief.append(f"alias({args[0]},{args[3]})")
        elif name == "create_group":
            brief.append(f"create_group({args[0][-9:]})")
        elif name in ("gc_groups", "gc_amis"):
            brief.append(f"{name}({args[1]})")
        else:
            brief.append(name)
    return outcome, brief


CPU_FILTERS = filters(instanceTypes=["m7i.large"], regions=["us-*"])
# Garbage collection in both candidate regions; the alias automanaged-1 has
# no live instance, so it goes.
GC = ["gc_groups(us-east-1)", "gc_amis(us-east-1)", "remove_alias(automanaged-1)",
      "gc_groups(us-west-2)", "gc_amis(us-west-2)"]


class HostSelection(unittest.TestCase):
    def test_garbage_collection_comes_first(self):
        _outcome, calls = request(CPU_FILTERS, ISABELLE)
        self.assertEqual(calls[:5], GC)

    def test_cold_launch_builds_installs_the_hook_and_registers(self):
        outcome, calls = request(CPU_FILTERS, ISABELLE)
        self.assertEqual(outcome, "automanaged-2")
        self.assertEqual(calls[5:], [
            "create_group(us-east-1)", "find_stock", "run(us-east-1,m7i.large,30GB)",
            "alias(automanaged-2,fedora)", "build", "idle_hook(automanaged-2)", "register",
            "claim(automanaged-2)",
        ])

    def test_a_cold_build_uses_the_definitions_size_whatever_the_profile_asks(self):
        _outcome, calls = request(CPU_FILTERS, ISABELLE, root_volume_size=100)
        self.assertIn("run(us-east-1,m7i.large,30GB)", calls)

    def test_a_warm_launch_uses_the_profiles_size(self):
        outcome, calls = request(CPU_FILTERS, ISABELLE, root_volume_size=100, warm=WARM)
        self.assertEqual(outcome, "automanaged-2")
        self.assertIn("run(us-east-1,m7i.large,100GB)", calls)
        self.assertNotIn("find_stock", calls)
        self.assertNotIn("build", calls)
        self.assertNotIn("idle_hook(automanaged-2)", calls)

    def test_a_free_instance_with_the_build_id_is_reused(self):
        outcome, calls = request(CPU_FILTERS, ISABELLE, instances=[instance("automanaged-3", "id-isabelle")])
        self.assertEqual(outcome, "automanaged-3")
        self.assertEqual(calls[-3:], ["alias(automanaged-3,fedora)", "claim(automanaged-3)", "set_ports"])
        self.assertFalse(any(call.startswith("run(") for call in calls))

    def test_an_instance_with_too_small_a_root_volume_is_not_reused(self):
        outcome, _calls = request(
            CPU_FILTERS, ISABELLE, root_volume_size=100, instances=[instance("automanaged-3", "id-isabelle")]
        )
        self.assertEqual(outcome, "automanaged-4")

    def test_a_busy_instance_is_not_reused(self):
        outcome, calls = request(
            CPU_FILTERS, ISABELLE, instances=[instance("automanaged-3", "id-isabelle")],
            claim_ok=lambda alias: alias != "automanaged-3",
        )
        self.assertEqual(outcome, "automanaged-4")
        self.assertIn("claim(automanaged-3)", calls)
        self.assertIn("run(us-east-1,m7i.large,30GB)", calls)
        self.assertNotIn("set_ports", calls)

    def test_an_instance_of_another_build_id_is_not_reused(self):
        for tag in ("id-other", None):
            outcome, _calls = request(CPU_FILTERS, ISABELLE, instances=[instance("automanaged-3", tag)])
            self.assertEqual(outcome, "automanaged-4")

    def test_a_filter_without_types_never_takes_a_cpu_instance(self):
        outcome, calls = request(
            filters(regions=["us-east-1"]), RHEL, instances=[instance("automanaged-3", "id-rhel")], warm=WARM
        )
        self.assertEqual(outcome, "automanaged-4")
        self.assertIn("run(us-east-1,g6.xlarge,200GB)", calls)

    def test_a_built_image_may_use_a_type_without_a_gpu(self):
        # Which devices an image needs is the recipe's concern (spec §8.4.5).
        outcome, calls = request(CPU_FILTERS, RHEL, warm=WARM)
        self.assertEqual(outcome, "automanaged-2")
        self.assertIn("run(us-east-1,m7i.large,200GB)", calls)

    def test_an_instance_whose_setup_fails_is_terminated(self):
        outcome, calls = request(CPU_FILTERS, ISABELLE, hook_fails=True)
        self.assertEqual(outcome, "ERROR: hook failed")
        self.assertEqual(calls[-4:-1], ["idle_hook(automanaged-2)", "terminate", "remove_alias(automanaged-2)"])
        self.assertNotIn("register", calls)
        self.assertNotIn("claim(automanaged-2)", calls)

    def test_a_capacity_or_quota_error_moves_on(self):
        # try_run_instance gives None for both kinds of error.
        outcome, calls = request(
            CPU_FILTERS, ISABELLE, launch=lambda region: None if region == "us-east-1" else "i-2"
        )
        self.assertEqual(outcome, "automanaged-2")
        self.assertEqual(
            [call for call in calls if call.startswith("run(")],
            ["run(us-east-1,m7i.large,30GB)", "run(us-west-2,m7i.large,30GB)"],
        )
        # The group made in the region where nothing launched is deleted.
        self.assertIn("delete_group", calls)

    def test_quota_errors_count_as_no_capacity(self):
        self.assertIn("VcpuLimitExceeded", ec2.QUOTA_ERROR_CODES)
        self.assertIn("InsufficientInstanceCapacity", ec2.CAPACITY_ERROR_CODES)

    def test_the_price_cap_is_checked_in_the_candidate_region(self):
        # 0.10 in us-east-1, 0.12 in us-west-2: only us-east-1 is under 0.11.
        capped = filters(instanceTypes=["m7i.large"], maxHourlyCost=0.11)
        candidates = poller._candidates_for_filters(  # pylint: disable=protected-access
            capped, dict(CPU), ["us-east-1", "us-west-2"]
        )
        self.assertEqual(candidates, {("us-east-1", "m7i.large")})

    def test_warm_launch_touches_the_warm_ami(self):
        outcome, calls = request(filters(regions=["us-east-1"]), RHEL, warm=WARM)
        self.assertEqual(outcome, "automanaged-2")
        self.assertEqual(calls[-4:], ["run(us-east-1,g6.xlarge,200GB)", "alias(automanaged-2,ec2-user)", "touch",
                                      "claim(automanaged-2)"])

    def test_reuse_marks_the_warm_ami_of_the_same_build_id(self):
        outcome, calls = request(
            filters(regions=["us-*"]), RHEL,
            instances=[instance("automanaged-5", "id-rhel", instance_type="g6.xlarge", root_volume_size=200)],
            warm=WARM,
        )
        self.assertEqual(outcome, "automanaged-5")
        self.assertEqual(calls[-2:], ["set_ports", "touch"])

    def test_an_ec2_type_needs_an_ami(self):
        outcome, calls = request(CPU_FILTERS, None)
        self.assertTrue(outcome.startswith("ERROR: instanceFilters can select an EC2 instance type"))
        self.assertEqual(calls, [])


class SecurityGroupRules(unittest.TestCase):
    def test_port_22_and_the_profile_ports(self):
        rules = ec2._ingress([9090, 8000])  # pylint: disable=protected-access
        self.assertEqual(rules[0], {"IpProtocol": "-1", "IpRanges": [{"CidrIp": "172.31.0.0/16"}]})
        self.assertEqual([rule["FromPort"] for rule in rules[1:]], [22, 8000, 9090])
        self.assertEqual({rule["IpRanges"][0]["CidrIp"] for rule in rules[1:]}, {"0.0.0.0/0"})


if __name__ == "__main__":
    unittest.main()
