# DriftGuard

Infrastructure drift detection for Terraform, Helm and Kubernetes (early development)

## 📚 Table of Contents
- [Overview](#overview)
- [Why DriftGuard?](#why-driftguard)
- [Key Features](#key-features)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Security Model](#security-model)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [Policies](#policies)
- [Extending DriftGuard](#extending-driftguard)
- [Roadmap](#roadmap)
- [Testing](#testing)
- [Contributing](#contributing)
- [License](#license)

## Overview

DriftGuard is a tool in early development that compares your infrastructure-as-code (Terraform + Helm) with live AWS and Kubernetes resources, classifies any drift by risk, and writes a report.

It is built for engineers who manage AWS EKS, Terraform and GitOps workflows, and is designed to run inside Kubernetes.

### Project status

| Part | Status |
|---|---|
| Load desired state from Terraform state and Helm templates | Implemented |
| Collect live state (EC2 instances, security groups, Kubernetes deployments, services and config maps) | Implemented |
| Compare desired and live values field by field | Implemented for the resources below |
| Policy rules (ignored, warning, critical) | Implemented |
| JSON reports to stdout, a file or S3 | Implemented |
| Prometheus metrics, Grafana dashboard and alert rules | Implemented |
| Auto-remediation, GitHub pull requests, Slack alerts, LLM triage | Planned |

The comparison is tested with fixtures, simulated AWS and a Kubernetes API server. It hasn't been run against a production account yet, so check its results before you act on them.

### What it compares

| Resource | Compared |
|---|---|
| EC2 instances | Type, AMI, subnet, key, private IP, monitoring, IAM profile, security groups, metadata options, tags |
| Security groups | Every ingress and egress rule, inline or standalone, including rules added by hand. Tags |
| Deployments and services | Every field set in the rendered chart. Containers, environment variables and ports added by hand |
| Config maps | Every key, including added ones |

Missing resources are reported too. Values of environment variables and config map keys whose names suggest a secret are replaced with `<redacted>`.

### Known limits

- Desired AWS values come from the Terraform state, not the `.tf` files. A manual change that a refresh or apply has already written to the state isn't reported.
- Resources that exist only in AWS or the cluster aren't reported.
- Charts are rendered with their default values, and the chart directory's name as the release name. Releases installed with other values or names will show drift.
- A Kubernetes field the chart doesn't set is ignored, because it can't be told apart from a server default.
- If a Horizontal Pod Autoscaler manages a deployment, leave `replicas` out of the chart or ignore `k8s_deployment.spec.replicas` in the policies.
- Kafka topics can be compared, but loading the desired topics isn't implemented yet.

## Why DriftGuard?

Infrastructure drift—unauthorized or accidental changes to live systems—leads to:

- Security gaps (e.g., open security groups)
- Operational surprises during incident response
- Failed Terraform applies due to state conflicts
- Compliance violations

Running `terraform plan` only shows drift when someone runs it. The goal of DriftGuard is to check on a schedule and show the risky changes first.

## Key Features

- **State collection** from Terraform state, Helm charts, AWS and Kubernetes
- **Rule-based classification** of drift as ignored, warning or critical, set in `config/policies.yaml`
- **JSON reports** written to stdout, a file or S3
- **Runs inside your cluster** as a Kubernetes CronJob or Deployment
- **Observability** through Prometheus metrics, a Grafana dashboard and alerting rules

See [Project status](#project-status) for what is still in progress.

## Architecture

See [Architecture Documentation](docs/architecture.md) for detailed information.

## Observability & Monitoring

DriftGuard includes built-in Prometheus metrics and Grafana dashboards for comprehensive observability:

### Metrics Exposed
- `driftguard_scrape_duration_seconds` - Time taken to fetch and compare state
- `driftguard_drift_total` - Total drift events detected
- `driftguard_drift_by_severity` - Drift events labeled by severity (critical, warning, info)
- `driftguard_drift_by_resource` - Drift events labeled by resource type (aws_eks, k8s_deployment, etc.)
- `driftguard_remediation_attempts_total` - Total remediation attempts
- `driftguard_remediation_success_total` - Successful remediation count

### Deployment with Monitoring

When deploying with Helm, enable monitoring features:

```bash
# Enable ServiceMonitor for automatic Prometheus discovery
helm install driftguard ./charts/driftguard \
  --namespace driftguard \
  --set serviceMonitor.enabled=true \
  --set prometheusRule.enabled=true
```

### Grafana Dashboard

A pre-built Grafana dashboard is included to visualize drift trends, remediation success rates, and agent performance.

## Tech Stack

| Layer | Technology |
|-------|------------|
| Runtime | Python 3.11+ (with pydantic, boto3, kubernetes) |
| Container | Alpine-based Docker image |
| Orchestration | Kubernetes CronJob / Argo Workflows |
| IaC Tools | Terraform CLI, Helm CLI |
| Cloud | AWS (EKS, S3, DynamoDB, IAM) |
| Git | Clones the IaC repository over HTTPS |
| Classification | Rule engine |
| Logging | JSON reports → S3 / stdout / file |

## Security Model

DriftGuard follows the principle of least privilege:

- **IAM Role**: Scoped to read-only access for AWS resources with minimal required permissions
- **Kubernetes RBAC**: ServiceAccount with get/list permissions only
- **Secrets Management**: Git credentials via Kubernetes Secrets, never hard-coded
- **Network Isolation**: Runs in isolated namespace with optional NetworkPolicy restrictions
- **OIDC Authentication**: Secure authentication for CI/CD pipelines using OpenID Connect

DriftGuard does not change your infrastructure. Auto-remediation is planned, not implemented.

## Getting Started

See [Getting Started Guide](docs/getting-started.md) for detailed instructions.

### Prerequisites

- Kubernetes cluster (tested on EKS 1.30+)
- Terraform state stored in S3 with DynamoDB locking
- Helm releases managed via Git (no kubectl apply mix)
- GitHub token with read access, if your IaC repository is private

### Quick Start

```bash
git clone https://github.com/leketech/driftguard.git
cd driftguard

# Set environment variables
export GIT_REPO_URL="https://github.com/leketech/driftguard.git"
export GIT_BRANCH="main"
export AWS_REGION="us-east-1"
export AWS_ACCOUNT_ID="123456789012"
export TERRAFORM_STATE_KEY="terraform/state.tfstate"
export GITHUB_TOKEN="your-github-token"

# Deploy via Kubernetes manifests
kubectl create namespace driftguard
kubectl apply -f manifests/rbac.yaml
kubectl apply -f manifests/configmap.yaml
kubectl apply -f manifests/cronjob.yaml
```

## Configuration

All settings are managed via `config/policies.yaml` and Kubernetes ConfigMap.

See [Getting Started Guide](docs/getting-started.md#configuration) for detailed configuration options.

## Deployment

### 1. Create IAM Role (via Terraform)

Use the provided terraform/iam module:

```hcl
module "driftguard_iam" {
  source = "./terraform/iam"
  role_name = "driftguard-agent"
  s3_bucket = "your-terraform-state-bucket"
  dynamodb_table = "terraform-locks"
  eks_cluster_name = "your-eks-cluster"
}
```

### 2. Configure OIDC for GitHub Actions (Recommended)

For secure authentication in CI/CD pipelines, use the OIDC module:

```hcl
module "driftguard_oidc" {
  source = "./terraform/oidc"
  role_name = "driftguard-github-actions"
  github_org = "your-github-org"
  github_repo = "https://github.com/leketech/driftguard.git"
  s3_bucket = "driftguard-bucket"
  dynamodb_table = "drift-locks"
  eks_cluster_name = "driftguard-cluster"
  aws_region = "us-east-1"
  account_id = "123456789012"
}
```

### 3. Apply Kubernetes Manifests

```bash
kubectl create namespace driftguard
kubectl apply -f manifests/rbac.yaml
kubectl apply -f manifests/configmap.yaml
kubectl apply -f manifests/cronjob.yaml  # or deployment.yaml
```

### 4. Deploy via Helm

**Option A: Scheduled execution (CronJob)**

```bash
helm install driftguard ./charts/driftguard \
  --namespace driftguard \
  --set git.repoUrl="https://github.com/leketech/driftguard.git" \
  --set aws.region="us-east-1" \
  --set aws.accountId="123456789012"
```

**Option B: Continuous monitoring (Deployment)**

```bash
helm install driftguard ./charts/driftguard \
  --namespace driftguard \
  --set schedule="" \
  --set git.repoUrl="https://github.com/your-org/your-iac-repo.git" \
  --set aws.region="us-east-1" \
  --set aws.accountId="123456789012"
```

### 5. GitHub Actions CI/CD

The project includes a GitHub Actions workflow in `.github/workflows/ci-cd.yml` that:
- Runs tests on pull requests
- Builds and pushes Docker images
- Deploys to Kubernetes using OIDC authentication

To use it, configure the required secrets in your GitHub repository:
- `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` for container registry
- `AWS_ACCOUNT_ID` and `AWS_REGION` for OIDC authentication

## Policies

Drift rules live in `config/policies.yaml`:

- `ignore`: not reported as drift that needs action
- `critical`: for example security group ingress rules and container images
- everything else is treated as a warning

The `remediation` section is reserved for planned auto-remediation. Today the policy engine only records a suggested action in the report.

## Extending DriftGuard

### Add a New Detector

1. Create `agent/detectors/custom_drift.py`
2. Implement `detect()` method returning `DriftReport`
3. Register in `main.py`

### Support New Cloud Provider

Implement `CloudDetector` interface for GCP/Azure

## Roadmap

- Custom Helm values files and release names
- More AWS resource types, such as EKS node groups and S3 buckets
- Loading desired Kafka topics
- GitHub pull requests and Slack alerts for drift that needs review
- Auto-remediation with a dry-run mode, off by default
- Optional LLM summaries of drift impact
- More cloud providers

## Testing

DriftGuard includes unit tests to ensure code quality and reliability. See the [tests/README.md](tests/README.md) for details on how to run tests.

## Contributing

We welcome PRs! Please:

1. Fork the repo
2. Create a feature branch
3. Write tests (`tests/`)
4. Update docs
5. Submit PR to main

## License

Apache License 2.0 — free to use, modify, and distribute, even commercially.