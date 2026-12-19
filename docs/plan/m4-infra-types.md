# M4 — AWS types for the test infrastructure

The nightly real-AWS run (buldoz-testinfra `aws/`, the test account's region, standalone account) is a
Buldoz program: a CodeBuild project started by an EventBridge Scheduler
schedule, its IAM role and managed policy, a log group, a Secrets Manager
secret holding the GitHub App key, and a cost budget. This slice adds the six
types it needs that the M2 slice lacks. Same pattern as
[m2-aws.md](m2-aws.md): vendored CloudFormation schema → curated overlay →
driver in `buldoz_aws.types` → bundle rebuilt → conformance on Floci.

Floci 2.6.0 was probed for every call below (create, read, update, tag, list,
delete); all six services answer.

## Types

| Type | Program class | Identity | Ownership |
|---|---|---|---|
| `AWS::IAM::ManagedPolicy` | `aws.iam.ManagedPolicy` | `PolicyArn`, derived, global; natural key `ManagedPolicyName` | `tags` (◆ 1) |
| `AWS::Logs::LogGroup` | `aws.logs.LogGroup` | `LogGroupName`, derived | `tags` |
| `AWS::CodeBuild::Project` | `aws.codebuild.Project` | `Name`, derived | `tags` (tag calls through `UpdateProject`) |
| `AWS::Scheduler::Schedule` | `aws.scheduler.Schedule` | `Name`, derived | `natural_key` (◆ 2) |
| `AWS::SecretsManager::Secret` | `aws.secretsmanager.Secret` | `Id` (ARN), provider-assigned; natural key `Name` | `tags` |
| `AWS::Budgets::Budget` | `aws.budgets.Budget` | `Id` = budget name, derived, global (us-east-1 API) | `tags` on `ResourceTags` |

Each overlay serves a reviewed subset of the CloudFormation properties
(`additionalProperties: false`); the rest are refused at synth, as in M2.

### AWS::IAM::ManagedPolicy

Subset: `ManagedPolicyName` (autonamed), `Path`, `Description`,
`PolicyDocument` (`iam_policy@1`), `Roles` (attachments, `set@1`), `Tags`.
Create-only as CloudFormation: name, path, description. A document change
creates a new default version (`CreatePolicyVersion`), deleting the oldest
non-default one first when the five-version quota is reached. `Roles` attaches
and detaches; it carries a `consistency` hint after `AWS::IAM::Role`
(`NotFound` retried for a minute: a role created in the same run may not be
visible to IAM yet). Delete detaches every role, deletes the non-default
versions, then the policy. `Users` and `Groups` are not served.

### AWS::Logs::LogGroup

Subset: `LogGroupName`, `RetentionInDays` (unset = never expire), `Tags`.
Retention changes through `PutRetentionPolicy` / `DeleteRetentionPolicy`; tags
through `TagResource` / `UntagResource` on the log-group ARN. Not served:
`KmsKeyId`, `LogGroupClass`, data-protection and resource policies.

### AWS::CodeBuild::Project

Subset: `Name`, `Description`, `ServiceRole`, `TimeoutInMinutes` (default 60),
`QueuedTimeoutInMinutes` (default 480), `Source` (`Type`, `Location`,
`BuildSpec`, `GitCloneDepth`), `SourceVersion`, `Artifacts` (`Type`),
`Environment` (`Type`, `Image`, `ComputeType`, `EnvironmentVariables`,
`PrivilegedMode`), `LogsConfig.CloudWatchLogs` (`Status`, `GroupName`,
`StreamName`), `Tags`. The driver converts CloudFormation names to the API's
camelCase and back. Every update is one `UpdateProject`. CodeBuild has no
separate tag call for projects: `tag`/`untag` read the project's tags and
write the merged list with `UpdateProject(tags=…)` (`tag_api: separate` from
the engine's point of view). Environment variables of type `PLAINTEXT` are
read back without `Type` (the API's default), so programs omit it.

### AWS::Scheduler::Schedule

Subset: `Name`, `Description`, `ScheduleExpression`,
`ScheduleExpressionTimezone`, `State` (default `ENABLED`),
`FlexibleTimeWindow`, `Target` (`Arn`, `RoleArn`, `Input`, `RetryPolicy`).
`UpdateSchedule` replaces the whole definition: the driver merges the patch
into the current schedule and sends everything.

### AWS::SecretsManager::Secret

Subset: `Name` (autonamed), `Description`, `KmsKeyId`, `Tags`. **The secret
value is not managed**: `SecretString` and `GenerateSecretString` are left out
of the schema, so a program cannot put a value in the IR, the plan or the
state. The container is created empty; the value is written out of band
(`aws secretsmanager put-secret-value`) and read by whoever needs it at run
time. A secret scheduled for deletion reads as `NotFound`.

### AWS::Budgets::Budget

Subset: `Budget` (`BudgetName` required, `BudgetLimit`, `TimeUnit`,
`BudgetType`), `NotificationsWithSubscribers` (create-only, as
CloudFormation), `ResourceTags`. The Budgets API is global and answers in
us-east-1 only, like IAM. `Amount` is read back as a number (the API answers
a string such as `"20.0"`). The natural key is `Budget.BudgetName`; the
engine keys on the top-level property, so the driver matches by name inside
`Budget`.

## Provider changes outside the drivers

- `Clients.get`: `budgets` joins `iam` on us-east-1.
- Tags are read from the type's own tag property (`ResourceTags` for
  budgets), not always `Tags`, for `by_owner`, `inventory` and
  `unowned_since`.
- `_changes` refuses an update only when a create-only *path* changed
  (`/Budget/BudgetName`), not every change of its top-level property.
- `by_natural_key` asks the driver whether an object matches a key
  (`Driver.matches`), so a nested natural key works.
- Error codes: `ResourceExistsException` (Secrets Manager) and
  `DuplicateRecordException` (Budgets) are `AlreadyExists`; the scheduler's
  `ConflictException` on create is mapped to `AlreadyExists` by its driver.

## Proposals (◆)

1. **ManagedPolicy carries ownership tags** although its CloudFormation schema
   says `taggable: false`: IAM has `TagPolicy`/`UntagPolicy` and tags on
   `CreatePolicy`. With tags it rebuilds from markers like the other IAM type.
2. **Schedule ownership is `natural_key`**: schedules have no tags (only
   schedule groups do). The stack owns a schedule by its name; `state rebuild`
   finds it only with the program (by name), and a schedule of that name made
   by hand is adopted silently by a create that fails `AlreadyExists` and
   then identifies it. The `marker` strategy (in `Description`) is the
   alternative, but marker types are not rebuilt yet.
3. **Schedules live in the `default` group only**: `GroupName` is not served,
   so the identity is the name alone.
4. **Deleting a secret is immediate** (`ForceDeleteWithoutRecovery`), as
   CloudFormation does on stack deletion: the name can be created again at
   once. A recovery window would block a re-create of the same name for 7–30
   days.
5. **ManagedPolicy serves `Roles` only** (not `Users`/`Groups`): the test
   infrastructure attaches to roles, and the M2 `Role` type has no
   `ManagedPolicyArns` yet.

## Tests

- The per-type matrix (`conformance/aws/test_matrix.py`; samples in
  `conformance/aws/samples/AWS/`, which replaced `test_infra_types.py` and its
  `infra.py` program): per type create → empty plan → update → back →
  replace → drift reverted (retention, timeout, schedule state, budget limit,
  a removed ownership marker) → rebuild after losing the store (tagged types
  by their markers, the schedule by its name) → destroy.
  The schedule's drift runs with `refresh: full`: it has no owner list
  (no tags), so under `auto` a fresh cached row is served instead of a read
  (09 § Freshness) and its drift shows only once the row is stale.
- Contract kit: unchanged sample roles; the tfplugin6 type list grows to 13.
  `tf_name` now lowercases the service whole, as Terraform names it
  (`aws_codebuild_project`, `aws_secretsmanager_secret`; the M2 names do not
  change).

No engine gap was found: nothing in `buldoz` changes for this slice.
