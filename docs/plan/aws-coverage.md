# AWS coverage: promoting types to native mappings

Status: **plan**, branch `plan/aws-coverage`. Builds on the generic Cloud
Control tier ([m2-cloudcontrol-generic.md](m2-cloudcontrol-generic.md)), the
declarative native mappings ([m2-native-mapping.md](m2-native-mapping.md),
[spec](../specs/mapping-format.md)) and the real-AWS nightly
([m4-real-aws.md](m4-real-aws.md)). First input: the usage ranking
([aws-coverage/ranking.csv](aws-coverage/ranking.csv), § Ranking). Open
decisions are marked ◆.

## Goal

Every provisionable CloudFormation type already works through the generic
Cloud Control tier (1,698 types in the bundle, 18 native). Native mappings are
better where it matters: real error codes, server-side tag filters, no Cloud
Control LRO latency, update semantics that do not depend on the Cloud
Control handler, drift on every property we serve, and the "API before
CloudFormation" fields (§ API before CloudFormation). This plan promotes
types from the generic tier to native mappings **in order of public usage**,
in batches of about ten, with a pipeline that makes each type cheap to draft
and expensive only where it has to be: real-AWS validation.

- Everything not promoted stays on the generic tier, unchanged.
- Later fallback: **tfaws** (hashicorp/aws through the Terraform plugin
  protocol, engine [tf-aws.md](../../../buldoz/docs/plan/tf-aws.md) steps 6–7) for
  types whose Cloud Control handler is missing or poor (no update handler,
  identifier-only reads) and which are not worth a native mapping. Not a
  goal of this plan; the ranking marks where it would help (`cc_update = N`).
- Non-goal: covering Terraform-only constructs (`aws_*_attachment`,
  `*_exclusive`, `aws_default_*`): the ranking records them as `property` or
  `none` (§ Ranking), and they shape which **properties** a native type must
  serve, not which types exist.

## Pipeline (one batch ≈ 10 types)

```
 (1) rank ──► (2) draft ──► (3) Floci loop ──► (4) real AWS ──► (5) merge
   ranking.csv   generator +    matrix + vectors    sharded build      both green
                 agent          (minutes, local)    (≈ 30–90 min)
                     ▲                │                  │
                     └── mapping fix ◄┴── "Floci diverges" mark
```

1. **Rank** (§ Ranking): take the next ~10 types by usage, adjusted for
   dependencies (a listener needs a load balancer and a target group: same
   batch) and cost class (costly types grouped in their own batch).
2. **Draft**: `scripts/draft_type.py AWS::<Service>::<Type>` writes the
   mapping, the curated overlay, the pinned schema, the samples skeleton, the
   vector scenarios and the runner-policy snippet from the CloudFormation
   schema and the botocore model (§ Draft generator). An agent completes the
   parts marked `x-draft` (update semantics, read assembly, defaults,
   samples values, drift calls) and writes the samples: create, update,
   replace (a create-only change), at least one drift (out-of-band call +
   expected plan), verify checks after each stage.
3. **Floci inner loop**: `test_native_mapping` (mapping ↔ registry ↔
   botocore), then `BULDOZ_MATRIX=full pytest conformance/aws/test_matrix.py
   -k <Service>.<Type>` until green, then `scripts/record_vectors.py --only
   <Service>/<Type>` and a review of the vectors. Minutes per iteration.
4. **Real AWS**: one CodeBuild run of the batch on the test account
   (§ Real AWS: time and cost), sharded. Every failure is either a mapping
   fix (back to 3, the fix re-recorded as a vector, which then pins the AWS
   behaviour offline) or a **Floci divergence**: the behaviour AWS shows and
   Floci does not, recorded in `conformance/aws/floci-divergences.yaml`
   (type, stage or call, what differs, since when) so the Floci matrix skips
   or adapts that check with the reason instead of failing.
5. **Merge** when Floci and real AWS both pass on the batch PR's head. CI
   replays the vectors offline on every push and reruns Floci only for the
   types a PR touches (§ CI minutes).

Batches are PRs on buldoz-aws; each batch's IAM additions for the test
runner are a separate `test-infra/**` PR, which waits for Antoine's go
(§ Real AWS: permissions).

## Floci: role and limits

Floci (2.6.0, 137 services, `curl http://127.0.0.1:19566/_floci/health`) is
the inner loop: free, local, ~1 s per call path, deterministic, run on every
push. Its limits decide what it can prove:

- **Fidelity.** Floci reproduces the API surface, not AWS's behaviour: no
  eventual consistency (list lag, attribute propagation: the SQS/KMS/Secrets
  `settle` findings of 12-18 were invisible on Floci), defaults it leaves out
  (`privilegedMode`, `ThresholdType`), errors it does not raise
  (`DeleteResource` of a missing VPC answers SUCCESS), IAM never evaluated
  unless enforcement is on, and permissions never checked against the
  ceiling. A green Floci matrix proves the mapping is self-consistent and
  the API calls well formed, nothing more.
- **The generic tier is not testable on Floci.** Its Cloud Control lists ~9
  types and has no `UpdateResource`; the generic tier stays covered by the
  Stubber unit tests, the M3 fault scenarios and the real-AWS nightly.
  Consequence: promotion can't be checked on Floci as "same behaviour as
  the generic tier"; the Cloud Control parity check is real-AWS only
  (§ Conformance additions).
- **fakecloud as a second emulator: Cloud Control only** (decided, Antoine,
  12-25). A trial on 12-24 (fakecloud 0.52.0, our full suite) found it below
  Floci everywhere else: 9 suite failures to Floci's 2 (shared by both:
  a stale checkout and a timing test), no Budgets, an empty
  Tagging API, loose IAM validation, lower-case Lambda condition keys. Its one
  edge is Cloud Control: `UpdateResource` (JSON Patch), `ListResources` and
  ClientToken replay, all refused by Floci. So: Floci stays the only
  per-push emulator; once the generic tier's update and list tests exist
  (today `test_update_through_cloud_control` and
  `test_role_lifecycle_through_cloud_control` are skipped stubs), they also
  run on fakecloud in an optional weekly job, with its gaps in a divergence
  file like Floci's. Its limits there: every request succeeds at once (no
  IN_PROGRESS), so the asynchronous path stays real-AWS only. Reported
  upstream: faiscadev/fakecloud#2877 (condition-key case), #2878 (Tagging
  API), #2879 (LogGroup identifier), #2880 (duplicate create succeeds). The
  trial's cross-target test fixes are in #48.
- **Services Floci lacks** (`floci = N` in the ranking): the type goes to
  real AWS directly, with vectors recorded from the real run (§ Conformance
  additions). In the top 200, see § Scope.
- **Slow or costly types** (RDS, CloudFront, EKS, NAT gateways, load
  balancers, OpenSearch…): Floci answers instantly, so the Floci matrix is
  cheap for them, but their real-AWS run is not: they run on real AWS
  **weekly** (and on the batch PR that adds or changes them), each in its
  own shard, under the budget guard (§ Real AWS).

## Scope

Usage = GitHub HCL files declaring the matching Terraform resources
(§ Ranking), summed over the Terraform types that are the same object
(`aws_lb` + `aws_alb`, `aws_security_group_rule` + the two `vpc_security_group_*_rule`).

The top 50 by usage (all CloudFormation types; 13 of them already native, `SQS::Queue` is 51st):

| # | CloudFormation type | Usage | Terraform types | Floci | Cost | Native | Note |
|---|---|---|---|---|---|---|---|
| 1 | `IAM::Role` | 178,688 | `aws_iam_role` | Y | cheap | **Y** |  |
| 2 | `EC2::SecurityGroup` | 162,816 | `aws_security_group` | Y | cheap | **Y** |  |
| 3 | `EC2::Instance` | 124,928 | `aws_instance` | Y | slow |  |  |
| 4 | `S3::Bucket` | 123,136 | `aws_s3_bucket` | Y | cheap | **Y** |  |
| 5 | `EC2::VPC` | 115,712 | `aws_vpc` | Y | cheap | **Y** | quota (5 per region by default) |
| 6 | `EC2::Subnet` | 105,600 | `aws_subnet` | Y | cheap | **Y** |  |
| 7 | `EC2::SubnetRouteTableAssociation` | 83,200 | `aws_route_table_association` | Y | cheap |  |  |
| 8 | `EC2::InternetGateway` | 81,536 | `aws_internet_gateway` | Y | cheap |  | quota (5 per region by default) |
| 9 | `EC2::RouteTable` | 78,464 | `aws_route_table` | Y | cheap |  |  |
| 10 | `IAM::RolePolicy` | 78,464 | `aws_iam_role_policy` | Y | cheap |  |  |
| 11 | `IAM::ManagedPolicy` | 68,160 | `aws_iam_policy` | Y | cheap | **Y** |  |
| 12 | `Logs::LogGroup` | 61,440 | `aws_cloudwatch_log_group` | Y | cheap | **Y** |  |
| 13 | `EC2::EIP` | 49,472 | `aws_eip` | Y | cheap |  | quota (5 per region by default) |
| 14 | `Lambda::Function` | 44,928 | `aws_lambda_function` | Y | cheap | **Y** |  |
| 15 | `ElasticLoadBalancingV2::Listener` | 44,080 | `aws_lb_listener`, `aws_alb_listener` | Y | costly |  |  |
| 16 | `ElasticLoadBalancingV2::LoadBalancer` | 44,028 | `aws_lb`, `aws_alb` | Y | costly |  |  |
| 17 | `ElasticLoadBalancingV2::TargetGroup` | 41,984 | `aws_lb_target_group` | Y | cheap |  |  |
| 18 | `EC2::SecurityGroupIngress` | 41,344 | `aws_security_group_rule`, `aws_vpc_security_group_ingress_rule` | Y | cheap | **Y** |  |
| 19 | `Route53::RecordSet` | 40,896 | `aws_route53_record` | Y | slow |  |  |
| 20 | `S3::BucketPolicy` | 40,704 | `aws_s3_bucket_policy` | Y | cheap |  | ceiling NoSharing |
| 21 | `RDS::DBInstance` | 38,908 | `aws_db_instance`, `aws_rds_cluster_instance` | Y | costly |  |  |
| 22 | `IAM::InstanceProfile` | 38,272 | `aws_iam_instance_profile` | Y | cheap |  |  |
| 23 | `DynamoDB::Table` | 34,944 | `aws_dynamodb_table` | Y | cheap |  |  |
| 24 | `Lambda::Permission` | 34,816 | `aws_lambda_permission` | Y | cheap | **Y** |  |
| 25 | `EC2::NatGateway` | 33,984 | `aws_nat_gateway` | Y | costly |  | quota (5 per region by default) |
| 26 | `EC2::KeyPair` | 33,216 | `aws_key_pair` | Y | cheap |  |  |
| 27 | `RDS::DBSubnetGroup` | 32,000 | `aws_db_subnet_group` | Y | cheap |  |  |
| 28 | `ECR::Repository` | 29,184 | `aws_ecr_repository` | Y | cheap |  |  |
| 29 | `CloudWatch::Alarm` | 27,008 | `aws_cloudwatch_metric_alarm` | Y | cheap |  |  |
| 30 | `KMS::Key` | 26,584 | `aws_kms_key`, `aws_kms_external_key` | Y | cheap | **Y** |  |
| 31 | `ECS::Cluster` | 24,864 | `aws_ecs_cluster` | Y | cheap |  |  |
| 32 | `EC2::Route` | 24,704 | `aws_route` | Y | cheap |  |  |
| 33 | `ECS::TaskDefinition` | 23,456 | `aws_ecs_task_definition` | Y | cheap |  |  |
| 34 | `AutoScaling::AutoScalingGroup` | 21,984 | `aws_autoscaling_group` | Y | slow |  |  |
| 35 | `ECS::Service` | 21,248 | `aws_ecs_service` | Y | slow |  |  |
| 36 | `SNS::Topic` | 20,416 | `aws_sns_topic` | Y | cheap | **Y** |  |
| 37 | `CertificateManager::Certificate` | 19,744 | `aws_acm_certificate` | Y | slow |  |  |
| 38 | `CloudFront::Distribution` | 19,392 | `aws_cloudfront_distribution` | Y | slow |  |  |
| 39 | `EC2::LaunchTemplate` | 18,800 | `aws_launch_template` | Y | cheap |  |  |
| 40 | `IAM::User` | 17,360 | `aws_iam_user` | Y | cheap |  | ceiling NoUsersNorKeys |
| 41 | `SecretsManager::Secret` | 17,344 | `aws_secretsmanager_secret` | Y | cheap | **Y** |  |
| 42 | `SSM::Parameter` | 16,512 | `aws_ssm_parameter` | Y | cheap |  |  |
| 43 | `IAM::OIDCProvider` | 15,712 | `aws_iam_openid_connect_provider` | Y | cheap |  |  |
| 44 | `EKS::Cluster` | 15,040 | `aws_eks_cluster` | Y | costly |  |  |
| 45 | `Events::Rule` | 14,752 | `aws_cloudwatch_event_rule` | Y | cheap |  |  |
| 46 | `SNS::Subscription` | 14,240 | `aws_sns_topic_subscription` | Y | cheap |  |  |
| 47 | `EKS::Nodegroup` | 13,696 | `aws_eks_node_group` | Y | costly |  |  |
| 48 | `KMS::Alias` | 13,424 | `aws_kms_alias` | Y | cheap |  |  |
| 49 | `EC2::SecurityGroupEgress` | 13,008 | `aws_vpc_security_group_egress_rule` | Y | cheap |  |  |
| 50 | `Route53::HostedZone` | 12,288 | `aws_route53_zone` | Y | slow |  |  |

