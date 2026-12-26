#!/usr/bin/env python3
"""
Diff Analyzer for DriftGuard

Compares the desired state (Terraform state, rendered Helm templates) with the
live state (boto3 and Kubernetes API responses) and returns one DriftReport per
field that differs.

Only fields present in the desired state are compared, because AWS and
Kubernetes add defaults that nobody wrote. The exceptions, where something
extra in the live state is drift too, are security group rules, AWS tags,
ConfigMap keys, and named list items such as containers and environment
variables.
"""

import hashlib
import ipaddress
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from kubernetes import client as k8s_client
from kubernetes.utils.quantity import parse_quantity

from .models import DriftReport, DriftType, DriftSeverity

logger = logging.getLogger(__name__)

# (protocol, from_port, to_port, source)
Rule = Tuple[str, Optional[int], Optional[int], str]

# Terraform attribute -> key in the EC2 DescribeInstances response
EC2_FIELDS = {
    'ami': 'ImageId',
    'instance_type': 'InstanceType',
    'subnet_id': 'SubnetId',
    'key_name': 'KeyName',
    'private_ip': 'PrivateIpAddress',
    'ebs_optimized': 'EbsOptimized',
    'source_dest_check': 'SourceDestCheck',
}

EC2_METADATA_FIELDS = {
    'http_endpoint': 'HttpEndpoint',
    'http_tokens': 'HttpTokens',
    'http_put_response_hop_limit': 'HttpPutResponseHopLimit',
}

SECURITY_GROUP_TYPES = ('aws_security_group', 'aws_default_security_group')

PROTOCOL_NUMBERS = {'1': 'icmp', '6': 'tcp', '17': 'udp', '58': 'icmpv6', 'all': '-1'}

# Fields that identify an item in a Kubernetes list, most specific first
LIST_KEYS = ('mountPath', 'name', 'containerPort', 'port')

QUANTITY_PATH = re.compile(r'\.((limits|requests)\.[^\[]+|sizeLimit)$')

SENSITIVE_NAME = re.compile(r'passw|secret|token|credential|private|api_?key|access_?key', re.IGNORECASE)
SETTING_PATH = re.compile(r'\[([^\]]*)\]\.value$|^data\.(.+)$')
REDACTED = '<redacted>'


