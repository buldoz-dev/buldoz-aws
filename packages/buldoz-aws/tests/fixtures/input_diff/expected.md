## AWS input refresh

| Input | Vendored | Upstream | Moves |
|---|---|---|---|
| CloudFormation archive (eu-west-1) | `5bf00c95fc3b` 6 schemas | `1c15a2466449` 6 schemas, Sat, 19 Dec 2026 12:27:38 GMT | **yes** |
| Service Authorization Reference | | 1 file(s) moved | **yes**: `sqs` |
| botocore | 1.44.23 | 1.45.5 | **yes** |
| hashicorp/aws (tfaws recording) | 6.75.0 | 6.76.0 | **yes**: re-record by hand (registry/upstream/tfplugin/NOTICE.md) |

### Native types

#### `AWS::CodeBuild::Project`

- API enum `ComputeType` + `BUILD_MICROVM_BASE_1GB`, `BUILD_MICROVM_BASE_2GB`, `BUILD_MICROVM_BASE_4GB`, `BUILD_MICROVM_BASE_512MB`, `BUILD_MICROVM_BASE_8GB`: CreateProject
- API enum `EnvironmentType` + `ARM_LAMBDA_MICROVM`: CreateProject

#### `AWS::EC2::SecurityGroup`

- API + `CreateSecurityGroupRequest.MaxRules` (integer) ★: sent by CreateSecurityGroup
- API + `CreateSecurityGroupResult.MaxRules` (integer): read from CreateSecurityGroup
- API + `SecurityGroup.MaxRules` (integer): read from DescribeSecurityGroups
- API + `SecurityGroup.MaxRulesUpdate` (structure): read from DescribeSecurityGroups

#### `AWS::IAM::Role`

- CloudFormation schema, moved this week:
  - properties + `MaxSigninSessionDuration`
  - (the per-file schema stays pinned: a re-pin brings this)
- `api_ahead` now in CloudFormation (retire the marker): `MaxSigninSessionDuration`

★ API before CloudFormation candidate: a member the mapping could send that the type's CloudFormation schema has no property for (§ API before CloudFormation).

### Generic types (Cloud Control tier)

- new types, provisionable (1): `AWS::IAM::WorkloadIdentityProvider`
- **removed types** (1): `AWS::RoboMaker::Fleet`
- changed types: 1; descriptions or other text only: 1

<details><summary>Changed generic types</summary>

- `AWS::CloudWatch::AnomalyDetector`: +AnomalyDetectorId, +Configuration.AdaptationSpeed, +Configuration.OutlierFilteringStrength; −Id; read-only + `AnomalyDetectorId`; − `Id`; write-only + `MetricMathAnomalyDetector.MetricDataQueries.*.Label`; primary identifier + `AnomalyDetectorId`; − `Id`; handlers +create +delete +list +read +update; tagging; now provisionable

</details>

### Test region eu-north-1

Archive `30e3ed471ad9`, 5 schemas (fetched for this report, not stored).
- types of the eu-west-1 archive absent there: 1; only there: 0

<details><summary>List</summary>

- absent from eu-north-1: `AWS::IAM::WorkloadIdentityProvider`

</details>

### Service Authorization Reference

- `sqs`: actions + `ExampleNewAction`
  - `sqs:GetQueueAttributes` authorizes + `kms:Decrypt` (the derived permissions move)
  - `sqs:CreateQueue` (used): condition_keys + `sqs:QueueType`