### Phase A: the top 50 not yet native, in five batches

Taken in rank order among the non-native types (ranks 1–50 of 526 there,
usage ≥ 7,600), with three adjustments: `EC2::VPCGatewayAttachment` joins A1
(Terraform's `aws_internet_gateway` carries `vpc_id` inline; CloudFormation
needs the attachment), `AutoScaling::LaunchConfiguration` (rank 50) is left
out (accounts created since 2024 cannot create one; rank 51,
`Cognito::UserPoolClient`, takes its place), and the two types the ceiling
forbids wait in A6. Step Functions (`StateMachine`, rank 95), `SQS::QueuePolicy`
(67) and `SNS::TopicPolicy` (75), expected in Phase A, are not in the top 50:
Phase B for Step Functions; the two policies are in no tier today and went
first, in G1 (§ Types not served at all today).

| Batch | Types | Kind | Real AWS per run (est.) | Runs | Batch total |
|---|---|---|---|---|---|
| **A1** networking | `EC2::InternetGateway`, `VPCGatewayAttachment`, `RouteTable`, `Route`, `SubnetRouteTableAssociation`, `EIP`, `SecurityGroupEgress`, `VPCEndpoint` (gateway endpoints: free), `KeyPair`, `LaunchTemplate` | cheap, VPC quota (one VPC-bound shard) | ≈ 45 min, ≈ $0.20 | 3 | ≈ $0.6, half a day |
| **A2** IAM, config, messaging | `IAM::RolePolicy`, `IAM::InstanceProfile`, `IAM::OIDCProvider`, `KMS::Alias`, `SSM::Parameter`, `SNS::Subscription`, `Events::Rule`, `CloudWatch::Alarm`, `ECR::Repository`, `DynamoDB::Table` | cheap | 2 shards × ≈ 20 min, ≈ $0.15 | 3 | ≈ $0.5, half a day |
| **A3** containers, APIs | `ECS::Cluster`, `ECS::TaskDefinition`, `ApiGatewayV2::Api`, `Integration`, `Route`, `Stage`, `ApiGateway::RestApi`, `Resource`, `Method`, `Deployment` | cheap | 2 shards × ≈ 20 min, ≈ $0.15 | 3 | ≈ $0.5, half a day |
| **A4** DNS, certificates, edge, compute | `Route53::HostedZone`, `Route53::RecordSet`, `CertificateManager::Certificate`, `CloudFront::OriginAccessControl`, `CloudFront::Distribution`, `Cognito::UserPool`, `Cognito::UserPoolClient`, `EC2::Instance`, `AutoScaling::AutoScalingGroup`, `ECS::Service` | slow | ≈ 7 shards × 30–45 min ≈ 4 h of builds, ≈ $0.90 + cents | 2–3 | ≈ $2–3, 1–2 days |
| **A5** costly | `ElasticLoadBalancingV2::TargetGroup`, `LoadBalancer`, `Listener`, `ListenerRule`, `EC2::NatGateway`, `RDS::DBSubnetGroup`, `RDS::DBInstance`, `EKS::Cluster`, `EKS::Nodegroup` | costly | ≈ 6 shards × ≈ 50 min ≈ $1.10 + resources ≈ $0.80 (EKS ≈ $0.30, NAT ≈ $0.05, ALB ≈ $0.03, RDS ≈ $0.05, nodes) | 2–3 | ≈ $4–6, 2 days |
| **A6** blocked (◆ ceiling) | `S3::BucketPolicy` (`IAM::User` went native in G1, a dependency of the access key) | cheap | — | — | — |

Phase A in total: ≈ $10–15 of AWS and ≈ 6–8 working days of real-AWS
iterations, if the generator holds its share. Notes per batch:

- A1: every test needs a VPC; 5 per region (the default one included, the
  nightly uses some) serialises the shard. ◆ Ask for 20 (free quota
  request) before A1.
- A4: ACM DNS validation needs a domain whose zone the test account holds
  (◆ a test domain or a delegated subdomain, ≈ $0.50/month for the zone);
  without one the matrix can only create, read and delete a certificate
  pending validation. CloudFront with an ACM certificate needs us-east-1,
  which `ThisRegionOnly` denies: the distribution samples use the default
  CloudFront certificate. The `EC2::Instance` sample uses the smallest ARM
  type and an AMI from the public SSM parameter.
- A5: RDS and EKS runs exceed the observed 45-min build cap with their
  update and replace stages (a matrix cannot be split across builds: the
  stages share one object and one store). ◆ Get the cap lifted (the cause
  is still unknown, m4 § the build timeout), or skip `replace` for those
  types on real AWS (the create-only refusal stays pinned by vectors).

### Types not served at all today

153 Terraform types (2.8 % of the measured usage) are in no tier: no native
mapping, and nothing in the bundle (`in_bundle = N`, relation `same` or
`none`; `property` rows excluded). Three groups (ranking of 12-19; Antoine,
12-22: **these come first**, § Build order):

1. **A CloudFormation type Cloud Control cannot serve** (no create or no read
   handler, so the bundle skips it, `generated-report.json`): 14 Terraform
   types, 23,749 uses, 11 CloudFormation types. A native mapping is the only
   tier short of tfaws, so a native type of this group is imported from its
   pinned schema whatever its handlers (`registry/build.py` `serve_native`)
   and refuses `api: cloudcontrol` (`cloudcontrol.NATIVE_ONLY`). Batch **G1**
   (table below).
2. **Real resources CloudFormation does not model**: account and organization
   settings (`aws_iam_account_password_policy`, `aws_s3_account_public_access_block`,
   `aws_ebs_encryption_by_default`…), accepter sides (`aws_vpc_peering_connection_accepter`,
   `aws_ec2_transit_gateway_peering_attachment_accepter`…), objects without a
   CloudFormation type (`aws_main_route_table_association`, `aws_ebs_snapshot`,
   `aws_ami_from_instance`, `aws_kms_grant`…): 50 Terraform types, 14,297 uses
   (`note` of the CSV), plus 59 rows the ranking left unmapped (3,264 uses,
   none above 171). Each needs a registry type of our own (no upstream schema)
   and a mapping. Batches **G2 …** by usage.
3. **Not resources in Buldoz's model**: objects (`aws_s3_object` → assets),
   waits (`aws_acm_certificate_validation` → a Settle), `aws_default_*`
   (→ adopt), tags on a foreign object, `*_exclusive` markers, invocations,
   exports: 26 Terraform types, 51,579 uses. Not a native batch: each has
   its construct elsewhere (and `bdz convert` maps them).

Group 1 (G1):

| CloudFormation type | Terraform | Uses | Upstream gap | G1 |
|---|---|---|---|---|
| `IAM::AccessKey` | `aws_iam_access_key` | 6,048 | no create handler; ceiling | native, Floci matrix; real AWS waits on the ceiling (below) |
| `SQS::QueuePolicy` | `aws_sqs_queue_policy` | 5,000 | no read handler | native, Floci matrix |
| `SNS::TopicPolicy` | `aws_sns_topic_policy` | 4,136 | no read handler | native, Floci matrix |
| `IAM::UserToGroupAddition` | `aws_iam_group_membership` | 2,972 | no create handler; ceiling | native, Floci matrix; real AWS waits on the ceiling (below) |
| `EC2::NetworkAclEntry` | `aws_network_acl_rule` | 2,568 | no read handler | native, Floci matrix |
| `DocDB::DBCluster` | `aws_docdb_cluster` | 932 | no create handler; costly | native, Floci matrix; restores and `GlobalClusterIdentifier` unserved |
| `ElasticLoadBalancingV2::ListenerCertificate` | `aws_lb_listener_certificate` | 702 | no create handler; costly | deferred: needs a listener, load balancer, target group and certificate (A4, A5) |
| `EC2::VPNGatewayRoutePropagation` | `aws_vpn_gateway_route_propagation` | 568 | no read handler | deferred: needs a route table and gateway attachment (A1) and a VPN gateway |
| `SES::ReceiptRule` | `aws_ses_receipt_rule` | 339 | no create handler | native, Floci matrix |
| `FSx::FileSystem` | `aws_fsx_{lustre,windows,ontap,openzfs}_file_system` | 464 | no create handler; costly | deferred: Floci lacks FSx, so real AWS only (◆ below) |
| `S3::StorageLens` | `aws_s3control_storage_lens_configuration` | 20 | nested primary identifier | deferred: an identity must be top-level (engine 02) |