class DiffAnalyzer:
    """Analyzer for computing differences between desired and live states"""

    def __init__(self):
        self.seen_drifts = set()  # Track seen drift IDs to prevent duplicates
        self.failed = False  # True if any comparison failed, so "no drift" can't be trusted

    def compute_diffs(self, desired_state: Dict[str, Any], live_state: Dict[str, Any]) -> List[DriftReport]:
        """
        Compute differences between desired and live states

        Args:
            desired_state: The desired state from IaC
            live_state: The live state from cloud/K8s

        Returns:
            List of DriftReport objects. If the comparison fails the list is
            empty and `self.failed` is set.
        """
        logger.info("Computing differences between desired and live states...")

        try:
            if 'resources' in desired_state and 'ec2_instances' in live_state:
                diffs = self._compare_aws_resources(desired_state, live_state)
            elif 'deployments' in desired_state and 'deployments' in live_state:
                diffs = self._compare_k8s_resources(desired_state, live_state)
            elif 'topics' in desired_state and 'topics' in live_state:
                diffs = self._compare_kafka_resources(desired_state, live_state)
            else:
                diffs = self._compare_generic_resources(desired_state, live_state)
        except Exception as e:
            logger.error(f"Error computing diffs: {e}", exc_info=True)
            self.failed = True
            return []

        new_diffs = []
        for diff in diffs:
            if diff.drift_id not in self.seen_drifts:
                self.seen_drifts.add(diff.drift_id)
                new_diffs.append(diff)

        logger.info(f"Computed {len(new_diffs)} unique differences")
        return new_diffs

    def _report(self, drift_type: DriftType, resource_type: str, resource_id: str,
                field_path: str, expected: Any, actual: Any) -> DriftReport:
        """Build a report. The policy engine sets the final severity."""
        key = f"{resource_type}|{resource_id}|{field_path}"
        return DriftReport(
            drift_id=hashlib.sha256(key.encode()).hexdigest()[:16],
            resource_type=resource_type,
            resource_id=resource_id,
            drift_type=drift_type,
            field_path=field_path,
            expected_value=expected,
            actual_value=actual,
            severity=DriftSeverity.WARNING,
            timestamp=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        )

    # ------------------------------------------------------------------ AWS

    def _compare_aws_resources(self, desired_state: Dict[str, Any], live_state: Dict[str, Any]) -> List[DriftReport]:
        """Compare EC2 instances and security groups with what AWS returned"""
        region = live_state.get('region')
        resources = [
            r for r in desired_state.get('resources', [])
            if r.get('mode') != 'data' and self._in_region(r, region)
        ]
        live_instances = {
            i['InstanceId']: i
            for reservation in live_state.get('ec2_instances', {}).get('Reservations', [])
            for i in reservation.get('Instances', [])
            if i.get('State', {}).get('Name') not in ('terminated', 'shutting-down')
        }
        live_groups = {
            g['GroupId']: g
            for g in live_state.get('security_groups', {}).get('SecurityGroups', [])
        }

        diffs = []
        for resource in resources:
            if resource.get('type') == 'aws_instance':
                diffs.extend(self._compare_instance(resource, live_instances))
        diffs.extend(self._compare_security_groups(resources, live_groups))
        return diffs

    @staticmethod
    def _in_region(resource: Dict[str, Any], region: Optional[str]) -> bool:
        """False if the resource's ARN shows it is in a region that wasn't scanned"""
        parts = str(resource.get('values', {}).get('arn') or '').split(':')
        if not region or len(parts) < 4 or not parts[3] or parts[3] == region:
            return True
        logger.info(f"Skipping {resource.get('address')}: it is in {parts[3]}, not {region}")
        return False

    @staticmethod
    def _aws_id(resource: Dict[str, Any]) -> str:
        return resource.get('address') or f"{resource.get('type')}.{resource.get('name')}"

    def _compare_instance(self, resource: Dict[str, Any], live_instances: Dict[str, Any]) -> List[DriftReport]:
        values = resource.get('values', {})
        resource_id = self._aws_id(resource)
        live = live_instances.get(values.get('id'))
        if live is None:
            return [self._report(DriftType.AWS, 'aws_instance', resource_id, 'exists', True, False)]

        # (field path, expected, actual)
        checks = [(field, values.get(field), live.get(key)) for field, key in EC2_FIELDS.items()]

        if values.get('monitoring') is not None:
            state = live.get('Monitoring', {}).get('State')
            checks.append(('monitoring', values['monitoring'], state in ('enabled', 'pending')))

        if values.get('iam_instance_profile') is not None:
            profile = live.get('IamInstanceProfile', {}).get('Arn', '').split('/')[-1]
            checks.append(('iam_instance_profile', values['iam_instance_profile'], profile))

        if values.get('vpc_security_group_ids') is not None:
            live_ids = sorted(g['GroupId'] for g in live.get('SecurityGroups', []))
            checks.append(('vpc_security_group_ids', sorted(values['vpc_security_group_ids']), live_ids))

        for options in values.get('metadata_options') or []:
            for field, key in EC2_METADATA_FIELDS.items():
                checks.append((
                    f'metadata_options.{field}', options.get(field), live.get('MetadataOptions', {}).get(key)))

        diffs = [
            self._report(DriftType.AWS, 'aws_instance', resource_id, field, expected, actual)
            for field, expected, actual in checks
            # None means Terraform doesn't manage the field. AWS omits empty strings.
            if expected is not None and expected != ('' if actual is None and expected == '' else actual)
        ]
        diffs.extend(self._compare_tags('aws_instance', resource_id, values, live))
        return diffs

    def _compare_tags(self, resource_type: str, resource_id: str,
                      values: Dict[str, Any], live: Dict[str, Any]) -> List[DriftReport]:
        """Compare tags both ways. tags_all includes the provider's default_tags."""
        expected = values.get('tags_all')
        if expected is None:
            expected = values.get('tags')
        if expected is None:
            return []
        # AWS reserves the aws: prefix for tags it adds itself
        actual = {t['Key']: t['Value'] for t in live.get('Tags', []) if not t['Key'].startswith('aws:')}
        return [
            self._report(DriftType.AWS, resource_type, resource_id, f'tags.{key}', expected.get(key), actual.get(key))
            for key in sorted(set(expected) | set(actual))
            if expected.get(key) != actual.get(key)
        ]

    def _compare_security_groups(self, resources: List[Dict[str, Any]],
                                 live_groups: Dict[str, Any]) -> List[DriftReport]:
        """
        Compare security group rules as sets.

        Terraform can define rules inside the group or as separate resources, so
        both are combined per group before comparing.
        """
        groups = {}  # group id -> resource, for groups managed in this state
        expected = {}  # (group id, direction) -> {rule: id of the resource that defines it}

        for resource in resources:
            values = resource.get('values', {})
            if resource.get('type') in SECURITY_GROUP_TYPES:
                group_id = values.get('id')
                groups[group_id] = resource
                for direction in ('ingress', 'egress'):
                    if values.get(direction) is not None:
                        rules = expected.setdefault((group_id, direction), {})
                        for block in values[direction]:
                            for rule in self._terraform_rules(block, group_id):
                                rules[rule] = self._aws_id(resource)
            else:
                direction = self._rule_direction(resource)
                if direction:
                    group_id = values.get('security_group_id')
                    rules = expected.setdefault((group_id, direction), {})
                    for rule in self._terraform_rules(values, group_id):
                        rules[rule] = self._aws_id(resource)

        diffs = []
        for group_id, resource in groups.items():
            resource_id = self._aws_id(resource)
            if group_id not in live_groups:
                diffs.append(self._report(DriftType.AWS, 'aws_security_group', resource_id, 'exists', True, False))
            else:
                diffs.extend(self._compare_tags(
                    'aws_security_group', resource_id, resource.get('values', {}), live_groups[group_id]))

        for (group_id, direction), rules in expected.items():
            if group_id in groups and group_id not in live_groups:
                continue  # Already reported as missing
            live = self._live_rules(live_groups.get(group_id, {}), direction)

            for rule in sorted(set(rules) - live, key=str):
                diffs.append(self._report(
                    DriftType.AWS, 'aws_security_group', rules[rule],
                    f'{direction}[{self._rule_text(rule)}]', self._rule_text(rule), None))

            # Without the group itself in the state, extra rules may be managed elsewhere
            if group_id in groups:
                for rule in sorted(live - set(rules), key=str):
                    diffs.append(self._report(
                        DriftType.AWS, 'aws_security_group', self._aws_id(groups[group_id]),
                        f'{direction}[{self._rule_text(rule)}]', None, self._rule_text(rule)))
        return diffs

    @staticmethod
    def _rule_direction(resource: Dict[str, Any]) -> Optional[str]:
        return {
            'aws_security_group_rule': resource.get('values', {}).get('type'),
            'aws_vpc_security_group_ingress_rule': 'ingress',
            'aws_vpc_security_group_egress_rule': 'egress',
        }.get(resource.get('type'))

    @staticmethod
    def _rule(protocol: Any, from_port: Any, to_port: Any, source: str) -> Rule:
        """Normalize a rule so equal rules from Terraform and AWS compare equal"""
        protocol = str(protocol).lower()
        protocol = PROTOCOL_NUMBERS.get(protocol, protocol)
        if protocol == '-1':
            from_port = to_port = None  # All ports. Terraform stores 0, AWS omits them.
        if source.startswith(('sg-', 'pl-')):
            return protocol, from_port, to_port, source
        if '/sg-' in source:
            source = source.split('/')[-1]  # Terraform prefixes other accounts' groups with the account id
        else:
            try:
                source = str(ipaddress.ip_network(source, strict=False))
            except ValueError:
                pass
        return protocol, from_port, to_port, source

    def _terraform_rules(self, block: Dict[str, Any], group_id: str) -> Set[Rule]:
        """Expand one Terraform rule block into one rule per source"""
        sources = []
        for field in ('cidr_blocks', 'ipv6_cidr_blocks', 'prefix_list_ids', 'security_groups'):
            sources.extend(block.get(field) or [])
        for field in ('cidr_ipv4', 'cidr_ipv6', 'prefix_list_id',
                      'source_security_group_id', 'referenced_security_group_id'):
            if block.get(field):
                sources.append(block[field])
        if block.get('self'):
            sources.append(group_id)
        protocol = block.get('protocol') or block.get('ip_protocol')
        return {self._rule(protocol, block.get('from_port'), block.get('to_port'), s) for s in sources}

    def _live_rules(self, group: Dict[str, Any], direction: str) -> Set[Rule]:
        """Expand a group's boto3 IpPermissions into one rule per source"""
        rules = set()
        for permission in group.get('IpPermissions' if direction == 'ingress' else 'IpPermissionsEgress', []):
            sources = [r['CidrIp'] for r in permission.get('IpRanges', [])]
            sources += [r['CidrIpv6'] for r in permission.get('Ipv6Ranges', [])]
            sources += [r['PrefixListId'] for r in permission.get('PrefixListIds', [])]
            sources += [r['GroupId'] for r in permission.get('UserIdGroupPairs', [])]
            for source in sources:
                rules.add(self._rule(
                    permission['IpProtocol'], permission.get('FromPort'), permission.get('ToPort'), source))
        return rules

    @staticmethod
    def _rule_text(rule: Rule) -> str:
        protocol, from_port, to_port, source = rule
        if protocol == '-1':
            return f'all traffic, {source}'
        ports = from_port if from_port == to_port else f'{from_port}-{to_port}'
        return f'{protocol} {ports}, {source}'

    # ----------------------------------------------------------- Kubernetes

    def _compare_k8s_resources(self, desired_state: Dict[str, Any], live_state: Dict[str, Any]) -> List[DriftReport]:
        """Compare rendered Helm manifests with the objects in the cluster"""
        if live_state.get('unavailable'):
            logger.warning("No live Kubernetes state was collected, skipping the comparison")
            self.failed = True
            return []

        diffs = []
        for kind, resource_type, field in (
            ('deployments', 'k8s_deployment', 'spec'),
            ('services', 'k8s_service', 'spec'),
            ('configmaps', 'k8s_configmap', 'data'),
        ):
            live_objects = self._k8s_items(live_state.get(kind))
            for desired in desired_state.get(kind) or []:
                if not isinstance(desired, dict):
                    continue
                metadata = desired.get('metadata') or {}
                if 'helm.sh/hook' in (metadata.get('annotations') or {}):
                    continue  # Hooks run once and are often deleted afterwards

                name, namespace = metadata.get('name', 'unknown'), metadata.get('namespace')
                matches = [
                    o for o in live_objects
                    if o['metadata']['name'] == name and namespace in (None, o['metadata'].get('namespace'))
                ]
                if len(matches) > 1:
                    # The manifest names no namespace and the cluster has several candidates
                    logger.warning(f"{resource_type} {name} exists in several namespaces, skipping it")
                    continue
                if not matches:
                    diffs.append(self._report(
                        DriftType.KUBERNETES, resource_type, f"{namespace or 'default'}/{name}",
                        'exists', True, False))
                    continue

                live = matches[0]
                resource_id = f"{live['metadata'].get('namespace', 'default')}/{name}"
                for path, expected, actual in self._compare_values(
                        desired.get(field) or {}, live.get(field) or {}, field):
                    diffs.append(self._report(
                        DriftType.KUBERNETES, resource_type, resource_id, path, expected, actual))
                if kind == 'configmaps':
                    for key in sorted(set(live.get(field) or {}) - set(desired.get(field) or {})):
                        path = f'{field}.{key}'
                        diffs.append(self._report(
                            DriftType.KUBERNETES, resource_type, resource_id, path,
                            None, self._redact(path, live[field][key])))
        return diffs

    @staticmethod
    def _k8s_items(objects: Any) -> List[Dict[str, Any]]:
        """Return plain dicts with API field names from a client list object, a dict or a list"""
        plain = k8s_client.ApiClient().sanitize_for_serialization(objects) or []
        return plain.get('items') or [] if isinstance(plain, dict) else plain

    def _compare_values(self, expected: Any, actual: Any, path: str) -> Iterable[Tuple[str, Any, Any]]:
        """Yield (path, expected, actual) for every desired value that differs in the live object"""
        if expected is None or (not expected and actual is None):
            return  # Not set, or an empty value that the API server drops

        if isinstance(expected, dict) and isinstance(actual, dict):
            for key, value in expected.items():
                yield from self._compare_values(value, actual.get(key), f'{path}.{key}')
        elif isinstance(expected, list) and isinstance(actual, list):
            yield from self._compare_lists(expected, actual, path)
        elif not self._equal(expected, actual, path):
            yield path, self._redact(path, expected), self._redact(path, actual)

    def _compare_lists(self, expected: list, actual: list, path: str) -> Iterable[Tuple[str, Any, Any]]:
        key = self._list_key(expected, actual)
        if key:
            expected_items = {item[key]: item for item in expected}
            actual_items = {item[key]: item for item in actual}
            for name in list(expected_items) + [n for n in actual_items if n not in expected_items]:
                item_path = f'{path}[{name}]'
                if name in expected_items and name in actual_items:
                    yield from self._compare_values(expected_items[name], actual_items[name], item_path)
                else:
                    yield (item_path, self._redact(item_path, expected_items.get(name)),
                           self._redact(item_path, actual_items.get(name)))
        elif len(expected) == len(actual):
            for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
                yield from self._compare_values(expected_item, actual_item, f'{path}[{index}]')
        else:
            yield path, self._redact(path, expected), self._redact(path, actual)

    @staticmethod
    def _list_key(expected: list, actual: list) -> Optional[str]:
        """Find a field that uniquely identifies the items on both sides, so order doesn't matter"""
        items = expected + actual
        if not all(isinstance(item, dict) for item in items):
            return None
        for key in LIST_KEYS:
            if all(key in item for item in items) and all(
                    len({item[key] for item in side}) == len(side) for side in (expected, actual)):
                return key
        return None

    @staticmethod
    def _equal(expected: Any, actual: Any, path: str) -> bool:
        if expected == actual:
            return True
        if QUANTITY_PATH.search(path) and actual is not None:
            # The API server rewrites quantities, for example 1000m to 1
            try:
                return Decimal(parse_quantity(expected)) == Decimal(parse_quantity(actual))
            except ValueError:
                return False
        return False

    @classmethod
    def _redact(cls, path: str, value: Any) -> Any:
        """
        Hide environment variables and ConfigMap entries whose name suggests a
        secret, because reports go to logs and S3
        """
        if isinstance(value, list):
            return [cls._redact(path, item) for item in value]
        if isinstance(value, dict):
            if 'value' in value and SENSITIVE_NAME.search(str(value.get('name', ''))):
                return {**value, 'value': REDACTED}
            return {key: cls._redact(f'{path}.{key}', item) for key, item in value.items()}
        name = SETTING_PATH.search(path)
        if value is not None and name and SENSITIVE_NAME.search(name.group(1) or name.group(2)):
            return REDACTED
        return value

    # ---------------------------------------------------------------- Kafka

    def _compare_kafka_resources(self, desired_state: Dict[str, Any], live_state: Dict[str, Any]) -> List[DriftReport]:
        """Compare Kafka topics. Broker settings are strings, so values are compared as strings."""
        live_topics = {t['name']: t for t in live_state.get('topics', [])}

        diffs = []
        for topic in desired_state.get('topics', []):
            name = topic.get('name', 'unknown')
            live = live_topics.get(name)
            if live is None:
                diffs.append(self._report(DriftType.KAFKA, 'kafka_topic', name, 'exists', True, False))
                continue

            checks = [
                ('config.partitions', topic.get('partitions'), live.get('partitions')),
                ('config.replication.factor', topic.get('replication_factor'), live.get('replication_factor')),
            ]
            for key, expected in (topic.get('config') or {}).items():
                checks.append((f'config.{key}', expected, live.get('config', {}).get(key)))

            for path, expected, actual in checks:
                if expected is not None and self._kafka_text(expected) != self._kafka_text(actual):
                    diffs.append(self._report(DriftType.KAFKA, 'kafka_topic', name, path, expected, actual))
        return diffs

    @staticmethod
    def _kafka_text(value: Any) -> str:
        return str(value).lower() if isinstance(value, bool) else str(value)

    # -------------------------------------------------------------- Generic

    def _compare_generic_resources(self, desired_state: Dict[str, Any], live_state: Dict[str, Any]) -> List[DriftReport]:
        """Compare generic resources between desired and live states"""
        live_flat = self._flatten_dict(live_state)
        return [
            self._report(DriftType.AWS, 'generic', 'unknown', path, expected, live_flat.get(path))
            for path, expected in self._flatten_dict(desired_state).items()
            if expected != live_flat.get(path)
        ]

    def _flatten_dict(self, d: Dict[str, Any], parent_key: str = '', sep: str = '.') -> Dict[str, Any]:
        """
        Flatten a nested dictionary for easier comparison

        Args:
            d: Dictionary to flatten
            parent_key: Parent key for nested fields
            sep: Separator for nested keys

        Returns:
            Flattened dictionary with dot notation keys
        """
        items = []
        for k, v in d.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else k
            if isinstance(v, dict):
                items.extend(self._flatten_dict(v, new_key, sep=sep).items())
            else:
                items.append((new_key, v))
        return dict(items)
