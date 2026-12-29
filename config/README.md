# Sector configuration on the PoC fork

The source branch `gitops-poc-main` contains the inputs to the renderer. Each standing region lives in exactly one sector of its environment. A region file defines the RC and its `provision_mcs` map. The ordered targets and gates live in [promotion.yaml](promotion.yaml).

## Rendering

```bash
uv run scripts/render.py --list-targets
out=$(mktemp -d)
uv run scripts/render.py --target production/s2 --out "$out/deploy"
ls "$out/deploy"
```

A target render needs an empty destination outside the local preview. The example produces `region-definitions.json`, `us-east-1/` and `us-west-2/`. External consumers of the inventory must account for its new path and sector scope. The [Promoter lab](../poc/gitops/README.md) also injects the simulated API digest and packages the runtime definitions.

Running `uv run scripts/render.py` without a target generates an ignored local preview under `deploy/<env>/<region>/`, including `_merged_config.yaml` for debugging. Keep this preview out of source commits. Ephemeral and MC-only profiles still use flat region files in their profile directory. They are outside the promotion route.

## Inheritance

For production `us-east-1` the renderer merges these files in order, with later values winning.

1. [Global defaults](defaults.yaml)
2. [Environment defaults](production/defaults.yaml)
3. [Optional sector defaults](production/s2/defaults.yaml)
4. [Region overrides](production/s2/us-east-1.yaml)

Maps merge recursively. Lists and scalars replace the inherited value. Deleting an override restores inheritance. Version pins belong in shared configuration. Moving a region file changes the inherited sector defaults. The simulation tests a coordinated handoff between sectors at the same source revision.

## Jinja2 Templates

All string values in config files are Jinja2-processed **after** the full merge
chain resolves. Identity variables are injected automatically by the render script.

| Variable               | Source                     | Example              |
| ---------------------- | -------------------------- | -------------------- |
| `{{ environment }}`    | environment directory name | `"integration"`      |
| `{{ aws_region }}`     | region file stem           | `"us-east-1"`        |
| `{{ account_id }}`     | resolved aws.account_id    | `"ssm:///infra/..."` |
| `{{ cluster_prefix }}` | management_cluster key     | `"mc01"`             |

## Output

A sector snapshot contains these generated inputs.

- **`deploy/region-definitions.json`**
  - Consumer: External processes
  - Region map with management cluster IDs per region.

- **`deploy/<region>/pipeline-provisioner-inputs/terraform.json`**
  - Consumer: `provision-cluster-resources.sh`
  - Trigger: Central bootstrap or an explicit provisioner run
  - Contains: `domain`

- **`deploy/<region>/pipeline-provisioner-inputs/regional-cluster.json`**
  - Consumer: `provision-cluster-resources.sh`
  - Trigger: Central bootstrap or an explicit provisioner run
  - Contains: `region`, `account_id`, `regional_id`, `platform_image`

- **`deploy/<region>/pipeline-provisioner-inputs/management-cluster-<mc>.json`**
  - Consumer: `provision-cluster-resources.sh`
  - Trigger: Central bootstrap or an explicit provisioner run
  - Contains: `region`, `account_id`, `management_id`, `platform_image`

- **`deploy/<region>/pipeline-regional-cluster-inputs/terraform.json`**
  - Consumer: RC CodePipeline's CodeBuild action (`provision-infra-rc.sh`, `bootstrap-argocd-rc.sh`, `wait-for-regional-api.sh`)
  - Trigger: Regional CodePipeline source filter
  - Contains: Terraform variables + `delete` flag

- **`deploy/<region>/pipeline-management-cluster-<mc>-inputs/terraform.json`**
  - Consumer: MC CodePipeline's CodeBuild action (`provision-infra-mc.sh`, `bootstrap-argocd-mc.sh`)
  - Trigger: Management CodePipeline source filter
  - Contains: Terraform variables + `delete` flag

- **`deploy/<region>/argocd-values-<cluster-type>.yaml`**
  - Consumer: ArgoCD ApplicationSet
  - Trigger: ArgoCD auto-sync
  - Helm values overrides for cluster applications.

