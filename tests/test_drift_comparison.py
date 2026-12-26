#!/usr/bin/env python3
"""
Tests for the field-by-field comparison in DiffAnalyzer.

The live fixtures have the shape boto3 and the Kubernetes API return, including
the defaults and rewritten values that must not be reported as drift.
"""

import copy
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, ROOT)
from kubernetes import client
from agent.detectors.aws_detector import AWSDetector
from agent.diff_analyzer import DiffAnalyzer
from agent.models import DriftSeverity
from agent.policy_engine import PolicyEngine

POLICIES = {
    'drift_rules': {
        'ignore': ['aws_instance.tags.Terraform'],
        'critical': ['aws_security_group.ingress', 'k8s_deployment.spec.template.spec.containers.image'],
    }
}


def compare(desired, live):
    """Return {field path: (expected, actual)}"""
    analyzer = DiffAnalyzer()
    diffs = analyzer.compute_diffs(desired, live)
    assert not analyzer.failed
    return {d.field_path: (d.expected_value, d.actual_value) for d in diffs}


def rule_block(protocol, from_port, to_port, **sources):
    block = {'protocol': protocol, 'from_port': from_port, 'to_port': to_port, 'description': '',
             'cidr_blocks': [], 'ipv6_cidr_blocks': [], 'prefix_list_ids': [], 'security_groups': [], 'self': False}
    return {**block, **sources}