A type's dependency must be native too (a samples file's `needs` name native
types), so G1 also makes native what its samples need: `IAM::User` (all but
`LoginProfile`), `IAM::Group`, `EC2::NetworkAcl`, `SES::ReceiptRuleSet`. None
of G1 has run on real AWS yet (the batch PR lists the runner statements).
The ceiling (v6) still denies the IAM part: `NoUsersNorKeys` denies
`iam:CreateAccessKey` everywhere, and `IamWritesUnderTestPathOnly` has no
`group/buldoz-test/*`; allowing keys calls for an "every new user bounded"
statement beside `EveryNewRoleBounded`, or a key on an unbounded user is an
admin credential (root change, ◆2's follow-up).

◆ `FSx::FileSystem`: Floci does not emulate FSx, and § Decided sends a type
Floci lacks to Cloud Control, which cannot serve this one. Native with a
real-AWS-only matrix (costly: a Lustre file system bills by the hour), tfaws,
or left out?

### Property track (served subset of types already native)

Terraform splits out what CloudFormation keeps as properties; their usage
says which unserved properties of native types matter (relation
`property` in the ranking):

| Native type | Unserved properties (usage where Terraform splits them out) |
|---|---|
| `S3::Bucket` (19 unserved) | `LifecycleConfiguration` (22,688), `AccessControl` (9,504), `WebsiteConfiguration` (7,616), `NotificationConfiguration` (5,936), `LoggingConfiguration` (5,408), `CorsConfiguration` (4,752), `ObjectLockConfiguration` (1,844), `ReplicationConfiguration` (1,702) — public access block, versioning, encryption and ownership (the four most used) are served; `AccessControl` needs `s3:PutBucketAcl`, which the ceiling's `NoSharing` denies (◆ as A6) |
| `Lambda::Function` (20 unserved) | not split out in Terraform, so not measured; common in `aws_lambda_function` blocks: `Layers`, `DeadLetterConfig`, `TracingConfig`, `KmsKeyArn`, `EphemeralStorage`, `LoggingConfig`, `ImageConfig` + `PackageType` (container images) |
| `SecretsManager::Secret` | `SecretString` (13,280 via `aws_secretsmanager_secret_version`): the runner may never read or write a value (m4 § runner) ◆: Floci + vectors only, or a ceiling exception for `bdzt` secrets |

These go into the batches as "type + properties" items (one S3 step per
batch from A2 on), with the same definition of done.

### Phase B: up to ~200

The next ~150 non-native types (ranks 51–200, usage 7,600 down to 553):
140 cheap, 28 slow, 32 costly among the top 200; five services Floci lacks
(`Amplify::App`, `Amplify::Branch`, `AppRunner::Service`,
`CodeStarConnections::Connection`, `CodeCommit::Repository`: real AWS
directly); account singletons (`GuardDuty::Detector`, `Config::*`,
`SecurityHub::Hub`, `ApiGateway::Account`: one test at a time, restored
after) and the ceiling's `Organizations::*`, `SSO::*`, `IAM::AccessKey`,
`IAM::UserPolicy`, `IAM::UserToGroupAddition` (◆ same decision as A6).
About 15 batches: ≈ 10 cheap (≈ $0.6 each), 2 slow (≈ $3), 3 costly (≈ $6):
≈ $30 over the phase. The ranking is refreshed first (the counts move).

## Draft generator

`scripts/draft_type.py <CloudFormation type> [--batch name]`, deterministic,
offline (reads the pinned archive, `inputs.ensure_archive()`, and the locked botocore), writes drafts a
human or agent then completes. It never overwrites a file that exists
without `--force`.

### Inputs

| Input | Where | Gives |
|---|---|---|
| CloudFormation schema | `registry/upstream/cloudformation-archive/CloudformationSchema.zip` | properties, types, `primaryIdentifier`, `createOnlyProperties`, `readOnlyProperties`, `writeOnlyProperties`, `tagging` (property, tag on create, permissions), `handlers.*.permissions`, `handlers.*.timeoutInMinutes`, `handlerSchema` (list needs a parent) |
| botocore service model | `botocore/data/<service>/<version>/service-2.json` (locked version) | operations, input/output shapes, member names and types, required members, error shapes, documentation strings |
| botocore paginators | `paginators-1.json` | list pagination: input/output tokens, `result_key`, `limit_key` |
| botocore waiters | `waiters-2.json` | `wait` blocks (`NatGatewayAvailable`, `DBInstanceAvailable`…) |
| existing mappings | `mappings/AWS/**.yaml` | patterns per service (EC2 tag filters, IAM paths, error tables) to copy |
| the registry build | `buldoz_aws.registry.build` | the generated entry of the type (what the generic tier serves today: ownership, identity, observe) |
| ◆ CloudFormation handler source | `aws-cloudformation-resource-providers-*` (Apache-2.0 only, `mappings/SOURCES.md`) | call order, reset values, error meaning, when open source (not for DynamoDB, EC2, RDS) |

◆ The Terraform AWS provider (MPL-2.0) knows the waiters, the eventual
consistency windows and the defaults better than any other public source.
Reading it as documentation (no code copied) vs not at all: today's rule
(Apache-2.0 sources only, SOURCES.md) says not at all.

### What it can infer

- **Operations per handler** from `handlers.<h>.permissions`: `ec2:CreateNatGateway`
  → operation `CreateNatGateway` of botocore `ec2` (IAM action = operation name for
  nearly every service; a small exception table for the rest: S3 tagging,
  `iam:PassRole`, Lambda `GetFunction*`). Create = the first
  `Create*/Put*/Run*/Allocate*/Register*` of the create handler; read = its
  `Describe*/Get*/List*Tags*`; delete; update = the update handler's writes.
- **Property ↔ parameter** by normalized name (case-insensitive, without
  `_`), recursively through structures; a type mismatch proposes a codec
  (`integer` ↔ botocore `string` → `int_string`; `object` ↔ string with
  "JSON" in its doc → `json_string`; IAM policy documents → `iam_json`).
- **Identifier**: the `primaryIdentifier` property found in the create
  output (`$out.NatGateway.NatGatewayId`) or built from inputs (derived
  identity: `create.identifier` without `out`, so known at plan).
- **Read**: the describe call by identifier (`NatGatewayIds: [$id.NatGatewayId]`,
  first item), `unpack` of same-named members, tags from the tag shape
  (`Tags` list or map → `tag_list()`).
- **Tagging**: tag on create when the create input has `Tags` or
  `TagSpecifications`; the tag API from `tagging.permissions`
  (`TagResource`/`UntagResource`, `CreateTags`/`DeleteTags`,
  `AddTagsToResource`/`RemoveTagsFromResource`); the tag shape.
- **List**: the list handler's operation, its paginator (`items`,
  `page_size`), a parent property from `handlerSchema` (`children_of`); EC2
  `tag:` filters for `by_owner` on the server.
- **Errors**: botocore error shapes named `*NotFound*`, `NoSuch*`,
  `ResourceNotFoundException` → `gone`; `*AlreadyExists*`, `*Conflict*` →
  `AlreadyExists`; EC2 (no modelled errors) → the `Invalid<Name>ID.NotFound`
  pattern.
- **Waits**: waiters whose operation is the read call (`until` from the
  acceptors, `fail_if` from the failure acceptors).
- **Overlay**: identity (`derived` when the primary identifier is a
  writable create-only property), natural key, ownership (from tagging),
  observe (bulk when the list needs no parent), timeouts (from
  `timeoutInMinutes`), `api_calls` (from the permissions), the served
  subset = every writable property the draft could map.
- **Samples skeleton**: required properties with schema-valid placeholder
  values (`{name}`, enums' first value, patterns' simplest match), `update`
  = a mutable scalar, `replace` = a create-only property, a drift through
  the update operation; `needs` from properties whose name ends in `Id`/`Arn`
  and matches a type (`VpcId` → `EC2/VPC.yaml`).
- **Runner policy snippet** for the test-infra PR (the handlers'
  permissions, scoped to `bdzt` names where the ARN allows) and the aws-nuke
  type names for the janitor.

Each guess carries a confidence; anything under the bar is an `x-draft`
note in the file (`x-draft: [{at: update[2], why: "ModifyX takes the whole
block: check unset"}]`) that the agreement test refuses on merge.

### What needs an agent or a human

- **Update semantics**: which values reset a property (`cleared`), whole
  block vs member updates (the O-20 pattern), `per_property`, `add`/`remove`
  collections, call order (enable → configure → disable).
- **Read assembly** across several calls, "not configured" vs "gone"
  (`optional`), objects in a deleting state (`absent_if`).
- **Defaults and normalizers** the API fills or rewrites (policy documents,
  CIDR forms, ARNs vs names), nested defaults; most found only on real AWS.
