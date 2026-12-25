# M2, Lambda as native mappings

Status: **done on Floci**, branch `m2/lambda-mapping`. Builds on
[m2-native-mapping.md](m2-native-mapping.md) (the mapping format and its
interpreter); Cloud Control stays the fallback for every Lambda type not
listed here. Choices marked ◆ are proposals, open for review.

Salvaged from an earlier attempt on a pre-mapping base (hand-written
drivers): the Floci findings, the fault proxy's REST-JSON support, the
Lambda `ResourceConflictException` rule, the consistency-pair test. The
drivers themselves are now mappings.

## Scope

| Type | How | Ownership |
|---|---|---|
| `AWS::Lambda::Function` | mapping (93 lines), no hook | `tags` (tags on create; `TagResource`/`UntagResource`/`ListTags`), idempotency `natural_key` |
| `AWS::Lambda::Permission` | mapping (36 lines), no hook | `natural_key` (tagless), see § Ownership |
| `AWS::Lambda::EventSourceMapping` | mapping (67 lines), no hook | `tags` (tags on create), provider-assigned UUID |
| `AWS::IAM::RolePolicy` | **not added**: `AWS::IAM::ManagedPolicy` (already mapped) attached through its `Roles` gives a function its logs and queue permissions | — |

Function subset: zip packages from inline source (`Code.ZipFile`) or an S3
object (`Code.S3Bucket`/`S3Key`/`S3ObjectVersion`), `Role`, `Runtime`,
`Handler`, `MemorySize`, `Timeout`, `Description`, `Environment`, `VpcConfig`
(12-18, DX audit A4; subnets and groups compared as sets),
`Architectures`, `ReservedConcurrentExecutions`, `Tags`; `Arn` (derived, known
at plan) and `CodeSha256` (read-only, not a CloudFormation attribute) back.
Not served yet: container images (`PackageType: Image`, `Code.ImageUri`),
layers, file systems, SnapStart, dead-letter/tracing/logging config,
versions and aliases.

Event source mapping subset: `FunctionName`, `EventSourceArn`, `BatchSize`,
`Enabled`, `MaximumBatchingWindowInSeconds`, `FunctionResponseTypes`,
`StartingPosition`, `Tags`. Not served: filters, destinations, Kafka/MQ/
DocumentDB sources, scaling, metrics.

Sources: the CloudFormation schemas are pinned verbatim from the vendored
archive (`registry/upstream/cloudformation/SOURCES.json`). Nothing was drafted
from a CloudFormation handler: there is no open-source Lambda handler
repository (no `aws-cloudformation-resource-providers-lambda` under
`aws-cloudformation`, checked 12-17; `mappings/SOURCES.md`). The mappings come
from the botocore model, the Lambda API reference and Floci probes.

## Floci 2.6.0 (probed 12-17)

| Area | Floci | Real AWS | Consequence |
|---|---|---|---|
| `CreateFunction` with a role that does not exist | accepted | `InvalidParameterValueException` "The role defined for the function cannot be assumed by Lambda", also for a role created seconds before | the fault proxy injects it (§ IAM consistency) |
| Function `State` / `LastUpdateStatus` | `Active` / `Successful` at once | `Pending` → `Active`, `InProgress` → `Successful`; a change during `InProgress` → `ResourceConflictException` | the waits run on Floci with one poll; the polling itself is covered by Stubber tests |
| `GetFunction` | `Configuration`, `Code`, `Concurrency`; **no `Tags`** | `Tags` too | tags read with `ListTags` |
| duplicate `CreateFunction` | `ResourceConflictException` "Function already exist" | "Function already exists" | both reclassified `AlreadyExists` (§ Errors) |
| `UpdateFunctionConfiguration` with `Environment.Variables: {}` / `Description: ""` | no `Environment` / `""` back | same | read as unset |
| `AddPermission` / `GetPolicy` / `RemovePermission` | ✅ conditions as AWS writes them (`ArnLike AWS:SourceArn`, `StringEquals AWS:SourceAccount`, `lambda:FunctionUrlAuthType`; read with `get_ci`: key names are case-insensitive); account principals as `arn:aws:iam::<id>:root`; no policy → `ResourceNotFoundException` | same | `iam_principal@1` on `Principal` |
| `Put`/`Get`/`DeleteFunctionConcurrency` | ✅ | same (an account with a low concurrency quota refuses to reserve) | the real-AWS run does not reserve (§ Real AWS) |
| event source mappings (SQS) | ✅ with tags, `Enabled`/`Disabled` at once, deleted at once; no check of the role's SQS permissions | `Creating`/`Updating`/`Enabling`/`Disabling`/`Deleting`; the role must reach the queue | waits; consistency pair (§ IAM consistency) |
| `GetEventSourceMapping` with something that is not a UUID | never sent: botocore refuses it (`ParamValidationError`) | same | per-call `errors: {ParamValidationError: NotFound}` (the kit asks for a made-up identifier) |

