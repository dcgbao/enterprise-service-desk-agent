# AWS deployment runbook

This runbook covers the Seoul deployment (`ap-northeast-2`) and operator-approved teardown. See [system design §7](../docs/system-design.md#7-local-development-and-aws). The temporary public deployment uses `DemoHttp`. Trusted HTTPS remains the release requirement for normal use.

## 1. Clear the prerequisites

| Owner | Prerequisite and gate |
| --- | --- |
| Project owner | Confirm the region, planned start and end dates, and spending authorization for the chosen window. Set an AWS Budget with a notification recipient and a spending threshold before deploying. Allow for billing delay and arrange operator coverage for the planned teardown. |
| AWS account administrator | Supply an authorized operator role or federated session and confirm regional quotas for networking, ALB, Fargate services and rolling replacements, the init task, RDS, ECR, logs and secrets. Review the IAM prerequisites below. Confirm STS, RDS, and `cloudformation:ValidateTemplate` read checks along with deployment write permissions and regional quotas for the target account before deploying. |
| Database and application owners | Confirm the API image includes T03 migrations and the one-off initializer. Verify extension installation, runtime grants and TLS on RDS during T04. |
| DNS and release owners | For HTTPS, obtain control of a domain or subdomain, DNS editing access and an **issued ACM certificate in Seoul** that covers the hostname. The temporary demo uses the generated ALB hostname. |
| Application and model owners | Configure the exact browser origin for the selected listener mode, synthetic sign-in secrets, model IDs, embedding dimension, pricing and spend limits. Verify model-account access, budget and capability probes. If using OpenAI, provide the full Seoul Secrets Manager ARN for an API key stored as a plain secret string under the AWS-managed key. |

### IAM for deployment and teardown

- **Operator.** Use a federated session or deployment role scoped to the demo stacks. Allow `cloudformation:ValidateTemplate`, change-set creation, description and execution, stack and event reads, and `cloudformation:DeleteStack`. To supply a CloudFormation service role with `--role-arn`, grant `iam:PassRole` on that role to `cloudformation.amazonaws.com` and limit who can operate the stacks that use it. [CloudFormation service roles](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-iam-servicerole.html)
- **Direct operator actions.** Allow preflight and smoke-test reads for VPC/AZs, quotas, RDS, target health and demo logs. The image publisher needs `ecr:GetAuthorizationToken` for registry login and layer upload, `ecr:PutImage`, image reads and scan reads scoped to the two repositories. For authorized teardown, allow `ecr:ListImages` and `ecr:BatchDeleteImage` on those repositories. Scope `ecs:RunTask` to the init task definition and demo cluster, and `iam:PassRole` to the init execution role. Allow task and service reads, `ecs:StopTask` for init cleanup and `ecs:UpdateService` for a forced rollout. The secret custodian needs `secretsmanager:PutSecretValue` on the runtime secret and management permissions on any demo-owned model secret. An approved manual snapshot requires `rds:CreateDBSnapshot` and snapshot reads. DNS changes and ACM operations belong to the designated owners. [ECR push permissions](https://docs.aws.amazon.com/AmazonECR/latest/userguide/image-push-iam.html) · [ECS actions and dependent permissions](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ecs.html)
- **CloudFormation execution identity.** Grant create, read, update, tag and delete permissions as needed by the templates and rollback for the demo ECR repositories, EC2 VPC networking, ELB listeners and target groups, ECS cluster, services and task definitions, RDS instance and groups, Secrets Manager secrets, CloudWatch log groups and the three IAM execution roles and inline policies. Include `rds:ModifyDBInstance` for changing deletion protection, `logs:PutRetentionPolicy`, scoped `iam:PassRole` to ECS for the task execution roles, and `kms:DescribeKey`, `secretsmanager:CreateSecret` and `secretsmanager:TagResource` for the RDS-managed password. With no attached service role, the operator's caller-derived session needs the same resource permissions. [RDS managed password permissions](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-secrets-manager.html)
- **Service-linked roles.** Confirm that `AWSServiceRoleForECS`, `AWSServiceRoleForElasticLoadBalancing` and `AWSServiceRoleForRDS` exist, or allow first-use `iam:CreateServiceLinkedRole` scoped to the missing role ARNs and their matching `iam:AWSServiceName` values (`ecs.amazonaws.com`, `elasticloadbalancing.amazonaws.com`, `rds.amazonaws.com`). These account-level roles stay in place during demo teardown. [ECS service-linked role](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/using-service-linked-roles-for-clusters.html) · [ELB service-linked role](https://docs.aws.amazon.com/elasticloadbalancing/latest/userguide/elb-service-linked-roles.html) · [RDS service-linked role](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAM.ServiceLinkedRoles.html)
- **ECS execution roles.** The Fargate agent uses these roles for ECR authentication and pull, log delivery and the specific Secrets Manager references listed in the task definition. Each role has `logs:CreateLogStream` and `logs:PutLogEvents` on its own log group's CloudFormation `Arn` attribute. That ARN ends in `:*` and covers streams in that group. Web has no secret reads, API reads its runtime and optional model secrets, and initialization reads the init and runtime database secrets. [ECS task execution roles](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_execution_IAM_role.html) · [CloudWatch Logs stream permissions](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/iam-identity-based-access-control-cwl.html) · [CloudFormation log group ARN](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-logs-loggroup.html)

**Seoul compatibility preflight.** The templates select RDS PostgreSQL `17.12`, parameter family `postgres17`, `db.t4g.micro`, gp3 storage and the `rds-ca-rsa2048-g1` CA. The pinned local image was verified with PostgreSQL 17.10 and pgvector 0.8.2. Check the installed extension, migration readiness and certificate verification when provisioning RDS. [RDS PostgreSQL release notes](https://docs.aws.amazon.com/AmazonRDS/latest/PostgreSQLReleaseNotes/postgresql-versions.html#postgresql-versions.version17) · [AWS extension matrix](https://docs.aws.amazon.com/AmazonRDS/latest/PostgreSQLReleaseNotes/postgresql-extensions.html#postgresql-extensions-17)

Run the preflight from the repository root after confirming the AWS profile and target account. Choose two distinct AZs returned for the intended account and release window. Redact account IDs and identifying resource details from shared diagnostics.

```bash
export AWS_REGION=ap-northeast-2
aws sts get-caller-identity >/dev/null
aws rds describe-db-engine-versions --engine postgres --engine-version 17.12
aws rds describe-orderable-db-instance-options --engine postgres --engine-version 17.12 \
  --db-instance-class db.t4g.micro \
  --query 'OrderableDBInstanceOptions[?StorageType==`gp3`].AvailabilityZones[].Name'
aws rds describe-certificates --certificate-identifier rds-ca-rsa2048-g1
cfn-lint -r "$AWS_REGION" -t deploy/registry.yaml deploy/platform.yaml deploy/services.yaml
```

## 2. Create the repositories and publish images

Use three stack names dedicated to this demo. Inspect the change sets in the CloudFormation console before execution if using the console. In the CLI, add `--no-execute-changeset` to either creation command when reviewing a change set before executing it.

```bash
REGISTRY_STACK=desk-demo-images
PLATFORM_STACK=desk-demo-platform
SERVICES_STACK=desk-demo-services

stack_output() {
  aws cloudformation describe-stacks --stack-name "$1" \
    --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue | [0]" --output text
}

aws cloudformation deploy --stack-name "$REGISTRY_STACK" --template-file deploy/registry.yaml
WEB_REPO=$(stack_output "$REGISTRY_STACK" WebRepositoryUri)
API_REPO=$(stack_output "$REGISTRY_STACK" ApiRepositoryUri)
IMAGE_TAG=v0.1.0-demo.1  # Choose a unique, immutable release tag for this build.

aws ecr get-login-password | docker login --username AWS --password-stdin "${WEB_REPO%%/*}"
docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
  --build-arg API_ORIGIN= --tag "$WEB_REPO:$IMAGE_TAG" --push ./frontend
docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
  --file backend/Dockerfile --tag "$API_REPO:$IMAGE_TAG" --push .
docker logout "${WEB_REPO%%/*}"

image_digest() {
  aws ecr describe-images --repository-name "${1#*/}" --image-ids "imageTag=$IMAGE_TAG" \
    --query 'imageDetails[0].imageDigest' --output text
}

WEB_DIGEST=$(image_digest "$WEB_REPO")
API_DIGEST=$(image_digest "$API_REPO")
```

Review the ECR findings and record both repository URIs, immutable tags, image digests and the source revision. Each repository enables basic scan-on-push in the template. Check the registry scanning configuration for any account-wide enhanced scanning charges. The publishing identity needs ECR authorization plus uploads, image publication and inspection on these two repositories. ECS pulls by digest. PostgreSQL runs on RDS. The Python, Node, uv and local pgvector base images are pinned to their verified Linux/amd64 manifest digests in the Dockerfiles. For updates, inspect the upstream tag with `docker buildx imagetools inspect --raw`, select the Linux/amd64 manifest, update the digest and rebuild. Keep the prior deployed digest through verification to support rollback. [ECR image pulls and permissions](https://docs.aws.amazon.com/AmazonECR/latest/userguide/ECR_on_ECS.html)

## 3. Create the platform in health-only mode

```bash
AZ_A=ap-northeast-2a  # Use the two AZs checked in step 1.
AZ_B=ap-northeast-2b
aws cloudformation deploy --stack-name "$PLATFORM_STACK" --template-file deploy/platform.yaml \
  --parameter-overrides AvailabilityZoneA="$AZ_A" AvailabilityZoneB="$AZ_B" ListenerMode=HealthOnly

ALB_DNS=$(stack_output "$PLATFORM_STACK" AlbDnsName)
RDS_ENDPOINT=$(stack_output "$PLATFORM_STACK" DatabaseEndpoint)
RUNTIME_DB_SECRET_ARN=$(stack_output "$PLATFORM_STACK" RuntimeDatabaseSecretArn)
```

The IPv4 public subnets have an internet-gateway route and host the ALB and Fargate task ENIs. Tasks get public IPs for outbound HTTPS to ECR, Secrets Manager, CloudWatch and OpenAI. Task ingress permits the ALB security group on web 3000 and API 8000. Private subnet routes stay within the VPC. The encrypted, single-AZ database accepts port 5432 from the API and init security group through private addresses. AmazonProvidedDNS resolves service endpoints inside the VPC. The template enables one day of RDS automated backups and database deletion protection. [ECS outbound networking](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/networking-outbound.html)

In Secrets Manager, store the URL as the **plain secret string** for the runtime DB secret. Generate a unique password in a password manager and URL-encode reserved characters locally before setting the secret. Substitute the actual RDS output hostname. Keep the value out of command history, parameters, screenshots and logs.

```text
postgresql://desk_runtime:<encoded-password>@<RDS_ENDPOINT>:5432/desk?sslmode=verify-full&sslrootcert=/etc/ssl/certs/aws-rds.pem&gssencmode=disable
```

The image packages the [official Seoul CA bundle](https://truststore.pki.rds.amazonaws.com/ap-northeast-2/ap-northeast-2-bundle.pem) at that path. The bundled file has SHA-256 `913fb5b814f17af79d4c1622584a8d0ceddf5b0d76fe353d0c7d1186cdd6b229`. Recheck the AWS-published bundle and rebuild the API image if AWS changes the required CA. RDS enforces TLS with `rds.force_ssl=1`. Clients verify both chain and hostname against the endpoint. Use the same TLS policy for API queries, the saver, advisory locks and initialization. [RDS PostgreSQL TLS verification](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.SSL.html)

**Changing regions.** Repeat the preflight in the new region for engine and instance orderability, pgvector support, the subnet AZs and the selected RDS CA identifier. Download that region's AWS RDS bundle, verify that it contains the selected CA, and record the bundle's SHA-256. Replace the bundle in the API build context and update the Dockerfile and ignore rules if its source filename changes. Keep the runtime path `/etc/ssl/certs/aws-rds.pem`, update the DB CA identifier if needed, and rebuild and publish the API image before deploying its new digest to both API and init tasks. Repeat live certificate and hostname validation against the new RDS endpoint. [AWS regional RDS CA bundles](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html#UsingWithRDS.SSL.RegionCertificateBundles)

## 4. Register tasks, initialize RDS and start services

Deploy the services stack at zero replicas using the same release API digest for the API and init tasks. Keep the default `InitializationCommand` (`/app/.venv/bin/python -m app.db.initialize`).

```bash
deploy_services() {
  aws cloudformation deploy --stack-name "$SERVICES_STACK" --template-file deploy/services.yaml \
    --capabilities CAPABILITY_IAM \
    --parameter-overrides RegistryStack="$REGISTRY_STACK" PlatformStack="$PLATFORM_STACK" \
      WebDigest="$WEB_DIGEST" ApiDigest="$API_DIGEST" "$@"
}

deploy_services DesiredCount=0

CLUSTER=$(stack_output "$PLATFORM_STACK" Cluster)
INIT_TASK=$(stack_output "$SERVICES_STACK" InitializationTask)
PUBLIC_SUBNETS=$(stack_output "$PLATFORM_STACK" PublicSubnets)
API_SG=$(stack_output "$PLATFORM_STACK" ApiSecurityGroup)

TASK_ARN=$(aws ecs run-task --cluster "$CLUSTER" --task-definition "$INIT_TASK" \
  --launch-type FARGATE --platform-version 1.4.0 \
  --network-configuration "awsvpcConfiguration={subnets=[$PUBLIC_SUBNETS],securityGroups=[$API_SG],assignPublicIp=ENABLED}" \
  --query 'tasks[0].taskArn' --output text)
```

If `TASK_ARN` is empty or `None`, check the ECS run-task failure details before retrying. Otherwise, wait with `aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK_ARN"`, then inspect the container exit code, stopped reason and init log. Require exit code zero. Initialization creates the vector extension, upgrades Alembic to head, sets up PostgresSaver in `checkpoints`, applies runtime grants and checks migration readiness with the runtime login.

The init task receives RDS-managed `desk_init` credentials via `PGUSER`/`PGPASSWORD` and the verified endpoint and TLS settings via libpq variables. It uses `RUNTIME_DATABASE_URL` to provision and check the separate `desk_runtime` login. Only initialization can read the master secret. The runtime role gets application DML and required saver grants, with no role administration, extension installation or schema ownership.

After initialization, repeat the run-task command with a command override for each operation and check each exit code:

- Run `python -m app.db.seed_enterprise` for the full synthetic dataset, or `python -m app.db.seed` for the minimal equipment fixture.
- Set each intended synthetic account's password using `python -m app.db.demo_password <login>`. When the init task has a `DemoPasswordSecretArn`, use an init-only command that pipes the injected `DEMO_PASSWORD` to stdin. Keep shell tracing disabled and never put the value in an ECS command override or log.
- If live knowledge ingestion is approved, supply `OpenAiSecretArn`, `EmbeddingInputRate` and `DailyModelBudget` when registering the init task. Run `python -m app.retrieval.ingest --knowledge-dir /app/data/knowledge`. See the [corpus guide](../data/knowledge/README.md#ingest-the-corpus).

During T04, separately check `pg_available_extensions` and `pg_extension` for `vector` (expected version `0.8.6`), plus `pg_stat_ssl` for the current backend on each connection path. Test rejection with a wrong hostname, an unrelated CA and TLS disabled. Verify private connectivity, the distinct DB roles and their grants before starting services. Record the results without DSNs or secret values.

```bash
deploy_services DesiredCount=1
aws ecs wait services-stable --cluster "$CLUSTER" --services \
  "$(stack_output "$SERVICES_STACK" WebService)" "$(stack_output "$SERVICES_STACK" ApiService)"
```

Fargate runs one Linux/X86_64 task per service (web 0.5 vCPU/1 GiB, API 0.5 vCPU/2 GiB). Init uses 0.5 vCPU/2 GiB. Containers receive no runtime IAM role. CloudWatch log groups retain seven days. After secret rotation, coordinate database credential changes with the Secrets Manager update and force a new ECS deployment to refresh the injection. [ECS secret injection](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/secrets-envvar-secrets-manager.html)

The backend image disables default Uvicorn access logging to keep raw query strings and routine health requests out of logs. Application, startup, error, and sanitized structured JSON logs (API security/error request telemetry and model-call telemetry) remain enabled. Run `bash backend/tests/runtime_logging.sh <local-api-image-tag>` against the built image to check startup logging and verify that a synthetic query parameter stays out of the container logs.

## 5. Verify routing and deployment mode

The verified Seoul demo uses `ListenerMode=DemoHttp`, `EnableDemoHttp=true`, and `DesiredCount=1`. The web task sets `HOSTNAME=0.0.0.0` for both the task interface and the loopback health check. The deployed digests are:

| Stack parameter | Verified digest |
| --- | --- |
| `WebDigest` | `sha256:3eb40cac478b49d5ee59c49af88fefcc58d568035541339cc300f08ca900b277` |
| `ApiDigest` | `sha256:e951cb7379425738327dd8285283e4bc783f932421c12cc2c7ab9edeb521f919` |

- **T04 health-only HTTP.** Check both IP target groups are healthy. Send unauthenticated GETs to `http://$ALB_DNS/health`, `/api/health/live` and `/api/health/ready`. Expect 200. Expect ALB 403 for `/`, `/api`, app/static paths, trailing slashes, and non-GET requests including HEAD and POST to the health paths. Port 443 is closed in this mode. Send no credentials over HTTP.
- **Read-only rollout verification.** Check that the services stack has completed. Check each ECS service has one running task, no pending tasks and a completed primary rollout. Compare the running task's actual image digest with the stack's `WebDigest` or `ApiDigest`. Check both target groups and probe the public routes. A healthy ALB can still be serving an earlier task during a rollout.
- **Task replacement test.** During an authorized deployment test, replace a task after observing stable targets, then repeat the probes and record digest, revision, target health and sanitized CloudWatch results. ECS probes loopback liveness and ALB probes API readiness and web health. Both use 30 s intervals, 5 s timeouts and two failures. ECS allows 60 s at startup. Measure startup and concurrent-turn CPU, memory, connection counts and probe latency when those workflows are available.
- **T20 HTTPS (preferred when a controlled domain and ACM certificate are available).** Verify ACM shows `ISSUED` in Seoul and the certificate covers the exact controlled hostname. Configure the application with `BrowserOrigin=https://<PublicHostname>` and `EnableDemoHttp=false`, frozen model settings (`gpt-5.4-mini-2026-03-17`, `text-embedding-3-small`, `1536` dims, `json_schema`), and pricing/budget limits. Update the platform stack with `ListenerMode=HTTPS`, `CertificateArn` and `PublicHostname`, preserving the selected AZs and DB settings. Point DNS at the ALB using a Route 53 alias (ALB canonical zone ID is a stack output) or a subdomain CNAME. Wait for the stack update and verify with certificate validation enabled. Port 80 must return a 301 to the controlled HTTPS origin. On 443, `/api` and `/api/*` reach FastAPI with the prefix preserved and other paths go to Next.js. Confirm same-origin app traffic and secure sign-in before publishing the demo. [ALB listener conditions](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/rule-condition-types.html) · [ALB certificate requirements](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/https-listener-certificates.html)
- **T20 opt-in `DemoHttp` mode (temporary domain-free ALB demonstration).** When no custom domain or ACM certificate is available, an operator may explicitly opt into `ListenerMode=DemoHttp` in `deploy/platform.yaml` and `EnableDemoHttp=true` in `deploy/services.yaml`. In this mode:
  - ALB port 80 forwards `/api` and `/api/*` to FastAPI and all other paths to Next.js (port 443 stays closed).
  - Leave `BrowserOrigin` empty to derive `BROWSER_ORIGIN=http://<AlbDnsName>` from the platform stack export. The services template injects `ALLOW_DEMO_HTTP_ORIGIN=true`, and the backend accepts the opt-in only for canonical port-80 `*.elb.amazonaws.com` origins.
  - The API still checks authentication, CSRF tokens, exact browser origin and resource-level authorization. The API and init task use verified TLS to RDS and receive credentials from Secrets Manager.
  - **Documented HTTP limitations**: browser-to-ALB traffic is unencrypted HTTP (do not use real employee credentials or production data), and session cookies use `desk_session` (`HttpOnly`, `SameSite=Lax`, `Path=/`) without the `Secure` / `__Host-` prefix. Tear down promptly after the demonstration window.

## 6. Illustrative seven-day estimate

This example uses Seoul on-demand USD rates checked on 2026-12-29. It assumes 168 hours, one task per service, two ALB IPv4 addresses and two task IPv4 addresses, one average ALB LCU, 1 GB of standard logs, 2 GB of stored images, and 15 minutes for initialization. Monthly rates are prorated using 730 hours. The estimate includes three secrets so it covers an optional OpenAI key reference.

| Charge | Unit rate and quantity | USD |
| --- | --- | ---: |
| Fargate Linux/x86 | $0.04656/vCPU-h × 168, $0.00511/GB-h × 3 × 168 | 10.40 |
| ALB | $0.0225/h × 168 and $0.008/LCU-h × 168 | 5.12 |
| Public IPv4 | $0.005/address-h × 4 × 168 | 3.36 |
| RDS PostgreSQL Single-AZ | $0.025/h × 168 | 4.20 |
| RDS gp3 | $0.131/GB-month × 20 × 168/730 | 0.60 |
| CloudWatch Logs | $0.76/GB ingested and $0.0314/GB-month stored | 0.77 |
| Secrets Manager | $0.40/secret-month plus 1,000 requests at $0.05/10,000 | 0.28 |
| Private ECR | $0.10/GB-month × 2 × 168/730 | 0.05 |
| One Fargate init task and its IPv4 | 0.5 vCPU, 2 GiB and one address for 0.25 h | 0.01 |
| **Total** | | **24.79** |

For this example, allow roughly **$30 before tax**. Before launch, recalculate using the planned runtime and expected usage. Charges vary with egress, cross-AZ transfer, ALB LCUs and addresses, logs, rolling overlap, RDS CPU credits and backups or snapshots beyond the included allocation. This estimate excludes domain/DNS purchases, paid certificate options, enhanced registry scanning, taxes and OpenAI usage. There is no NAT gateway line item. [AWS Seoul regional price lists](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-the-aws-price-list-bulk-api-fetching-price-list-files-manually.html) · [AWS ECR pricing](https://aws.amazon.com/ecr/pricing/) · [AWS RDS for PostgreSQL pricing](https://aws.amazon.com/rds/postgresql/pricing/) · [AWS Pricing Calculator](https://calculator.aws/)

## 7. Tear down only after explicit operator approval

1. Confirm the account, region, stack names and approved teardown time. Save sanitized demo evidence and record which logs, images and synthetic data may be removed. If retention is approved, create an encrypted manual RDS snapshot and wait for `available`. Record its owner, recurring storage cost and deletion date. The platform stack uses `DeletionPolicy: Delete` for RDS and skips a final snapshot.
2. Remove the demo DNS record if one was created. Update the services stack to `DesiredCount=0`. Wait for tasks to stop and targets to drain. Check for and stop any approved one-off tasks. Delete the services stack and wait for `DELETE_COMPLETE` to release its imports, task definitions, roles and log groups.
3. Apply `ProtectDatabase=false` to the platform stack, keeping all other values. Review the change set for unexpected replacements. After update completion, delete that stack and wait for `DELETE_COMPLETE`. This removes the ALB, target groups, DB, managed init secret, runtime DB secret, cluster, and networking. CloudFormation immediately deletes stack-owned Secrets Manager secrets. Retained snapshots or any DB retained during replacement require an explicit follow-up ownership decision. [CloudFormation deletion behavior](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-deletionpolicy.html)
4. Verify the two demo ECR repositories are no longer referenced. Delete only their approved images, including untagged digests, then delete the now-empty registry stack. Schedule deletion of demo-owned optional OpenAI and demo password secrets with a recovery window. Preserve shared secrets, certificates and zones.
5. Confirm no demo ECS tasks, ALB, public IPv4 addresses, ENIs, RDS instances, undesired backups, repositories, log groups, or active demo secrets remain. Check stack events and retry any failed deletion after resolving its dependency. Review cost data after billing catches up and close the demo budget alert when appropriate.