class TestAWSComparison(unittest.TestCase):

    def setUp(self):
        self.instance = {
            'type': 'aws_instance', 'name': 'web', 'mode': 'managed', 'address': 'aws_instance.web',
            'values': {
                'id': 'i-1', 'arn': 'arn:aws:ec2:us-east-1:123456789012:instance/i-1', 'ami': 'ami-1',
                'instance_type': 't3.micro', 'subnet_id': 'subnet-1', 'key_name': '', 'monitoring': False,
                'iam_instance_profile': 'web', 'vpc_security_group_ids': ['sg-2', 'sg-1'], 'ebs_optimized': None,
                'metadata_options': [{'http_endpoint': 'enabled', 'http_tokens': 'required'}],
                'tags': {'Name': 'web'}, 'tags_all': {'Name': 'web', 'Team': 'platform'},
            },
        }
        self.group = {
            'type': 'aws_security_group', 'name': 'web', 'mode': 'managed', 'address': 'aws_security_group.web',
            'values': {
                'id': 'sg-1', 'tags': None,
                'ingress': [
                    rule_block('tcp', 443, 443, cidr_blocks=['0.0.0.0/0'], ipv6_cidr_blocks=['::/0']),
                    rule_block('-1', 0, 0, self=True),
                ],
                'egress': [rule_block('-1', 0, 0, cidr_blocks=['0.0.0.0/0'])],
            },
        }
        self.live_instance = {
            'InstanceId': 'i-1', 'ImageId': 'ami-1', 'InstanceType': 't3.micro', 'SubnetId': 'subnet-1',
            'State': {'Name': 'running'}, 'Monitoring': {'State': 'disabled'}, 'EbsOptimized': True,
            'IamInstanceProfile': {'Arn': 'arn:aws:iam::123456789012:instance-profile/web', 'Id': 'x'},
            'SecurityGroups': [{'GroupId': 'sg-1', 'GroupName': 'a'}, {'GroupId': 'sg-2', 'GroupName': 'b'}],
            'MetadataOptions': {'HttpEndpoint': 'enabled', 'HttpTokens': 'required', 'HttpPutResponseHopLimit': 2},
            'Tags': [{'Key': 'Team', 'Value': 'platform'}, {'Key': 'Name', 'Value': 'web'},
                     {'Key': 'aws:autoscaling:groupName', 'Value': 'asg'}],
        }
        self.live_group = {
            'GroupId': 'sg-1',
            'IpPermissions': [
                {'IpProtocol': '-1', 'IpRanges': [], 'UserIdGroupPairs': [{'GroupId': 'sg-1'}]},
                {'IpProtocol': 'tcp', 'FromPort': 443, 'ToPort': 443, 'IpRanges': [{'CidrIp': '0.0.0.0/0'}],
                 'Ipv6Ranges': [{'CidrIpv6': '::/0'}], 'PrefixListIds': [], 'UserIdGroupPairs': []},
            ],
            'IpPermissionsEgress': [{'IpProtocol': '-1', 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]}],
        }

    def compare(self, *resources):
        live = {
            'ec2_instances': {'Reservations': [{'Instances': [self.live_instance]}]},
            'security_groups': {'SecurityGroups': [self.live_group]},
            'region': 'us-east-1',
        }
        return compare({'resources': list(resources or (self.instance, self.group))}, live)

    def open_ssh(self):
        self.live_group['IpPermissions'].append(
            {'IpProtocol': 'tcp', 'FromPort': 22, 'ToPort': 22, 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]})

    def test_matching_state_has_no_drift(self):
        self.assertEqual(self.compare(), {})

    def test_changed_instance_fields(self):
        self.live_instance['InstanceType'] = 't3.large'
        self.live_instance['KeyName'] = 'debug'
        self.live_instance['Monitoring']['State'] = 'enabled'
        self.live_instance['MetadataOptions']['HttpTokens'] = 'optional'
        self.live_instance['SecurityGroups'].pop()
        del self.live_instance['IamInstanceProfile']
        self.assertEqual(self.compare(), {
            'instance_type': ('t3.micro', 't3.large'),
            'key_name': ('', 'debug'),
            'monitoring': (False, True),
            'metadata_options.http_tokens': ('required', 'optional'),
            'vpc_security_group_ids': (['sg-1', 'sg-2'], ['sg-1']),
            'iam_instance_profile': ('web', ''),
        })

    def test_changed_added_and_removed_tags(self):
        self.live_instance['Tags'] = [{'Key': 'Name', 'Value': 'db'}, {'Key': 'Owner', 'Value': 'me'}]
        self.assertEqual(self.compare(), {
            'tags.Name': ('web', 'db'), 'tags.Team': ('platform', None), 'tags.Owner': (None, 'me')})

    def test_terminated_instance_is_missing(self):
        self.live_instance['State']['Name'] = 'terminated'
        self.assertEqual(self.compare(), {'exists': (True, False)})

    def test_data_sources_and_other_regions_are_skipped(self):
        data = copy.deepcopy(self.instance)
        data['mode'] = 'data'
        elsewhere = copy.deepcopy(self.instance)
        elsewhere['values'].update(id='i-9', arn='arn:aws:ec2:eu-west-1:123456789012:instance/i-9')
        self.live_instance['InstanceType'] = 't3.large'
        self.assertEqual(self.compare(data, elsewhere), {})

    def test_port_opened_by_hand_is_critical(self):
        self.open_ssh()
        self.assertEqual(self.compare(), {'ingress[tcp 22, 0.0.0.0/0]': (None, 'tcp 22, 0.0.0.0/0')})

        diffs = DiffAnalyzer().compute_diffs(
            {'resources': [self.group]},
            {'ec2_instances': {}, 'security_groups': {'SecurityGroups': [self.live_group]}})
        engine = PolicyEngine({})
        engine.policies = POLICIES
        engine.evaluate(diffs)
        self.assertEqual([d.severity for d in diffs], [DriftSeverity.CRITICAL])

    def test_removed_rule(self):
        self.live_group['IpPermissions'].pop()
        self.assertEqual(self.compare(), {
            'ingress[tcp 443, 0.0.0.0/0]': ('tcp 443, 0.0.0.0/0', None),
            'ingress[tcp 443, ::/0]': ('tcp 443, ::/0', None),
        })

    def test_standalone_rules_belong_to_their_group(self):
        self.open_ssh()
        self.live_group['IpPermissions'].append({
            'IpProtocol': 'tcp', 'FromPort': 8000, 'ToPort': 8080, 'UserIdGroupPairs': [{'GroupId': 'sg-7'}]})
        old_style = {
            'type': 'aws_security_group_rule', 'address': 'aws_security_group_rule.ssh',
            'values': {'type': 'ingress', 'security_group_id': 'sg-1', 'protocol': 'tcp',
                       'from_port': 22, 'to_port': 22, 'cidr_blocks': ['0.0.0.0/0'], 'self': False}}
        new_style = {
            'type': 'aws_vpc_security_group_ingress_rule', 'address': 'aws_vpc_security_group_ingress_rule.app',
            'values': {'security_group_id': 'sg-1', 'ip_protocol': 'tcp', 'from_port': 8000, 'to_port': 8080,
                       'referenced_security_group_id': 'sg-7'}}
        self.assertEqual(self.compare(self.instance, self.group, old_style, new_style), {})
        # Without the group in the state, only the rules we know about are checked
        self.assertEqual(self.compare(old_style), {})
        self.live_group['IpPermissions'] = []
        self.assertEqual(self.compare(old_style), {'ingress[tcp 22, 0.0.0.0/0]': ('tcp 22, 0.0.0.0/0', None)})

    def test_missing_group_is_reported_once(self):
        self.live_group['GroupId'] = 'sg-other'
        self.assertEqual(self.compare(self.group), {'exists': (True, False)})