## Format additions (format 1, additive)

The plan of the mapping format (m2-native-mapping.md § Waits) proposed a
`wait` construct for format 1.1; Lambda needs it, so it is in, additive and
still `format: 1` (§ Versioning there):

```yaml
call:
  op: UpdateFunctionConfiguration
  params: {…}
  retry: {classes: [OperationInProgress], attempts: 8, delay: 1}
  wait:
    call: {op: GetFunctionConfiguration, params: {FunctionName: $id.FunctionName}}
    until: "$poll && poll.LastUpdateStatus != 'InProgress'"
    fail_if: "$poll.LastUpdateStatus == 'Failed'"
    code: $poll.LastUpdateStatusReasonCode
    message: $poll.LastUpdateStatusReason
```

After the call succeeds, `call` is polled (first poll at once, then `delay`
doubling up to `max_delay`, defaults 1 s / 5 s) with `out` (and the call's
`as`) bound to the call's result and `poll` to the poll's (`null` on
NotFound: "until gone" is `until: $!poll`). `fail_if` raises `fail_class`
(default `Invalid`) with `code`/`message`; no `until` within `timeout`
(default 300 s) raises `OperationInProgress`/`WaitTimeout` — retryable, the
engine tries the operation again. ~30 lines in `driver.py`, 15 in the schema.

Two JMESPath functions: `inline_zip(runtime, source)` (CloudFormation's
inline packaging: `index.py` for Python runtimes, `index.js` otherwise, in a
deterministic zip: stored, fixed timestamp and mode, so the same source always
gives the same `CodeSha256`) and `sha256_base64(bytes)` (Lambda's
`CodeSha256`).

No hook was needed.

## Design

**Function.**
- Create: `CreateFunction` with the tags, then wait while `State` is
  `Pending` (`Failed` → `Invalid` with Lambda's reason code, ◆ after
  deleting the failed function: engine 05 § apply, definite errors; any
  create whose `wait` hits `fail_if` rolls back the same way). Reserved
  concurrency is an `after_create` entry (`PutFunctionConcurrency`).
- Update: configuration and code are separate calls, in that order, each
  retried on `ResourceConflictException` (`OperationInProgress`: a change
  made out of band still settling) and waited for (`LastUpdateStatus`).
  Cleared values: `Description` `""`, `Environment` `{Variables: {}}`.
  `MemorySize`, `Timeout`, `Architectures` fall back to their registry
  defaults (128, 3, `[x86_64]`).
- `Code` is write-only: never read back, so every update patch carries it.
  Inline code is deployed only when `sha256_base64(inline_zip(…))` differs
  from the observed `CodeSha256` (or the architecture changes:
  `UpdateFunctionCode` carries `Architectures`); S3 code is deployed with
  every update of the function, since nothing tells which object runs
  (harmless, same code; ◆ below).
