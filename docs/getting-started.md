# Getting Started with DriftGuard

## Prerequisites

Before deploying DriftGuard, ensure you have:

1. **Kubernetes cluster** (tested on EKS 1.30+)
2. **Terraform state** stored in S3 with DynamoDB locking
3. **Helm releases** managed via Git (no kubectl apply mix)
4. **GitHub Personal Access Token** (to clone a private IaC repository)
5. **AWS Account** with permissions to create IAM roles and OIDC providers (for CI/CD authentication)

## Quick Start

### 1. Clone the Repository

```bash
git clone https://github.com/leketech/driftguard.git
cd driftguard
```

### 2. Configure DriftGuard

Edit `config/policies.yaml` to define your remediation policies and drift rules:

```yaml
remediation:
  auto_apply:
    - environment: dev
      namespaces: ["default", "staging"]
      resources:
        - "*"
    - environment: prod
      namespaces: []
      resources: []  # ← requires manual approval
drift_rules:
  ignore:
    - aws_instance.tags.Terraform
    - k8s_pod.status.hostIP
  critical:
    - aws_security_group.ingress
    - k8s_deployment.spec.template.spec.containers.image
```

### 3. Set Environment Variables

```bash
export GIT_REPO_URL="https://github.com/your-org/your-iac-repo.git"
export GIT_BRANCH="main"
export AWS_REGION="us-east-1"
export AWS_ACCOUNT_ID="123456789012"
export TERRAFORM_STATE_KEY="terraform/state.tfstate"
export GITHUB_TOKEN="your-github-token"
```

### 4. Deploy via Kubernetes Manifests

```bash
kubectl create namespace driftguard
kubectl apply -f manifests/rbac.yaml
kubectl apply -f manifests/configmap.yaml
kubectl apply -f manifests/deployment.yaml  # or cronjob.yaml
```

### 5. Deploy via Helm (Alternative)

```bash
helm install driftguard ./charts/driftguard \
  --namespace driftguard \
  --set git.repoUrl="https://github.com/your-org/your-iac-repo.git" \
  --set aws.region="us-east-1"
```

## Configuration

### Environment Variables

| Variable | Description | Example |
|----------|-------------|---------|
| GIT_REPO_URL | IaC Git repository | https://github.com/your-org/your-iac-repo.git |
| GIT_BRANCH | Branch to monitor | main |
| AWS_REGION | Target AWS region | us-east-1 |
| AWS_ACCOUNT_ID | AWS account ID | 123456789012 |
| TERRAFORM_STATE_KEY | S3 key for .tfstate | terraform/state.tfstate |
| GITHUB_TOKEN | To clone a private IaC repository | ghp_xxx |

### Policies

Configure policies in `config/policies.yaml`:

- **remediation.auto_apply**: Reserved for auto-remediation, which isn't implemented yet
- **drift_rules.ignore**: Patterns to ignore during drift detection
- **drift_rules.critical**: Patterns to classify as critical drift

### OIDC Authentication for CI/CD

For secure authentication in CI/CD pipelines, DriftGuard supports OpenID Connect (OIDC) authentication with AWS. This eliminates the need to store long-lived AWS credentials as GitHub secrets.

To configure OIDC:

1. Deploy the OIDC Terraform module:

```hcl
module "driftguard_oidc" {
  source = "../terraform/oidc"
  role_name = "driftguard-github-actions"
  github_org = "your-github-org"
  github_repo = "driftguard"
  s3_bucket = "your-terraform-state-bucket"
  dynamodb_table = "terraform-locks"
  eks_cluster_name = "your-eks-cluster"
  aws_region = "us-east-1"
  account_id = "123456789012"
}
```

2. The GitHub Actions workflow will automatically use the OIDC role for authentication with AWS.

Both the IAM and OIDC modules now use a shared IAM policy module to ensure consistent permissions across all DriftGuard components. This modular approach makes the Terraform code more maintainable and reusable.

## Usage Examples

DriftGuard reports drift. It doesn't change anything, open pull requests or send alerts to Slack yet.

### Example 1: SSH opened by hand

**Desired**: the security group allows only port 443 in Terraform
**Live**: someone added port 22 from `0.0.0.0/0` in the AWS console
**Report**: `ingress[tcp 22, 0.0.0.0/0]` on `aws_security_group.web`, expected nothing, classified as critical

### Example 2: Image changed in the cluster

**Desired**: `image: myapp:v1.2` in the Helm chart
**Live**: the deployment runs `myapp:v1.1`
**Report**: `spec.template.spec.containers[myapp].image`, expected `myapp:v1.2`, actual `myapp:v1.1`, classified as critical