class TestKubernetesComparison(unittest.TestCase):

    def setUp(self):
        self.desired = {
            'metadata': {'name': 'web'},
            'spec': {
                'replicas': 3,
                'template': {
                    'metadata': {'creationTimestamp': None, 'labels': {'app': 'web'}, 'annotations': {}},
                    'spec': {
                        'containers': [{
                            'name': 'token-service', 'image': 'app:1.2', 'args': ['--a'],
                            'env': [{'name': 'LEVEL', 'value': 'info'}, {'name': 'DB_PASSWORD', 'value': 'old'},
                                    {'name': 'EMPTY', 'value': ''}],
                            'resources': {'limits': {'cpu': '1000m', 'memory': '1024Mi', 'nvidia.com/gpu': 1}},
                        }],
                    },
                },
            },
        }
        # What the API server returns for it: defaults added, quantities rewritten, empty values dropped
        self.container = client.V1Container(
            name='token-service', image='app:1.2', args=['--a'], image_pull_policy='IfNotPresent',
            env=[client.V1EnvVar(name='DB_PASSWORD', value='old'), client.V1EnvVar(name='EMPTY'),
                 client.V1EnvVar(name='LEVEL', value='info')],
            resources=client.V1ResourceRequirements(limits={'cpu': '1', 'memory': '1Gi', 'nvidia.com/gpu': '1'}))
        self.live = self.deployment('shop')

    def deployment(self, namespace):
        return client.V1Deployment(
            metadata=client.V1ObjectMeta(name='web', namespace=namespace),
            spec=client.V1DeploymentSpec(
                replicas=3, revision_history_limit=10,
                selector=client.V1LabelSelector(match_labels={'app': 'web'}),
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(labels={'app': 'web'}),
                    spec=client.V1PodSpec(containers=[self.container], restart_policy='Always'))))

    def compare(self, *live):
        return compare({'deployments': [self.desired]}, {'deployments': client.V1DeploymentList(items=list(live))})

    def test_server_defaults_are_not_drift(self):
        self.assertEqual(self.compare(self.live), {})

    def test_changed_fields(self):
        self.live.spec.replicas = 5
        self.container.image = 'app:1.1'
        self.container.args = ['--a', '--debug']
        self.container.resources.limits['cpu'] = '2'
        container = 'spec.template.spec.containers[token-service]'
        self.assertEqual(self.compare(self.live), {
            'spec.replicas': (3, 5),
            f'{container}.image': ('app:1.2', 'app:1.1'),
            f'{container}.args': (['--a'], ['--a', '--debug']),
            f'{container}.resources.limits.cpu': ('1000m', '2'),
        })

    def test_image_change_is_critical(self):
        self.container.image = 'app:1.1'
        diffs = DiffAnalyzer().compute_diffs({'deployments': [self.desired]}, {'deployments': [self.live]})
        engine = PolicyEngine({})
        engine.policies = POLICIES
        engine.evaluate(diffs)
        self.assertEqual([d.severity for d in diffs], [DriftSeverity.CRITICAL])

    def test_env_changes_hide_secret_values(self):
        self.container.env = [client.V1EnvVar(name='DB_PASSWORD', value='new'), client.V1EnvVar(name='EMPTY'),
                              client.V1EnvVar(name='API_TOKEN', value='abc')]
        env = 'spec.template.spec.containers[token-service].env'
        self.assertEqual(self.compare(self.live), {
            f'{env}[LEVEL]': ({'name': 'LEVEL', 'value': 'info'}, None),
            f'{env}[DB_PASSWORD].value': ('<redacted>', '<redacted>'),
            f'{env}[API_TOKEN]': (None, {'name': 'API_TOKEN', 'value': '<redacted>'}),
        })

    def test_missing_deployment(self):
        self.assertEqual(self.compare(), {'exists': (True, False)})

    def test_namespaces(self):
        self.live.spec.replicas = 1
        # Same name in two namespaces and none in the manifest: don't guess
        self.assertEqual(self.compare(self.live, self.deployment('other')), {})
        self.desired['metadata']['namespace'] = 'shop'
        self.assertEqual(self.compare(self.live, self.deployment('other')), {'spec.replicas': (3, 1)})

    def test_services_and_configmaps(self):
        service = {'metadata': {'name': 'web'}, 'spec': {'ports': [{'port': 80, 'targetPort': 8080}]}}
        live_service = client.V1Service(
            metadata=client.V1ObjectMeta(name='web', namespace='shop'),
            spec=client.V1ServiceSpec(cluster_ip='10.0.0.1', type='ClusterIP', ports=[
                client.V1ServicePort(port=80, target_port=9090, protocol='TCP')]))
        configmap = {'metadata': {'name': 'web'}, 'data': {'mode': 'prod'}}
        live_configmap = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(name='web', namespace='shop'), data={'mode': 'dev', 'api_key': 'abc'})
        diffs = compare(
            {'deployments': [], 'services': [service], 'configmaps': [configmap]},
            {'deployments': [], 'services': [live_service], 'configmaps': [live_configmap]})
        self.assertEqual(diffs, {
            'spec.ports[80].targetPort': (8080, 9090),
            'data.mode': ('prod', 'dev'),
            'data.api_key': (None, '<redacted>'),
        })

    def test_unreachable_cluster_is_a_failure_not_missing_resources(self):
        analyzer = DiffAnalyzer()
        diffs = analyzer.compute_diffs({'deployments': [self.desired]}, {'deployments': [], 'unavailable': True})
        self.assertEqual(diffs, [])
        self.assertTrue(analyzer.failed)