- **`deploy/<region>/argocd-bootstrap-<cluster-type>/applicationset.yaml`**
  - Consumer: `bootstrap-argocd.sh` (ECS task)
  - No trigger (applied at bootstrap time)
  - ApplicationSet manifest using the cluster Git revision annotation.

## Templates

Templates in `config/templates/` map 1-1 to deploy/ output files. Each template
receives the fully-merged config values as its Jinja2 context.

## SSM Parameter References

Config values prefixed with `ssm:///` are resolved at pipeline runtime from AWS
Systems Manager Parameter Store. These parameters are **not** managed in this
repo — they are created by the account-minter in the internal repo.

| Parameter Path                                          | Description                                                                                             | Created By                   |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- | ---------------------------- |
| `/infra/<env>/<region>/rc/account_id`                   | Regional cluster AWS account ID                                                                         | account-config               |
| `/infra/<env>/<region>/<cluster_prefix>/account_id`     | Management cluster AWS account ID                                                                       | account-config               |
| `/infra/image-registry/account_id`                      | Account ID owning the private image registry; read locally from each target account in `TARGET_REGION`. | target-account configuration |
| `/infra/<env>/<region>/ou-path` _(RC account)_          | AWS Organizations OU path for region                                                                    | account-config               |
| `/infra/sre-ui-alb/allowed-source-cidrs` _(RC account)_ | JSON array of CIDRs allowed to reach the SRE UI ALB in public mode.                                     | account-config               |

If you need to reference a new SSM parameter in config, ensure it is first
created by the account-minter (or another provisioner in the internal repo),
then add the `ssm:///` reference in the appropriate config field.
The image-registry account parameter must be provisioned at this path in each
target RC and MC account, in that cluster's `TARGET_REGION`. Bootstrap switches
to the target account before reading it; there is no central-account fallback.
A missing or invalid local value stops bootstrap. The ECR hostname still uses
`us-east-1`; that is independent of the SSM parameter region.

## Examples

### defaults.yaml

Defines base values inherited by every environment:

```yaml
git:
  revision: main
  bootstrap_revision: main

aws:
  account_id: "ssm:///infra/{{ aws_region }}/account_id"
  management_cluster_account_id: "ssm:///infra/{{ aws_region }}/{{ cluster_prefix }}/account_id"

dns:
  domain: ""

terraform_common:
  app_code: "infra"
  service_phase: "dev"
  cost_center: "000"
  enable_bastion: false

applications:
  regional-cluster:
    pagerduty:
      integrationKey: "xxx"
```

### integration/defaults.yaml

Environment-level defaults:

```yaml
dns:
  domain: int0.rosa.devshift.org

terraform_common:
  enable_bastion: true
```

### integration/main/us-east-1.yaml

Region deployment values:

```yaml
provision_mcs:
  mc01: {}
```

### cdoan-central/main/us-east-2.yaml (with overrides)

Region with explicit account IDs:

```yaml
aws:
  account_id: "754250776154"

terraform_common:
  enable_bastion: true

provision_mcs:
  mc01:
    account_id: "910485845704"
```

### Configuring EC2 instance families

Instance families control which EC2 instance types are available to the Karpenter NodePool. The Helm chart generates specific sizes (xlarge, 2xlarge, 4xlarge) per family.

**Inheritance chain** (same for both cluster types):

```
defaults.yaml (regional_cluster.node_instance_families / management_cluster_defaults.node_instance_families)
  ↓ override at environment level
<env>/defaults.yaml
  ↓ override at sector level
<env>/<sector>/defaults.yaml
  ↓ override at region level
<env>/<sector>/<region>.yaml
```

**Examples:**

Environment-level override (affects all regions in environment):

```yaml
# integration/defaults.yaml
regional_cluster:
  node_instance_families: ["m7i", "m7a"]

management_cluster_defaults:
  node_instance_families: ["m7i", "m7a"]
```

Region-level override (affects specific region):

```yaml
# psav-central/main/us-east-1.yaml
regional_cluster:
  node_instance_families: ["c6i"]
```