- **Eventual consistency**: `observe.lag`, `settle`, IAM pairs: real AWS only.
- **Samples that AWS accepts** (valid CIDRs, a role the service can assume,
  the needs' wiring) and meaningful drift calls.
- **Served subset decisions** (§ Definition of done) and anything needing a
  hook.

◆ Expected share: the generator writes ~60–70 % of a simple type's mapping
lines (SSM Parameter, ECR Repository, CloudWatch Alarm) and less for EC2
composites. Measured on the first step's back-test (§ Build order) before
batch A1 commits to the batch size. Measured: § Back-test (12-19).

### As built (12-19)

`scripts/draft_type.py AWS::<Service>::<Type> [--out root] [--force]
[--served P,Q] [--print]`, offline, deterministic, well under a second per
type (two seconds for the first ELBv2 type: the service is found by scanning
botocore's models). Every input of the table above but the registry build and
the handler sources: the CloudFormation schema (pinned file, else archive),
botocore's model, paginators and waiters, the Service Authorization Reference
snapshot when the service is vendored (operation ↔ action table, ARN formats,
dependent actions; otherwise the ARN parts are TODO and the report says to
run `sync_service_reference.py`), and the other mappings of the same service
(EC2's settling retry). The type's own mapping is never read: drafting a
mapped type is drafting it from scratch. Writes four files: the mapping (with
its `x-permissions` stub), the samples skeleton, the vector scenarios skeleton
(`conformance/mapping-vectors/scenarios/<Service>/<Type>.yaml`, the format
step 2 makes the runner's) and a report
(`docs/plan/aws-coverage/drafts/<Service>-<Type>.md`: each inference and how
it was made, the notes, the unmapped properties, the curated overlay facts
and the runner policy snippet). The curated overlay and the pinned schema are
not written yet: the overlay needs the `overrides` bases of the build, so its
facts go to the report for the agent to place.

A draft carries `x-draft: [{at, why}]` (always at least the `review` entry:
never run) and `TODO…` placeholder strings; it loads in the interpreter
(schema, expressions) so the Floci loop can start at once, and
`test_native_mapping.py::test_no_draft_left` refuses it on merge until every
note is resolved. Tests: `packages/buldoz-aws/tests/test_draft_type.py` (the
inference pieces, the parts on SQS/SNS/Logs/EC2/KMS/SSM, validity of drafts
of eight types, golden drafts of `SSM::Parameter` and `EC2::RouteTable`, and a
floor on the back-test below).

What it infers, beyond the list above: attribute-map APIs (SQS/SNS
`Attributes`: keys from the key enum or the member's documentation, codecs from
the type mismatch, `per_property` for `AttributeName`/`AttributeValue`), one
entry per property where the documentation says "one attribute at a time"
(EC2 `Modify*Attribute`), one read call per attribute for selector reads
(`DescribeVpcAttribute` `Attribute: enableDnsSupport`, `{Value}` boxes
unwrapped), `Enable*`/`Disable*` pairs on a boolean, `Put*`/`Delete*` as
call/unset, a `Put` create the update handler also calls (SSM `PutParameter`
+ `Overwrite`), `after_create` when the create handler calls the update
operation, derived ARN identifiers from the reference's format,
`returns_existing` from the create's documentation, `absent_if` from default
flags (`DefaultForAz`, `IsDefault`), deletion timestamps and deleting states,
a natural-key `lookup` (SQS `GetQueueUrl`), `x-permissions` `arn`/`related`
bindings, dependent-action classes and "X is not served" reasons for the
handler permissions of unserved properties.

### Back-test (12-19)

`scripts/backtest_draft.py [types] [--details]`. Each type is drafted from
scratch over the properties its hand-written mapping serves (the curated
overlay's schema) and both mappings are reduced to **facts**: one per leaf of
the loaded YAML (a parameter, a property expression, a flag, a covered
property, a permission class or reason), calls keyed by operation, `as` names
canonicalized, so layout, anchors, order and naming do not count; a fact is
the "line" of this plan's estimate. Each hand fact is **right** (same value),
**wrong** (another value: a guess the agent must catch) or **missing** (absent
or `TODO`: flagged work); **extra** counts the draft's facts the hand mapping
lacks.

The five types of step 1:

| Type | Hand facts | Right | Wrong | Missing | Extra | x-draft notes |
|---|---|---|---|---|---|---|
| `SQS::Queue` | 77 | 63 (82 %) | 3 (4 %) | 11 (14 %) | 0 | 6 |
| `SNS::Topic` | 66 | 49 (74 %) | 7 (11 %) | 10 (15 %) | 1 | 9 |
| `Logs::LogGroup` | 60 | 53 (88 %) | 1 (2 %) | 6 (10 %) | 1 | 3 |
| `EC2::Subnet` | 54 | 51 (94 %) | 2 (4 %) | 1 (2 %) | 0 | 5 |
| `KMS::Key` | 88 | 61 (69 %) | 6 (7 %) | 21 (24 %) | 8 | 11 |
| **all** | 345 | **277 (80 %)** | **19 (6 %)** | 49 (14 %) | 10 | |

By part: tags, codecs, identifiers, lookup 100 %; create 85 %, read 82 %, list
81 %, x-permissions 76 %, update 71 %, delete 65 %, settle 0 %.

- **Wrong** (19): read normalizations the API's answers call for and the
  schema does not show — `nonempty()` of strings answered `""` when unset (SNS
  attributes, KMS description), `|| 'false'` for flags the API leaves out
  (SQS/SNS FIFO flags), `to_bool()` (Subnet, KMS rotation); KMS's coupled
  enable/rotation conditions (rotation cannot change on a disabled key);
  where a value is taken from (`$patch` vs `$props`, the tag ARN from the
  describe vs the built one, `TopicName` from the identifier vs the read);
  `KeyManager == 'AWS'`; SQS's update covering the create-only FIFO flag.
  Most are equivalent or close; the normalizations show as a plan that is
  not empty right after an apply.
- **Missing** (49): what the plan already gives to the agent: `cleared`
  values and `omit` (FIFO flags on standard queues/topics), `settle` (real
  AWS only), KMS's describe-before-delete and 7-day window, `page_size`, the
  Tagging API `owned` block, reasons for permissions the handlers list for
  unserved features (log deliveries, delivery-status roles).

**The five are the generator's design set** (its rules were written looking at
them), so 80 % is optimistic. Two held-out groups:

| Group | Hand facts | Right | Wrong | Missing |
|---|---|---|---|---|
| Looked at while fixing generic bugs (`EC2::SecurityGroup` 71 %, `EC2::VPC` 76 %, `SecretsManager::Secret` 56 %, `IAM::Role` 40 %, `IAM::ManagedPolicy` 25 %) | 391 | 189 (48 %) | 29 (7 %) | 173 (44 %) |
| Never looked at (`Budgets::Budget` 11 %, `CodeBuild::Project` 13 %, `EC2::SecurityGroupIngress` 9 %, `Lambda::EventSourceMapping` 26 %, `Lambda::Function` 32 %, `Lambda::Permission` 48 %, `S3::Bucket` 43 %, `Scheduler::Schedule` 31 %) | 847 | 232 (27 %) | 52 (6 %) | 563 (66 %) |

The held-out types are the hard ones on purpose (the first mapped were the
composites and the multi-API types); there the draft gives the skeleton
(operations, identifiers, tags, list, the simple properties) and the agent
writes the read assembly, the collections (`add`/`remove`, `for_each`
deletes), the hooks and the whole-block updates, which are most of the facts.
The **wrong share holds at 6–7 %** in every group: the reviewer reads every
line, not only the notes, and the Floci loop and the vectors catch the rest.

**◆11 settled: batch size confirmed at ~10 for simple types, halved for
composites.** Single-API types (one create, one describe, attribute calls:
the five, VPC, SecurityGroup, most of A1 and A2 — RouteTable and
InternetGateway draft with no note but `review`, SSM Parameter with two) get
70–95 % of their facts from the generator, above the 60–70 % expected:
batches A1 and A2 stay at ten. Multi-API types (several sub-resource calls,
collections, nested blocks: DynamoDB Table, ECS Service, Auto Scaling group,
RDS DBInstance, EKS, CloudFront Distribution, Cognito user pool, the A4/A5
majority) get 25–45 %: count each as two in a batch (A4 and A5 become two
batches of ~5 each), and the full-parity rule (§ Decided) makes them larger
still (RDS DBInstance: 83 writable properties, 28 left unmapped by the draft).
Drafting stays cheap either way; real-AWS time (§ Real AWS) remains the
bottleneck.

## Definition of done (per type)

1. Mapping, curated overlay and pinned schema (sha256 in `SOURCES.json`);
   `test_native_mapping` agreement passes; no `x-draft` left.
2. **Served subset** ◆: every writable top-level property of the
   CloudFormation schema is served, or each unserved one is listed with a
   reason (the build records them, `generated-report.json` `unserved`).
   Promotion must not take away what the generic tier served: see ◆ below.
3. Samples file with `sample`, `update`, `replace`, ≥ 1 `drift`, `verify`
   for create and update; needs declared.
4. Vectors covering spec § 17.5's minimum for the type, recorded and
   reviewed.
5. Floci: full matrix green, or each skipped check listed in
   `floci-divergences.yaml` with its reason.
6. Real AWS: full matrix green on the batch head (commit and build id in the
   PR), sweep clean, janitor type listed, runner statements least-privilege.
7. ◆ Cloud Control parity on real AWS: the native read of the sample object
   equals Cloud Control's `GetResource` of it, normalized (§ Conformance
   additions).
8. `ranking.csv` regenerated (`native = Y`); mapping header comment says
   where it was drafted from.

◆ **Promotion and the served subset.** The generic tier serves every
property of the schema; a native mapping serves a subset (S3 Bucket leaves
out 19, Lambda Function 20). Promoting a type therefore removes properties a
program could set yesterday. Options: (a) a type is promoted only when it
serves every writable property; (b) tier selection per object: a resource
setting an unserved property stays on Cloud Control (the provider decides
per Apply from the properties set; needs both paths to agree on state
shape, which they do: same registry entry); (c) accept the narrowing, listed
in the release notes. Proposal: (b) as the rule, (a) as the target for the
top 50.

## Real AWS: time and cost

### Measured base

- Nightly of 12-19 (18 native types, 162 tests, 4 xdist workers, ARM
  general1.small): ~16 min from the deploy's end to the status, sweep and
  janitor included.
- On Floci, the per-type engine test takes 20–85 s (settle waits); real AWS
  adds IAM pairs (≤ 2 min) and settle windows (≤ 90 s).
- CodeBuild ARM small in eu-north-1: $0.00365/min (price list 12-15).
- Observed build cap: **45 min** whatever the project says
  ([m4-real-aws.md](m4-real-aws.md) § the build timeout); a shard must fit.

### Estimate per batch (to check on A1)

| Batch kind | Per type (worker-min) | Batch of 10, wall | CodeBuild $ | Resources $ | Runs to green | Per batch |
|---|---|---|---|---|---|---|
| cheap (IAM, SSM, ECR, Events, Logs, CloudWatch, DynamoDB, API Gateway v2…) | ≈ 8 (engine ≈ 3, kit + plain ≈ 5) | 2 shards × 8 workers: ≈ 10–15 min of tests + 5 min setup and sweep each | ≈ $0.15 | < $0.05 | 2–4 | **≈ $0.5, 1–2 h** |
| slow (Route 53 records, ACM, ECS service, ASG, CloudFront distribution) | 15–60 (each stage waits minutes; a distribution deploys in 5–15 min) | one shard per slow type, ≤ 45 min | ≈ $0.15 per shard | cents | 2–3 | **≈ $1–3, half a day** |
| costly (NAT, load balancers, RDS, EKS, OpenSearch, ElastiCache) | 45–90 (RDS create ≈ 8 min, modify ≈ 5–10, replace = a second create; EKS ≈ 15 + 10) | one shard per type | ≈ $0.15–0.30 per shard | NAT ≈ $0.05, ALB ≈ $0.03, RDS t4g.micro ≈ $0.05, EKS ≈ $0.15 per run | 2–3 | **≈ $2–5** |

So Phase A's batches cost ≈ $10–15 of AWS in total: real-AWS **time**
(builds, iterations, review of failures), not money, is the bottleneck.

### Sharding

- The nightly project already takes `PYTEST_ARGS`: a shard is a `StartBuild`
  with `-k "<types>"` and `BULDOZ_TEST_STORE_ID` of its own (the sweep
  separates stores by build). ARM/Small runs 15 builds concurrently in the
  account.
- Shards respect quotas: the 5-VPC limit (VPCs, internet and NAT gateways,
  EIPs are `quota` types in the ranking) puts every VPC-needing type in one
  shard per run, or ◆ a quota increase request (VPCs to 20, free).
- A batch run = 1–2 shards for its cheap types + one per slow or costly type.

◆ **Who starts a batch run.** The trust root is `main` (the deploy job runs
`main`; the nightly tests the deployed commit). A batch must pass real AWS
*before* merge, so its head must run on the account: (a) Antoine starts the
nightly project from the console with `PROVIDER_REF` = the PR head and
`PYTEST_ARGS` (the runner's permissions still come from `main`'s
test-infra); (b) merge on Floci green, real-AWS failures fixed in
follow-ups, the type flagged `experimental` until its first green night;
(c) a "batch" CodeBuild project in test-infra started by a GitHub label
through the App (new trust path). Proposal: (a) for Phase A, revisit for
Phase B.

### Permissions (test-infra)

Each type needs runner statements (`test-infra/policies.py`) and janitor
types (`TYPES_BY_STATEMENT`; a test already fails on a write statement
without one). `test-infra/**` PRs wait for Antoine's go, then a deploy
(02:30, or by hand). ◆ One test-infra PR per **phase** (every service of
Phase A at once, from the generator's policy snippets), not per batch, so
batches don't wait on review. Runner policy size: two managed policies of
6,144 characters each today; Phase A needs ~2 more (◆ split by service
family).

**Next (decided 12-23, design in buldoz-testinfra
[`docs/plan/aws-runner-permissions-from-buldoz-aws.md`](https://github.com/buldoz-dev/buldoz-testinfra/blob/main/docs/plan/aws-runner-permissions-from-buldoz-aws.md)):**
each type's runner permissions and janitor types come from this repository.
They are generated from the mappings' declared permissions (M7.4) and the
samples (a `janitor:` key) into a checked-in artifact that testinfra's deploy
consumes, gated by testinfra's escalation test. A batch then needs no
testinfra PR, and the ceiling stays the boundary. The paragraph above
describes the hand-written path that this replaces (test-infra lives in
buldoz-testinfra `aws/` since 12-19).

Ceiling (root-only change) conflicts in the top 50:

- `AWS::S3::BucketPolicy` (rank 20): `NoSharing` denies `s3:PutBucketPolicy`.
- `AWS::IAM::User`, `AccessKey`, `UserPolicy`: `NoUsersNorKeys`.
- `AWS::SNS::TopicPolicy`, `AWS::SQS::QueuePolicy` pass (they set
  attributes, not `AddPermission`), but they can grant other accounts:
  the same exposure `NoSharing` closes elsewhere.

◆ Either the ceiling allows them with conditions (a bucket policy cannot be
conditioned on its content; only on the bucket name `bdzt*` and the account
being dedicated), or these types are Floci + vectors only, marked
`real-aws: untested` in the ranking and the docs.

### Recurring cost after promotion

The nightly runs every native type in full. Per type ≈ 8 worker-min (cheap):
68 types after Phase A ≈ 540 worker-min ≈ 3 shards of 45 min with 4 workers
(≈ $0.50/night, ≈ $15/month) — on top of the $20 budget's other uses.
◆ Proposal: nightly = full matrix for the types changed since their last
green night + smoke (create, destroy) for the rest; full for everything
weekly; costly and slow types weekly only. Estimated ≈ $5–8/month after
Phase A, ≈ $15/month after Phase B; ◆ budget cap 20 → 40 USD at Phase B.

## CI minutes (GitHub Actions)

**Built** (build order step 2, 12-19). Before: one job, ~6 min per run,
`BULDOZ_MATRIX=full` on pushes to `main` and the 03:17 nightly, `changed` +
smoke on pull requests; any change to shared code (interpreter, cloud layer,
matrix, `BULDOZ_REV`, `uv.lock`) made every type full on a pull request too.
At 200 types that would have been +65 min per push to `main`. The rule:
**per-push cost stays flat as types grow**.

| Trigger | Before | Now (`conformance/aws/matrix.py` § Selection) |
|---|---|---|
| pull request | full for changed types, smoke for the rest; all full on a shared-code change | vectors (every type, offline, spread over the xdist workers) + full Floci for the **touched** types; a shared-code change adds the **sentinel set** |
| push to main | full, every type | the same `changed` against the previous main commit (`github.event.before`) |
| nightly (03:17, engine `main`) | full | `sentinel` + vectors (◆ rotation not built: the weekly run covers the rest) |
| weekly (Sunday 04:41) | — | `floci-weekly.yml`: every type full, 4 shards (`BULDOZ_MATRIX_SHARD=k/4`), Floci divergence probes |
| manual | full | ci.yml: mode input (default `sentinel`); a full run is `floci-weekly.yml` by hand, on any branch |

A type is **touched** by its samples, mapping, curated overlay, pinned
schema, hand-written driver or `floci-divergences.yaml` entries. Its vectors
and scenarios select nothing: they replay offline on every push. Smoke for
untouched types is gone (the vectors and the sentinels catch shared
regressions, the weekly run the rest).

**Sentinel set** (`matrix.SENTINELS`, 11 of 18): SQS Queue (default kit
sample, settle, string codecs, returns_existing), S3 Bucket (composite steps,
for_each, optional/gone, HEAD 404, more_results), IAM Role (retries and
consistency pairs, add/remove, iam_json, update key, tag_reads), IAM
ManagedPolicy (the Python hook), Lambda Function (waits with fail_if,
rollback, inline zip, the secret role), EC2 VPC (EC2 tag filters, waits,
absent_if, quota), EC2 SecurityGroupIngress (tagless, children_of, a need's
need), Lambda EventSourceMapping (shared needs, create.calls, poll_again,
type errors), SNS Topic (natural key, per_property), CodeBuild Project
(for_each batches, list items, whole-set tags), Secrets Manager Secret (wait
in_row and timeout, settle). Chosen by set cover over the vectors' `covers`
(pure evaluation left out: functions, codecs, values),
every role and kit check, a shared need and a quota type;
`test_sentinels_cover_every_construct` fails when a new type brings a
construct no sentinel drives (two exceptions, `VECTORS_ONLY`: Scheduler's
message-matched retry, which Floci never triggers, and `let`). Out of it:
Budget, EC2 SecurityGroup and Subnet, KMS Key, Lambda Permission, Logs
LogGroup, Scheduler Schedule (most still created as needs of a sentinel).

Measured (12-19, local: 4 xdist workers, Floci 2.6.0, the whole suite as
the CI job runs it; the 2-vCPU runner is slower, the proportions hold):

| Push | Before | Now |
|---|---|---|
| shared code (18 of the last 25 merges to main) | 329 s wall, 1,041 worker-s, matrix 537 (18 types) | 311 s, 894 worker-s, matrix 396 (11 sentinels) |
| one type (SQS, the costliest: 141 worker-s, 25 s settle per write) | 329 s on main; PR ≈ 141 + 64 smoke | 178 s, 638 worker-s |
| no type (docs, workflows, vectors) | 329 s on main; PR: smoke 64 worker-s | 155 s, 499 worker-s |
| weekly, 4 shards | — | tests 91 / 57 / 75 / 38 s per shard (matrix 143 / 132 / 170 / 102 worker-s); the shards' union = the 127 matrix tests of the old full run |

The floor is now the rest of the suite (≈ 490 worker-s: fault scenarios,
generic tier, rebuilds, package tests), bound by `test_5xx_transient_retries`
(123 s). At 200 types a push costs that floor + its touched types (+ the
sentinels on a shared change) + ≈ 2,500 vectors (< 1 min with xdist); the
weekly run ≈ 200 × 30 worker-s ≈ 6,000 worker-s, over 4 shards of 4
workers ≈ 6–7 min of tests each here (more on the runners: more shards are
one line of the job matrix).

**Floci divergences** (`conformance/aws/floci-divergences.yaml`, empty at
12-19: every type passes on Floci as written): entries `{type, check,
differs, since}`, `check` a kit or plain check or an engine stage; skipped on
Floci only, and probed whenever the type runs full on Floci
(`test_floci_divergence_still_needed`: xfail while still needed, fails once
Floci passes, i.e. a stale entry). Floci quirks a mapping tolerates (both
targets pass) stay comments in the mapping.

**Coverage** (`conformance/aws/coverage.py`, `test_coverage.py`;
`python -m conformance.aws.coverage` prints the table): per native type,
mapping, overlay, pinned schema, samples (update, replace, drift, verify
after create and update where they apply), scenarios, § 17.5's vector
minimum, derived and cross-checked permissions, no `x-draft`. Seven gaps
predate the definition of done (`KNOWN_GAPS`: Budget's list vector, create
verifies of KMS Key, EventSourceMapping, Function, SNS Topic, Schedule, the
update verify of SecurityGroup) and fail the test once closed. Not checkable
here: the janitor type (buldoz-testinfra) and the real-AWS record (◆).

Open:

- ◆ **Engine bumps.** `BULDOZ_REV` and `uv.lock` are shared code: a bump
  runs the sentinels only, and the engine's `main` reaches the other types
  in the weekly run. Proposal: run `floci-weekly.yml` by hand on the bump
  branch before merging (≈ 4 × 3 min), or make bump PRs full.
- ◆ **Settle on Floci.** A mapping's `settle` is a fixed wait on Floci too
  (SQS 25 s per write, KMS and Secrets Manager 8 s): ≈ 250 of the 537
  matrix worker-s. A test-only knob shortening it on Floci (no eventual
  consistency there) would halve the weekly run, at the price of not running
  the settle path as written.
- Divergence granularity is a check or a stage (`verify` = every verify
  list); finer (one verify call) when a real entry needs it.

## Conformance additions

- **`conformance/aws/floci-divergences.yaml`** (built, § CI minutes): per
  type, the checks Floci cannot pass and why (`{type, check, differs,
  since}`); the matrix skips them on Floci with the reason, never on real
  AWS. A divergence nobody hits any more fails its probe (stale entry).
- **Vectors recorded from real exchanges**: a botocore event hook in the
  matrix records each call and answer of a stage (`BULDOZ_RECORD_VECTORS=dir`),
  written as vector candidates; on real AWS this pins the AWS behaviour
  (the answer Floci gets wrong) offline. Reviewed by hand like every vector;
  account ids and ARNs rewritten to the vectors' fixed instance.
- **Scenarios as data** (built): `record_vectors.py`'s per-type scenarios
  are `conformance/mapping-vectors/scenarios/<Service>/<Type>.yaml`
  (`scenarios.schema.json`; the generator writes the skeleton); the script
  stays the runner. One Python file for 200 types does not scale.
- **Coverage check** (built, § CI minutes, but for the last two): every
  native type has samples, the § 17.5 minimum of vectors, no `x-draft`, a
  janitor type, and a real-AWS record (`verified: {commit, build, date}` in
  its samples file, written by the batch run's report).
- **Cloud Control parity** (real AWS only, ◆): after the create stage, read
  the object through the native mapping and through Cloud Control
  `GetResource`; equal once normalized, or the difference is listed. Free
  evidence that a mapping agrees with AWS's own handler, and the check that
  per-object tier selection (◆ (b) above) keeps one state shape.
- **List checks for `list_complete` and the tag index**: a promoted type
  whose list answers complete models gets `observe.list_complete: true`
  after a real-AWS check; a type the Tagging API indexes joins
  `tagindex.VERIFIED_TYPES` after `test_owned_types` passes for it.

## Tracking AWS: weekly input refresh

Built in step 3 (12-19): `.github/workflows/refresh.yml` (weekly, Monday
06:00 UTC, and by hand) regenerates the inputs and opens one pull request
with a diff report (`scripts/input_diff.py`), so new services, types and
fields reach users within a week of their release. One run:

1. `input_diff.py STAGE --fetch --bundle --apply` downloads upstream's
   current inputs into a stage directory (public endpoints, no credentials):
   the CloudFormation archive of eu-west-1 (the build's) and of eu-north-1
   (the test region, report only), the service reference files of the
   vendored services, the models of the services the provider calls from
   PyPI's latest botocore wheel (digest checked against PyPI's), and
   hashicorp/aws's latest version (OpenTofu registry). It compares them with
   the checkout's inputs (botocore: the locked one, installed), builds the
   registry with the new archive in a temporary directory (≈ 10 s), writes
   the report, then pins the new archive (`SOURCES.json`).
2. `sync_service_reference.py --refresh`, `uv lock --upgrade-package botocore`
   (and boto3, s3transfer), `derive --write`, `registry.build --write-report`,
   `draft_type.py --golden` (the golden drafts name the locked botocore: a
   bump moves their provenance line; the body lists every golden file that
   moved, "botocore version only" or **content** with its diff, for review).
3. Checks in the same run: ruff, `build --check`, the service reference
   check, `derive --check` (a newly derived action must be explained), the
   offline tests (no Floci). A failure does not stop the PR: the body shows
   each check's result and the failure output.
4. When an input moved: the archive is mirrored (below), the branch
   `refresh/inputs` (written only by this workflow, replaced each week) is
   pushed, the PR opened or its body replaced, and `ci.yml` dispatched on the
   branch.

The report (Markdown, deterministic; tests on recorded fixtures,
`packages/buldoz-aws/tests/test_input_diff.py`):

- **summary**: each input vendored → upstream and whether it moves; the
  bundle's root, types and skipped types before → after, or the build error
  (`stale_override`…); newly skipped and no longer skipped types;
- **native types**: the week's changes to the type's CloudFormation schema
  (properties at any depth, only the top of a new subtree; types, enums;
  create-only, read-only, write-only, required, primary identifier; handlers
  and their permissions; tagging; provisionable), and what a re-pin of the
  pinned per-file schema would bring (older differences listed apart,
  collapsed); the botocore changes met through the calls the type's mapping
  makes, by shape (members added or removed, enum values, required members,
  operations gone): an added input member whose name the CloudFormation
  schema has nowhere is marked ★, an "API before CloudFormation" candidate
  (next section); `api_ahead` markers CloudFormation now has;
- **generic types**: new types (provisionable or not), removed types,
  changed types one line each, and the count changed in text only;
- **test region**: native types eu-north-1 lacks, types of the build's
  archive it lacks and the reverse;
- **botocore**, per service the provider calls: operations, waiters and
  paginators added or removed;
- **service reference**, per moved file: actions, resource types, condition
  keys; the authorized actions of the operations the provider calls (the
  derived permissions move); the resources, condition keys and labels of the
  actions it uses;
- **hashicorp/aws**: a new version is reported; re-recording stays by hand
  (`registry/upstream/tfplugin/NOTICE.md`).

The body stays under 60,000 characters (GitHub's limit is 65,536): the
region lists go first, then changed generic types are cut; the full report
and the JSON diff are the run's artifact `input-refresh-report`.

**◆13 defaults** (taken for step 3, each reversible; Antoine to confirm):

- **eu-north-1**: fetched each week for the report, never stored; the build
  stays on the eu-west-1 archive.
- **Archive fetched by digest, no history in git.** `SOURCES.json` pins the
  SHA-256 and the file is gitignored; `inputs.ensure_archive()` (the build,
  the ranking script) fetches it from the release asset
  `upstream-inputs/CloudformationSchema-eu-west-1-<sha256>.zip` of
  buldoz-aws (a pre-release the workflow uploads to before the PR pins the
  digest; never delete an asset: older commits pin it), else from
  upstream's URL (right only until AWS publishes the next archive), and
  refuses any other bytes. The first refresh PR untracks the file
  (`git rm --cached`); commits before it still track it. "Verbatim" holds,
  "vendored in git" goes (m2-cloudcontrol-generic.md amended). Cost: ≈ 3.4 MB
  of release asset per week the archive moves, nothing in clones; a
  first build needs the network once.
- **Report**: PR body only (and the artifact); nothing committed: the tracked
  outputs (`SOURCES.json`, `generated-report.json`, `derived.json`,
  `uv.lock`) already show the move.
- **Merge by hand, always**, by the owner or an agent after review; no
  auto-merge, even when no native type moves.
- **Token**: the workflow's `GITHUB_TOKEN` (`contents: write`,
  `pull-requests: write`, `actions: write`). A PR it opens starts no
  `pull_request` run, so the job runs the cheap checks itself and dispatches
  `ci.yml` on the branch (`workflow_dispatch` is exempt from that rule): its
  run, the full matrix, shows on the PR's head commit. The alternative, a
  token whose PR triggers CI by itself (the buldoz-dev GitHub App's
  installation token from a secret, `contents:write` + `pull_requests:write`
  on buldoz-aws, through `actions/create-github-app-token`), needs a secret
  and is not set up.

CI-minute cost: the refresh job ≈ 3–4 min (sync, download ≈ 25 MB with the
botocore wheel, bundle build twice, offline tests), plus the dispatched CI run
≈ 6 min: ≈ 40 min per month. The ranking's own refresh (`rank_aws_types.py`,
an hour of rate-limited search) stays manual, once per phase.

First run, by hand on 12-19 (`input_diff.py --fetch --bundle`, not applied):
the archive moved (1,808 → 1,811 schemas; bundle 1,698 → 1,704 types,
skipped 110 → 107: `CloudWatch::AnomalyDetector`, `DocDB::DBCluster` and
`MediaLive::Channel` became provisionable), botocore 1.44.23 → 1.45.5, the
service reference and hashicorp/aws unchanged. Native: `IAM::Role` gained
`MaxSigninSessionDuration` upstream (a re-pin brings it); EC2
`CreateSecurityGroup` gained `MaxRules` (★, the first "API before
CloudFormation" candidate); CodeBuild's `ComputeType`/`EnvironmentType` new
values. Generic: 3 new types, 32 changed, 8 in text only; eu-north-1 lacks
329 of the archive's types, among them the native `Budgets::Budget`
(a global type: its API is us-east-1).

## API before CloudFormation

CloudFormation schemas lag the AWS API by days to months (a new member is in
botocore the day the service launches it; the resource provider ships it
later, sometimes never). A native mapping talks to the API, so it can serve
such a field before CloudFormation has it.

**Where** ◆: in the type's **curated overlay** (`registry/aws/curated/AWS/<Service>/<Type>.yaml`),
not in the mapping: the overlay already owns the served schema (and the
mapping only names properties, spec § 2); a second overlay file would split
one type's schema across two places. A property CloudFormation lacks
carries an `api_ahead` marker, the counterpart of `override: {base, reason}`:

```yaml
schema:
  properties:
    FooConfig:                     # not in the CloudFormation schema yet
      type: object
      properties: {Mode: {type: string, enum: [A, B]}}
      api_ahead:
        botocore: "1.44.40"         # first botocore with the member
        shape: ssm.PutParameterRequest.FooConfig
        name_guess: FooConfig       # the name CloudFormation is expected to use
```

Rules:

- **Build** (`buldoz_aws.registry.build`): an `api_ahead` property must be
  absent from the type's schema in the **archive** (the refreshed one, not
  the pinned per-file copy a native type is built from); the type's entry marks it (◆ entry field
  `x-api-ahead` until the entry schema (02/11) has one), and the generic
  tier never sees it: with `api: cloudcontrol` for that type, a program
  setting it is refused (`Invalid`, "served by the native tier only").
- **Naming**: the property takes CloudFormation's naming conventions
  (PascalCase of the botocore member) so it is most likely the name
  CloudFormation picks.
- **Dependencies**: the provider's botocore lower bound (`pyproject.toml`,
  today `>=1.44`) moves to the `api_ahead.botocore` version, or ◆ the
  mapping's calls send the member only when botocore knows it (a load-time
  check, the property refused otherwise).
- **Tests**: the agreement test checks that the `shape` exists in the locked
  botocore model and that the mapping sends and reads it; vectors pin its
  calls; the samples' `update` sets it (Floci, if it accepts the member; else
  a divergence) and the real-AWS run checks it reads back.
- **Retiring**: the weekly refresh reports each `api_ahead` property the
  new archive contains (the pinned per-file schema does not move by
  itself, so the check reads the archive). The build then fails (`api_ahead_landed`, like
  `stale_override`) until someone removes the marker and compares: same name
  and shape → delete the overlay's copy (the upstream one is used, the pinned
  per-file schema re-pinned); another name or shape → ◆ a renamed property
  with a front-end alias for one release (programs using the old name keep
  working, with a warning), then the old name goes.

## Ranking

### Method

`scripts/rank_aws_types.py` (resumable; caches in `docs/plan/aws-coverage/`):

1. **Terraform type names**: the hashicorp/aws docs index
   (`website/docs/r/*.markdown`, git tree API, commit in
   `tf-resource-types.json`): 1,769 resource types.
2. **Pre-filter** (code search allows 10 requests per minute, so not all
   1,769): count `resource "aws_…"` blocks in the community module
   repositories — the 59 terraform-aws-modules repositories and the 143
   cloudposse `terraform-aws-*` ones, shallow clones, counted locally
   (`module-usage.json`): 568 types used. Every one of them is searched, in
   that order, then the hand table's types no module uses (217, popular in
   application code but not in modules: `aws_appconfig_*`, `aws_ses_*`…):
   785 searches. The 986 types never searched are absent from every module
   and from the hand table (niche services: Chime, GameLift, IoT
   analytics…); `search --all` covers them in ~2.5 h more if wanted.
