from __future__ import annotations

# A key pair is named after the key it holds: this prefix, then a
# fingerprint of the key.
KEY_PAIR_PREFIX = "run-remote-"
PROJECT_TAG = "aws_manage_managed"

# A warm AMI and an instance are each tagged with the build-id of the AMI
# definition they were built from (definition.py); it alone identifies a
# definition's images.
BUILD_ID_TAG = "run-remote-build-id"
# Each instance has a security group of its own, named with this prefix.
SECURITY_GROUP_PREFIX = "run-remote-"
# AWS allows no apostrophe in a description.
SECURITY_GROUP_DESCRIPTION = "run-remote: the group of one instance"
# 172.31.0.0/16 is the standard AWS default-VPC CIDR in every region.
VPC_CIDR = "172.31.0.0/16"
# A group this young may belong to a launch that is still under way.
SECURITY_GROUP_MIN_AGE_SECONDS = 600

# AWS's Pricing API only serves requests from us-east-1.
PRICING_REGION = "us-east-1"

WARM_MAX_AGE_DAYS = 7