- Reserved concurrency is the remove-needs-delete example: removed from the
  program → `DeleteFunctionConcurrency` (the entry's `unset`); `0` is a value
  (throttle everything), not "unset".
- Read: `GetFunction` (configuration + concurrency) and `ListTags`. Empty
  description and environment without variables read as absent; `CodeSha256`
  is computed by Lambda and read-only.

**Permission.** `AddPermission` with `StatementId` = `Id`; read is the
statement whose `Sid` is `Id` in `GetPolicy` (`items` + `match`), the
conditions mapped back to `SourceArn`, `SourceAccount`, `PrincipalOrgID`,
`FunctionUrlAuthType`, `EventSourceToken`; `FunctionName` is echoed from the
identifier (name or ARN, as given). Every property is create-only (no
update API): any change replaces the statement. Unlike CloudFormation, `Id`
is an input, autonamed when absent like a resource name (`[A-Za-z0-9_.-]`,
up to 100), so the identity is known at plan.

**Event source mapping.** Create/update wait while the state is
`Creating`/`Updating`/`Enabling`/`Disabling`; delete waits until the
mapping is gone (a new mapping for the same queue and function is refused
while the old one is `Deleting`); `Deleting` reads as gone. `Enabled` is read
from the state (◆ review of 12-17: only `Enabled`/`Enabling` → true and
`Disabled`/`Disabling` → false; `Creating`/`Updating` say neither and leave
it out, instead of a false drift on an enabled mapping); `FunctionName` comes back as the function's ARN
(`arn_or_name@1` with the Lambda ARN template compares it with a name);
`BatchSize` and `MaximumBatchingWindowInSeconds` depend on the source
(`provider_computed`).

## Ownership

- Function and event source mapping: `tags`, ownership markers in their tags.
- **Permission: `natural_key`**, not `parent_exclusive` under the function.
  A function's resource policy is shared by nature: another stack's
  EventBridge rule, an API Gateway integration or an S3 notification adds its
  own statement to grant itself invoke. As an exclusive collection of the
  function, all of those would be deleted as drift. The statement is found
  again by its natural key (function + statement id) through the program's IR
  (rebuild: 03 § Rebuild, IR-only lookup), and a statement id already taken
  is `AlreadyExists`, never adopted (tagless: never proven ours). Format 1
  has no `children` construct either (m2-native-mapping.md § Not ported).
- RolePolicy not added (§ Scope). Should it come, `parent_exclusive` under
  the role is the natural choice there (an inline policy belongs to one
  role), with a `children` construct or a hook to list them.

## Errors

- `ResourceConflictException` means both "already exists" (duplicate
  `CreateFunction`, statement id taken in `AddPermission`, duplicate mapping)
  and "an update is in progress": errors.py tells them apart by the message
  (`already exist`) — `AlreadyExists` vs `OperationInProgress`.
- `InvalidParameterValueException` → `Invalid` (errors.py's `^Invalid` rule).

## IAM consistency

On real AWS a function created right after its role fails with
`InvalidParameterValueException` (class `Invalid`). The engine's consistency
pair (11, EN-32) retries it while the referenced role was created in this
run: the Function entry declares `/Role: consistency {after:
aws:AWS::IAM::Role, retry: [Invalid], for: PT2M}`. Floci does not reproduce
it: the fault proxy (now REST-JSON aware: Lambda's operations from method +
path, JSON error bodies) injects it twice right after the role → retried; with
a role from an earlier run → reported at once, the next run creates the
function. The event source mapping declares the same pair on `/FunctionName`
after the function (the role may not reach the queue yet: "The provided
execution role does not have permissions to call ReceiveMessage on SQS").

## Real AWS

The Lambda tests are written for both targets (names under `bdzt`, roles
under `/buldoz-test/` with the ceiling as boundary, no reserved concurrency
on real AWS: new accounts keep too little unreserved concurrency; samples in `conformance/aws/samples/AWS/Lambda/`) and run on
real AWS since 12-18 (the fault-proxy pair stays Floci only). The nightly
runner's policy (buldoz-testinfra aws/policies.py, `runner_infra_policy`) grants:
`LambdaRead` (list/get every function and mapping of the region: a list
reads them all), `FunctionsUnderTest` (create, update configuration and code,
concurrency, tags, delete, `RemovePermission` on
`arn:aws:lambda:<region>:<account>:function:*bdzt*`),
`FunctionPermissionsForServices` (`AddPermission` on those functions for a
service principal only: a permission naming an account would share the
function), `MappingsUnderTest` (create/update/delete a mapping whose
`lambda:FunctionArn` is such a function: a mapping's ARN carries no name)
and `MappingTags`, plus `lambda.amazonaws.com` in `PASSED_TO` for
`iam:PassRole`. The janitor removes `LambdaFunction` and
`LambdaEventSourceMapping` (aws-nuke; a mapping in scope by its
`FunctionArn`).

## Engine gaps (for the engine's fake provider, not fixed here)

1. **A tagless type without a list API stays cached when its parent comes
   back.** A permission has `observe.bulk: false`, so `auto` refresh reads it
   only past `max_age` (09, 10 min). When the function is deleted out of band
   (its policy with it) the next plan recreates the function but not the
   permission, whose cached observation still says "present"; it comes back
   only after `max_age` or with `--refresh full`. Fake behaviour to add: a
   `fake:Parent` delete removes its non-bulk children; engine test: a plan
   that recreates (or replaces) a resource re-reads the non-bulk resources
   that reference it. (test_lambda.py: drift and recreate tests run with
   `refresh="full"`.)
2. **Plain mode drops a configured provider-computed attribute.**
   `PlanResourceChange` marks every `provider_computed` attribute unknown at
   create, even when the configuration sets it, and `ApplyResourceChange`
   sends only the known planned values: an event source mapping created with
   `BatchSize: 5` gets the source's default (10). Terraform semantics:
   Optional+Computed set in configuration is known at plan. Fake behaviour:
   a `provider_computed` attribute of a fake type set in config; kit check:
   the created state carries it. (The kit sample avoids `BatchSize`.)
3. **Write-only properties are in every update patch.** The extension sends
   the full desired state and `AwsCloud._changes` compares it with the
   observed one, where a write-only property never is: every update of a
   function carries `Code`. The mapping skips unchanged inline code by hash,
   but S3 code is redeployed on any change (a tag included). The extension
   has `prior.applied`: it could drop write-only values equal to what was
   applied before calling the driver. Fake behaviour: a write-only property
   whose "send" is observable (a counter); engine test: an update of another
   property does not resend it.

## ◆ Proposals

1. ◆ **Assets (code from local files).** The IR and the Python front-end have
   no asset concept, so `Code` is inline source (≤ 4 KB, CloudFormation's
   limit) or an S3 object the program names. Proposal: an asset value in the
   IR (`{"$t": "asset", "path": "src/", "kind": "zip"}`) the front-end
   records with the **content hash computed at plan** (deterministic zip of
   the directory: sorted entries, fixed timestamps and modes — `inline_zip`'s
   rules), uploaded before apply to a stack-scoped bucket under a
   hash-addressed key (`assets/<sha256>.zip`; upload skipped when the key
   exists), and resolved to `{S3Bucket, S3Key}`. A content change changes the
   key, so the plan shows a real diff, and the provider can compare
   `base64(sha256(zip))` with the observed `CodeSha256` instead of
   redeploying S3 code on every update. Open: the bucket's ownership (one per
   stack or per store), garbage collection of old keys, where the zip is built
   (front-end vs engine).
2. ◆ **Code drift.** With a plan-time hash (inline today, assets above) the
   desired `CodeSha256` is known: the registry could carry it as a derived
   property compared with the observed one, so code changed out of band is
   drift like any other (today: invisible, `Code` is write-only).
3. ◆ **`wait` as a format-1 key**, not 1.1 (above): additive, refused by an
   older interpreter at load (closed schema), as § Versioning proposes for
   additive constructs.
4. ◆ **Permission `Id` as an input** (autonamed) instead of CloudFormation's
   read-only generated id: the identity is known at plan and a lost create
   response is found again by reading it.
5. ✅ **Real-AWS enablement**: the runner policy additions above, and the
   janitor's Lambda types (12-18).

## Tests

| Test | What |
|---|---|
| `tests/test_native_mapping.py` (Stubber) | `inline_zip` determinism and file name per runtime, `sha256_base64`; function create waits `Pending` → `Active` then reserves concurrency (0 is a value); `Failed` → `Invalid` with Lambda's reason; a wait that never settles → `OperationInProgress`/`WaitTimeout`; update: configuration then wait, unchanged inline code skipped, changed inline / any S3 / architecture change deploy code; conflict retried, failed update reported; removed concurrency → `DeleteFunctionConcurrency`; read (empty values unset, concurrency, tags); conflict messages; permission read from the policy (service, account root ARN, URL auth type), missing statement / no policy → NotFound, identity at plan; mapping waits while moving, delete waits until gone, `Deleting` and a malformed id read as gone; bad waits refused at load |
| `tests/test_aws_errors.py` | the `ResourceConflictException` message rule (Floci's and AWS's wording, statement id) |
| `buldoz-faultproxy` tests | Lambda REST-JSON operations named from method + path; JSON error bodies |
| `conformance/aws/test_lambda.py` (Floci; real AWS once granted) | contract kit, extension and plain (msgpack): event source mapping as `tagged`, function as `derived`, the function's write-only `Code` as the plain `secrets` check, the permission's identity at plan; engine lifecycle create (role → policy → queue → function → permission → mapping) → empty plan → update (memory, environment, code, reserved concurrency, batch size) → empty plan → back (concurrency removed, code back) → destroy; drift reverted (configuration, batch size, removed permission recreated); deleted function recreated; rebuild after losing the store; the consistency pair with the injected "role cannot be assumed" (retried after a new role, not after an old one) |

## Results

| Type | Mapping | Overlay | Hooks |
|---|---|---|---|
| `AWS::Lambda::Function` | 93 | 232 | 0 |
| `AWS::Lambda::Permission` | 36 | 132 | 0 |
| `AWS::Lambda::EventSourceMapping` | 67 | 142 | 0 |

Interpreter: +~70 lines (`wait` ~35 in driver.py, `inline_zip`/`sha256_base64`
~35 in expr.py) and 15 lines of schema. Registry: 18 native types (was 15),
bundle root in `registry/aws/generated-report.json`.