class TestKafkaComparison(unittest.TestCase):

    def test_topics(self):
        desired = {'topics': [
            {'name': 'orders', 'partitions': 6, 'replication_factor': 3,
             'config': {'min.insync.replicas': 2, 'preallocate': False}},
            {'name': 'gone'}]}
        live = {'topics': [
            {'name': 'orders', 'partitions': 6, 'replication_factor': 1,
             'config': {'min.insync.replicas': '1', 'preallocate': 'false', 'retention.ms': '1'}}]}
        self.assertEqual(compare(desired, live), {
            'config.replication.factor': (3, 1), 'config.min.insync.replicas': (2, '1'), 'exists': (True, False)})


class TestPipeline(unittest.TestCase):

    def test_failure_is_flagged(self):
        analyzer = DiffAnalyzer()
        self.assertEqual(analyzer.compute_diffs(None, {}), [])
        self.assertTrue(analyzer.failed)

    def test_ignored_drift_has_no_action(self):
        engine = PolicyEngine({})
        engine.policies = POLICIES
        analyzer = DiffAnalyzer()
        diffs = analyzer._compare_tags('aws_instance', 'web', {'tags': {'Terraform': 'true'}}, {})
        self.assertEqual(engine.evaluate(diffs), [])
        self.assertEqual(diffs[0].severity, DriftSeverity.IGNORED)

    def test_nested_modules_and_pages(self):
        detector = AWSDetector({'aws': {'region': 'us-east-1', 'terraform_state_key': ''}})
        module = {'child_modules': [{'child_modules': [{'resources': [{'address': 'module.a.module.b.x.y'}]}]}]}
        parsed = detector._parse_terraform_state({'values': {'root_module': module}})
        self.assertEqual([r['address'] for r in parsed['resources']], ['module.a.module.b.x.y'])

        describe = Mock(side_effect=[{'Reservations': [1], 'NextToken': 'n'}, {'Reservations': [2]}])
        self.assertEqual(detector._describe_all(describe, 'Reservations'), {'Reservations': [1, 2]})

    def test_agent_starts_as_a_script(self):
        """python agent/main.py is the Docker entrypoint. Without configuration it logs an error and exits."""
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, os.path.join(ROOT, 'agent', 'main.py')], cwd=directory,
                env={'PATH': os.environ.get('PATH', ''), 'RUN_MODE': 'once'},
                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Starting DriftGuard drift detection cycle', result.stderr)


if __name__ == '__main__':
    unittest.main()