3. **Usage**: GitHub code search
   `"resource \"aws_x\"" language:HCL`, `total_count`, 6.5 s apart (≈ 80
   min), cached with the date (`github-usage.json`). Counts are files on
   default branches of public repositories, approximate (large counts are
   GitHub estimates) and biased towards tutorials and modules; good for an
   order, not for ratios. The match is on the exact token (`aws_vpc` does
   not count `aws_vpc_endpoint`: checked on the text matches).
4. **CloudFormation type**: a hand table for the top ~400 (relation
   `same`, `property` — Terraform splits out what CloudFormation models as
   a property of that type, e.g. `aws_iam_role_policy_attachment` →
   `AWS::IAM::Role` `ManagedPolicyArns` — or `none`: no CloudFormation
   equivalent, e.g. `aws_default_vpc`, `aws_s3_object`), then a service +
   name heuristic checked against the archive (`mapped_by`).
5. **Annotations**: `in_bundle` (the bundle index, or the archive minus the
   report's skipped types), `cc_provisionable` (create, read and delete
   handlers), `cc_update` (an update handler), `floci` (the CloudFormation
   service's botocore endpoint prefix among Floci's running services,
   `floci-services.json`), `native` (one of the mappings), `cost` (cheap,
   slow, costly: rules in the script), `constraint` (ceiling denials,
   account singletons, quotas). `cfn_usage` sums the `same` rows of one
   CloudFormation type.

```
uv run python scripts/rank_aws_types.py types | prefilter | search | csv
```

Requests carry no personal data: public queries through the logged-in `gh`,
whose token never leaves it.

### Results

Run of 2026-12-19 (hashicorp/aws `2e4ba701d503`, 785 types searched,
`ranking.csv`):

- 785 Terraform types → 544 CloudFormation types: 558 rows `same`, 92
  `property`, 135 `none` (Terraform-only: `aws_default_*`, `*_exclusive`,
  objects such as `aws_s3_object`, waits such as
  `aws_acm_certificate_validation`, account settings). Mapped by the hand
  table: 662; by the heuristic: 64; unmapped: 59 (none in the top 300).
- Counts are stable between identical queries (six types re-queried: equal,
  one within 0.3 %), but large ones are GitHub estimates: read the order,
  not the ratios. The legacy code search indexes a subset of public
  repositories, so some types look low (`aws_sqs_queue` 11,744 against
  `aws_ssm_parameter` 16,512).
- In the bundle: every `same` type but 15: the ten above (§ Types not
  served at all today), `S3::StorageLens` (nested primary identifier) and four
  types absent from the eu-west-1 archive (`CUR::ReportDefinition`,
  `ECR::PublicRepository`: us-east-1 only; `KMS::CustomKeyStore`,
  `Route53RecoveryControl::Cluster`). Without an update handler in the top 200 (generic tier
  replaces on every change, the strongest case for native or tfaws): 19,
  among them `EC2::SubnetRouteTableAssociation` (rank 7), `EC2::KeyPair`,
  `Lambda::LayerVersion`, `Logs::LogStream`, `DocDB::DBCluster`.
- Floci emulates the service of 195 of the top 200 non-native types.
- The Terraform-split S3 properties (`aws_s3_bucket_*`) add up to 224,228,
  more than `aws_s3_bucket` itself: the property track matters as much as
  new types for S3.

Columns of `ranking.csv`: `rank`, `tf_type`, `usage`, `module_usage`,
`cfn_type`, `relation` (`same`/`property`/`none`), `mapped_by`
(`hand`/`heuristic`/`-`), `cfn_usage` (sum over the `same` rows),
`in_bundle`, `cc_provisionable`, `cc_update`, `floci`, `native`, `cost`,
`constraint`, `note` (the property, or why there is no equivalent).

## Recorded real-AWS exchanges (planned, Antoine 12-23)

Today the real-AWS run tests live and keeps only pass/fail and logs; the
mapping vectors' AWS answers are written by hand in the scenario files
(`scripts/record_vectors.py` replays them against a stub client). The real
answers are thrown away. This step keeps them.

**Recording.** The provider's client factory (`cloud.py`, `Clients`) gets a
recording mode, `BULDOZ_AWS_RECORD=<dir>`, set by the real-AWS run only. It
hooks botocore's `before-call` / `after-call` events and writes one JSON line
per call: service, operation, the parameters sent, and the parsed answer or
the error code and message, grouped per test (`<dir>/<Service>/<Type>/<test
id>.jsonl`). Concurrent calls keep their order of issue per resource.

**Scrubbing, before anything is written.**

- Every member botocore marks `sensitive` (the model trait: `SecretAccessKey`,
  `SecretString`, passwords) is replaced by `<sensitive>`, in parameters and
  answers; a deny list covers the few secrets the models leave unmarked.
- The account ID becomes `<acct>` everywhere (ARNs keep their shape);
  request IDs, ETags, timestamps and generated suffixes are normalized to
  stable placeholders, so a re-record of an unchanged behaviour gives an
  empty diff.
- A final check refuses the file if any 12-digit number or a known secret
  shape (`AKIA…`/`ASIA…` keys, PEM blocks) survives.

**Storage and review.** Scrubbed exchanges are committed under
`conformance/real-exchanges/<Service>/<Type>/`. The real-AWS build uploads the
directory as an artifact; when it differs from the committed one, a job opens
a pull request "real exchanges <date>" with the diff. Those PRs are the
reference the replay tests trust, so **they merge only on Antoine's go**.

**Uses.**

1. **Offline replay** (`-m offline`, every push): the stub client of
   `vectorkit.py` answers from the recorded exchanges; the test checks that
   the mapping sends the same calls with the same parameters and reaches the
   same outcome. Real AWS shapes, in seconds, without AWS or Floci.
2. **Scenario check:** a hand-written scenario answer for an operation that
   has a recorded one is compared field by field (shape and types, not
   values); a field AWS returns that the scenario lacks, or a type mismatch,
   is reported so the scenario is corrected.
3. **Floci accuracy:** the weekly Floci run replays each recorded call on
   Floci and diffs the answers; a difference is either a mapping tolerance
   (comment in the mapping) or a new entry for `floci-divergences.yaml`.

**Limits.** A replay checks our side (what we send, how we read the answer),
not AWS's behaviour over time: eventual consistency, long creations and
throttling still need live runs. Recordings go stale; each real run
re-records and the diff PR shows what changed.

**Steps** (after build-order step 4, which gives the label-triggered runs):

| # | Step | Repo | Done when |
|---|---|---|---|
| R1 | Recorder + scrubber + scrub check + offline replay harness; recorded first against Floci to prove the format — **built 12-23** (§ R1 as built) | buldoz-aws | replay tests pass on a Floci recording; scrub check refuses planted secrets |
| R2 | Artifact upload and the diff-PR job | buldoz-testinfra (Antoine's go) | a real run produces a PR |
| R3 | First real recording reviewed and merged; replay tests on it | buldoz-aws | merged on Antoine's go |
| R4 | Scenario check and Floci diff report | buldoz-aws | first reports in the weekly run |

### R1 as built (12-23)

**Unit recorded: the provider operation.** A test's engine runs, kit checks
and plain applies all reach AWS through `AwsCloud` operations (`create`,
`read`, `update`, `delete`, `tag`, `untag`, `list`, `poll`,
`read_after_update`…). The recorder (`buldoz_aws/recording.py`) records each
one with its inputs and outcome, and the AWS calls made under it in their
order of issue. The replay does not re-run the test (no engine, no kit): it
runs each recorded operation again, with its recorded inputs, against the
vectors' stub client answering from the recorded calls. **That is how test
inputs are reconstructed**: the `op` line's `input` is exactly what the
engine or the kit handed the provider. Concurrent operations (the engine
reads several objects at once) are kept apart: each AWS call belongs to the
operation running on its thread, and a recorded process reads listed objects
one at a time (`READ_CONCURRENCY = 1`), in the order the replay reads them.

**Who says what is recorded.** `BULDOZ_AWS_RECORD=<dir>` turns recording on
(conformance/aws/conftest.py passes it to every provider the session starts).
Around each test the conftest writes a context file
(`BULDOZ_AWS_RECORD_CONTEXT`, one per xdist worker) naming the test, a spool
key, the account, and the types it records: a matrix test's type and its
needs' types, or those of a `records(type, ...)` marker (`records()` with no
type: nothing; the Floci divergence probes). An operation on another type is
not recorded (an engine rebuild lists every type of the account). Only a
test that passed leaves a file.

**Two stages, no secret on disk.**

1. *Provider process*, as each operation ends: botocore's `sensitive` trait
   (parameters by the input shape, answers by the output shape, through
   structures, lists and maps), the deny list (`SessionToken`,
   `AccessKeyId`, `credentials`, `password`…, a secret sink's `value`), the
   account → `<acct>`, the endpoint → `<endpoint>` (Floci's own
   `http://localhost:4566` too; URL-encoded inside a pid), then the scrub
   check; the operation is written to `<dir>/.spool/<key>/`, or only a
   `.refused` file naming what was found, never the value.
2. *Test process*, after the test passed (`recording.finalize`): the
   operations of every provider process the test started, in order
   (operations that overlapped in time sorted by what they are, so the
   engine's concurrency does not reorder a re-record), with stable
   placeholders, checked again, written to
   `<dir>/<Service>/<Type>/<test>.jsonl`. Any refusal writes nothing and
   fails the test's teardown with the paths found.

**Scrub check** (both stages): a 12-digit number, an `AKIA…`/`ASIA…` key id,
a PEM block, or a ≥24-character base64 value in a member named like a secret
(`secret`, `passw`, `private`, `credential`, `session_token`, `api_key`…).
Run on the placeholder form: a client token's 32 random hex digits may hold
12 digits in a row (the first Floci run refused two kit tests for that).

**Format** (`FORMAT = 1`, one JSON object per line, members in their order:
an IAM policy document's order is what the mapping sends):

- line 1: `{"kind": "header", "format": 1, "source": "floci" | "aws",
  "test": <node id>, "type", "types", "region", "owned_types": <tag index
  mode>, "mappings": {type: sha256 of the mapping as the vectors digest it}}`;
- per operation: `{"kind": "op", "n", "proc": <provider process, 1…>, "op",
  "input", "result" | "error": {"class", "code", "message"}}`, then its calls:
  `{"kind": "call", "n", "service", "operation", "params", "output" |
  "error": {"code", "message", "http_status"} | "sdk_error": <botocore
  exception>}`. Parameters are taken at botocore's first
  `before-parameter-build` handler (before it adds idempotency tokens),
  answers after its `after-call` handlers, without `ResponseMetadata`.
- file name: the node id without its directory, `::` and `[ ]` → `.`, any
  other character outside `[A-Za-z0-9_.-]` → `-`
  (`test_matrix.test_kit.SQS.Queue-lifecycle.jsonl`): no `:` (artifacts).
- values in the vectors' JSON form (`{"$timestamp": ISO}`, `{"$bytes":
  base64}`).

**Placeholders.** `<sensitive>` (a number in a sensitive container: 0),
`<acct>`, `<endpoint>`; instants (`$timestamp`, ISO strings, epoch seconds or
milliseconds under a time-like member name) → `2001-09-09T01:46:40Z` + their
rank in the file, spelled as the original (so `CreatedTimestamp` and the
view's `created_at` stay equal); generated IDs → same-length digits counted
per kind in order of first appearance (UUIDs `00000000-0000-4000-8000-a…`,
IAM unique IDs `AROA000…1`, 32 and 17 hex digits, the tests' run ids
`bdzt00000001` and `-<6|8 hex>` suffixes, 26-character store ids, and the
`buldoz:managed-by` marker's store id whatever its shape); pagination tokens
`page-N`, ETags `etag-N`, request IDs `request-N`. Same raw value, same
placeholder, within a file. A recording session also sets `PYTHONHASHSEED=0`
for the processes it starts: the provider SDK's plain update builds its
`properties` from a set (buldoz-python `plain.py` `_update`), whose order
otherwise changes from one run to the next. A Floci recording never replaces
a real-AWS one (`finalize` refuses).

**Replay** (`conformance/real-exchanges/`, `-m offline`): `test_replay` per
file (same calls, same order, same parameters after the stateless scrub,
same result or error class and code; one `AwsCloud` per recorded process;
fake clock; no engine deadline), `test_file_is_well_formed_and_scrubbed`,
`test_recordings_exist`. A failing replay names the operation and call, and
says when the type's mapping changed since the recording.

**Floci recordings committed** (`source: floci`, step R3 replaces them): the
matrix tests of SQS Queue, IAM Role, S3 Bucket and Logs LogGroup on Floci
2.6.0 (kit, plain and engine; `BULDOZ_MATRIX=full`, one worker): 26 files,
372 operations, 1,887 calls, 1.1 MB; all 26 replay. Recorded twice, each on a
fresh container: the 26 files are byte-identical. Getting there took map
order (sorted), the store id (by its marker), `PYTHONHASHSEED`, and members
kept in their order. What still moves a re-record: two instants in the same
second or not (an update right after a create: `LastModifiedTimestamp`
equal to `CreatedTimestamp` or one rank above), and, with several workers,
account-wide listings showing the other tests' objects (with 6 workers, 11
of 26 files differed for that).

**What the real run (R3) may meet:**

- **12-digit numbers that are not our account**: AWS-owned accounts in
  answers (Lambda layer ARNs, ELB and CloudFront service accounts, a
  service-linked principal) are refused; if they come, add a table of known
  foreign accounts → `<aws-acct-N>` rather than loosen the check.
- **Time-dependent loops**: the fake clock advances only by sleeps, not by
  call latency; a wait that stopped on elapsed time (`_read_settled`'s lag,
  a mapping `wait` timeout, the engine deadline) may replay one read more or
  less. Fix if it shows: record each call's offset and set the clock from it.
- **Account-wide listings** without the tag index (`ListQueues`, `ListRoles`)
  see other tests' objects (4 workers): the replay is unaffected, the
  re-record diff is noisy. The real runs use the tag index (`owned_types:
  aws`) for `by_owner`.
- **Fields Floci leaves out** that AWS returns (IAM `RoleId`,
  `RoleLastUsed`, `MaxSessionDuration`; Logs `logGroupArn`,
  `logGroupClass`, `storedBytes`; SQS `RedriveAllowPolicy`; S3 owner IDs):
  normalized or kept as they are; a new generated-ID shape that is not in
  `_GENERATED` only makes re-records noisy.
- **Cloud Control tokens** (`pending.token`) encode the request token: a
  generic-tier type's recording will need the token decoded before
  normalizing.

**R2 (buldoz-testinfra) will need:** `BULDOZ_AWS_RECORD=<dir>` in the
real-AWS runs (nightly and label runs); the directory (without `.spool/`)
uploaded as an artifact; a job that diffs it against the committed
`conformance/real-exchanges/` (adds and changes only: a test that did not
pass records nothing and must not delete its file; delete only files whose
test no longer exists) and opens the "real exchanges <date>" PR with the
buldoz-ci App, merged on Antoine's go; a recording refusal fails the test's
teardown, so it shows in the run's report (decide whether it turns the
nightly red). No new permission: recording is local to the runner.

## Build order

| # | Step | Repo | Done when |
|---|---|---|---|
| 0 | This plan + ranking | buldoz-aws | merged |
| 1 | **Draft generator** `scripts/draft_type.py` (§ Draft generator) with its tests; back-test: draft SQS Queue, SNS Topic, Logs LogGroup, EC2 Subnet, KMS Key from scratch and diff against the hand mappings (share of lines right, wrong, missing) | buldoz-aws | back-test report in this plan; ◆ batch size confirmed |
| 2 | **CI for scale** (§ CI minutes): sentinel set, `changed` on push to main, weekly full Floci sharded, vectors with xdist, `floci-divergences.yaml`, scenarios as data, coverage check | buldoz-aws | per-push time unchanged with 18 types; the weekly run green |
| 3 | **Weekly input refresh** workflow + `input_diff.py` (§ Tracking AWS) — built 12-19, ◆13 defaults taken | buldoz-aws | first refresh PR opened by the job |
| 4 | **test-infra for Phase A**: runner statements and janitor types for every Phase A service (from the generator's snippets), ◆ ceiling changes decided | buldoz-aws `test-infra/**` (Antoine's go) | deployed, a night green |
| 5 | **Batch A1** (§ Phase A) through the whole pipeline; measure the real-AWS run (time, $, iterations) and correct § Real AWS | buldoz-aws | merged, DoD for each type |
| 6 | **Batch G1** (§ Types not served at all today, group 1): the types with a CloudFormation type that Cloud Control cannot serve, native-only, by usage; the deferred ones once their dependencies are native | buldoz-aws | merged, DoD for each type |
| 7 | **Batches G2 …** (group 2 by usage): real resources CloudFormation does not model, each a registry type of our own (curated entry, no upstream schema) and a mapping | buldoz-aws (+ engine for a type without an upstream schema, if needed) | group 2 native |
| 8 | Batches A2 … A5 | buldoz-aws | 50 types native |
| 9 | `api_ahead` support in the build (marker, `api_ahead_landed`, refusal on the generic tier) — when the first refresh report shows a member worth it | buldoz-aws | one property served ahead |
| 10 | Phase B: refresh the ranking, batches B1 … B15, ◆ budget review | buldoz-aws | ~200 types native |

Order (Antoine, 12-22): types with no tier first — G1, then G2 … — then the
generic → native promotions (A2 … A5, Phase B). Group 3 (§ Types not served
at all today) is not a batch.

## Decided (Antoine, 12-19)

- **◆2 Ceiling: allow under conditions.** A bootstrap change Antoine applies
  as root: `s3:PutBucketPolicy` only on `bdzt*` test buckets, IAM users only
  under path `/buldoz-test/`. Secret values stay blocked (`SecretString`
  remains Floci + vectors only).
- **◆3 Real-AWS runs start from a PR label.** A label on a buldoz-aws PR
  starts the batch build on the PR's commit (test-infra change, reviewed by
  Antoine); no laptop session needed.
- **◆5 Quotas and assets:** VPC quota to 20 before A1; a delegated test
  subdomain (e.g. `aws-test.buldoz.dev`) for ACM DNS validation in A4.
- **◆6 RDS/EKS:** their `replace` stage is skipped on real AWS (45-min build
  cap) and tested on Floci only.
- **◆1 Per-resource fallback.** When a program sets a property the native
  mapping doesn't serve, that resource goes through the Cloud Control tier,
  and the plan says why; the property-fill track shrinks the gap. (Cloud
  Control serves the whole CloudFormation schema because AWS's handler
  translates each property to API calls; a native mapping only serves the
  properties we mapped.)
- **Native means full Cloud Control parity per type** (Antoine, 12-19;
  settles ◆9 for properties). A native type's definition of done is every
  property of its CloudFormation schema served (S3 Bucket: versioning,
  public access block, encryption, lifecycle, replication, inventory, …),
  not the whole service: other types of the same service follow the usage
  ranking. A type may ship native before parity only with the ◆1 fallback
  and a parity test that lists the unserved properties; S3 Bucket's 19 and
  Lambda Function's 20 head the property track.
- **Slow or paid types: Floci decides** (Antoine, 12-19). The generic tier
  can't be tested on Floci (its Cloud Control has no `UpdateResource` and
  lists ~9 types), so a slow or paid type left on Cloud Control can only be
  tested on real AWS, which is the expensive part. Native plus Floci runs the
  whole matrix instantly and free.
  - **Floci emulates the service** (RDS, EKS, CloudFront, ACM, ECS, EC2 NAT,
    Auto Scaling: all yes in `floci-services.json`): **native**, full parity,
    Floci matrix on every batch; real AWS only a smoke run (monthly for
    costly types, weekly for slow ones) for what Floci doesn't model: real
    waits and state transitions (`creating` → `available`), defaults,
    eventual consistency.
  - **Floci lacks it**: **Cloud Control only**, no per-type real-AWS matrix,
    one monthly smoke on 2–3 representative types (~$1) for the generic tier's
    long operations; normalization overlays as users hit quirks.
  - Many-per-stack types (EC2 Instance, ELBv2 TargetGroup, AutoScalingGroup)
    are native for bulk reads either way.
  Cost: native for big types (RDS DBInstance has ~60 properties) is mapping
  work under the parity rule; the draft generator takes most of it.

- **Types with no tier first** (Antoine, 12-22; settles ◆12). The 153
  Terraform types no tier serves (2.8 % of the usage) come before the
  generic → native promotions: group 1 (a CloudFormation type Cloud Control
  cannot serve) is batch G1, group 2 (real resources CloudFormation does not
  model) batches G2 … by usage; group 3 (objects, waits, `aws_default_*`…) is
  not a native batch (§ Types not served at all today, § Build order).

## Open decisions (◆)

Grouped; each is marked where it is discussed.

1. **Promotion and the served subset**: per-object tier fallback for
   unserved properties (proposal), full schema only, or accepted narrowing
   (§ Definition of done).
2. **Ceiling conflicts** (root): allow `s3:PutBucketPolicy` on `bdzt*`
   buckets and IAM users under `/buldoz-test/`, or keep `S3::BucketPolicy`,
   `IAM::User`/`AccessKey`/`UserPolicy`/`UserToGroupAddition` and
   `Secret.SecretString` Floci + vectors only, marked `real-aws: untested`
   (A6, § Permissions).
3. **Who starts a batch's real-AWS run** before merge: Antoine from the
   console with `PROVIDER_REF` (proposal for Phase A), merge on Floci with an
   `experimental` flag, or a label-triggered batch project (§ Sharding).
4. **One test-infra PR per phase** rather than per batch; runner policy
   split by service family (§ Permissions).
5. **Quotas and test assets**: VPC quota to 20 before A1; a test domain (or
   delegated subdomain) for ACM validation in A4.
6. **Long costly types vs the 45-min build cap** (RDS, EKS): lift the cap,
   or skip `replace` for them on real AWS (A5).
7. **Real-AWS cadence after promotion**: nightly changed + smoke, weekly
   full, costly/slow weekly only; budget 20 → 40 USD at Phase B
   (§ Recurring cost).
8. **CI shape** (§ CI minutes): built as proposed (sentinel set, `changed`
   on pushes to main, smoke dropped, weekly full Floci in 4 shards) but the
   nightly rotation; open: engine bumps, settle on Floci.
9. **Cloud Control parity** as part of the definition of done.
10. ~~**Sources for drafting**~~: decided 12-22 (Antoine): the Terraform AWS
    provider (MPL-2.0) may be read as documentation, and its schema facts
    (attribute names, types, nesting) may ship in Apache-2.0 files such as
    the Terraform map of buldoz `docs/plan/tf-convert.md`; its descriptions
    and code are never copied. CloudFormation handlers (Apache-2.0) as today.
11. ~~**Generator share and batch size**~~: settled 12-19 by the back-test
    (§ Back-test (12-19)): ten per batch for single-API types, a multi-API
    type counts as two.
12. ~~**Types unserved today count double**~~: decided 12-22 (Antoine): the
    types with no tier go first, batch G1 then G2 … (§ Types not served at
    all today, § Build order).
13. **Weekly refresh**: also the eu-north-1 archive; archive history in git
    (≈ 170 MB/year) or fetched by digest; report committed or PR body only; merged by hand or auto-merged when no native type moves; the
    token that opens the PR (App installation vs fine-grained token).
    Defaults taken in step 3, to confirm (§ Tracking AWS): eu-north-1 for
    the report only; fetched by digest (release asset), not in git; PR body
    only; merged by hand; `GITHUB_TOKEN` plus a dispatched `ci.yml`.
14. **API before CloudFormation**: the marker in the curated overlay
    (proposal) vs a separate overlay file; entry field name until 02/11 has
    one; botocore lower bound vs load-time check; renamed property with a
    one-release alias when CloudFormation picks another name.
15. ~~**`FSx::FileSystem`**~~: decided 12-23 (Antoine): **native, tested on
    real AWS only**, on the weekly costly/slow cadence (◆7). Smallest FSx for
    Lustre (scratch SSD, 1.2 TiB) is $0.146/GB-month billed per second in
    eu-north-1, ≈ $0.24/h, so a run (create, update, delete, ~20–30 min) costs
    ≈ $0.10–0.15; creation takes ~6–10 min. A janitor deletes leftover
    `bdzt*` file systems. Lands in a later batch (needs runner statements).
