# M7.4: AWS permissions (least privilege)

The AWS realization of engine spec 18 (`docs/specs/m0/18-permissions.md`
§ AWS realization, in the engine repository): the provider answers
`Permissions` (what IAM actions each engine operation needs, on which
resources, under which ownership conditions), renders them as IAM policy
documents (`aws-iam-policy`) and checks them for a principal with
`iam:SimulatePrincipalPolicy`. Code: `packages/buldoz-aws/src/buldoz_aws/permissions/`.

## Pieces

| Piece | Where | When it runs |
|---|---|---|
| Service Authorization Reference snapshot | `registry/upstream/service-reference/<prefix>.json.gz` + `SOURCES.json` | `scripts/sync_service_reference.py --refresh` (by hand) |
| Reference reader | `permissions/reference.py` | build time only |
| Derivation | `permissions/derive.py` → `permissions/derived.json` (checked in, in the wheel) | `python -m buldoz_aws.permissions.derive --write` (by hand); `--check` in the tests |
| CloudFormation cross-check | `registry/aws/permissions-crosscheck.json` | written with `derived.json` |
| Answers | `permissions/runtime.py` (`Extension.call_requirements`) | every `Permissions` call, pure |
| Render | `permissions/render.py` (`Extension.render_permission_documents`) | every `RenderPermissionDocuments` call, pure |
| Check | `permissions/check.py` + `AwsCloud.op_check_permissions` | `CheckPermissions`: the simulator, under the request phase's credentials |

The provider never reads the snapshot at run time: everything a query needs
(each mapping call's IAM actions, their ARN bindings, which tag condition
keys each action takes, the action labels, the CloudFormation handler lists)
is precomputed in `derived.json` (~200 KB, loaded once per process).

## The service reference snapshot

```sh
uv run python scripts/sync_service_reference.py            # check (offline; the tests run it)
uv run python scripts/sync_service_reference.py --refresh  # fetch the current files, rewrite the snapshot
uv run python -m buldoz_aws.permissions.derive --write     # then: derive again, review both diffs
```

The snapshot holds the closure of what the provider calls: the service of
every operation the mappings, the hooks (`native/hooks.py` `CALLS`) and the
provider's own calls (`derive.py` `SHELL`: Cloud Control, the Tagging API,
SSM / Secrets Manager secrets, the check) make, plus every service an
operation authorizes (`AuthorizedActions`: `iam:PassRole` from Lambda's
`CreateFunction`) and every service an `x-permissions` `extra` or `related`
action belongs to. Each file is stored verbatim, gzipped reproducibly
(mtime 0), with its URL, the index's `modified` and the SHA-256 of the
uncompressed bytes. The check fails when a file does not match its hash or
the set of files is not the closure (a new mapping calling a new service).
16 services today (~140 KB compressed).

## Derivation

For each mapping (`mappings/AWS/<Service>/<Type>.yaml`), `derive.py`:

1. collects every API call by part: `create` (+ `returns_existing` reads,
   `after_create` updates), `read`, each `update` entry (`call`, `unset`,
   `add`, `remove`), `delete`, `delete_steps`, `tags` (`tag` / `untag` /
   `replace` / `clear`), `list` (+ its per-object tag reads and the
   Tagging API `owned` calls), `lookup`; `wait` / `settle` reads with the
   call they follow; a hook's declared calls in place of the hook;
2. resolves each `(boto3 client, operation)` to the reference's
   `Operations[].AuthorizedActions` (an unresolved call fails);
3. keeps the operation's own action, and requires every other authorized
   action to be classified in `x-permissions.calls` (`always`, `never`,
   `{when: <expression>}`): an unclassified one fails the derivation, so
   does a classification of an action the operation no longer authorizes
   (fail, never guess: spec open question 7);
4. binds each action's resource types to ARN formats (`x-permissions.arn`
   for the object, `related` for other resources), picking the format that
   binds the most variables, the rest `*`; an action whose resource types
   none of the bindings cover fails (unless it has no resource type: `any`);
5. records which tag condition keys each action takes
   (`aws:RequestTag/${TagKey}`, `aws:TagKeys`, the resource type's
   `aws:ResourceTag/${TagKey}`), its labels (`IsList`, `IsWrite`,
   `IsPermissionManagement`, `IsTaggingOnly` → `list`, `write`,
   `permission_management`, `tagging`; none → `read`) and whether its
   service is global (IAM, Budgets, …: no region condition);
6. refuses a write, tagging or permission-management action in a read-only
   part (`read`, `list`, `lookup`): the phase rule at build time;
7. writes the cross-check against the CloudFormation handlers.

### `x-permissions` (mapping overlay)

A top-level key of the mapping (the format leaves `x-*` keys free; the
derivation validates this one). Only what the calls cannot tell:

```yaml
x-permissions:
  arn: {FunctionName: $props.FunctionName}          # the object's ARN variables (expressions), or one expression: the whole ARN
  related:                                          # other resources some actions are authorized on
    - {type: iam:role, resource: $props.Role, actions: [iam:PassRole]}
    - {type: s3:object, arn: {BucketName: $props.Code.S3Bucket, ObjectName: $props.Code.S3Key}}
  calls:                                            # per API operation: its other authorized actions classified
    CreateFunction:
      iam:PassRole: always
      lambda:TagResource: always
      lambda:GetLayerVersion: never                 # Layers is not served
    UpdateFunctionConfiguration:
      iam:PassRole: {when: $props.Role, note: only when the role changes}
  extra:                                            # service-side calls the reference does not list
    - {op: CreateFunction, action: kms:CreateGrant, when: $props.Environment.Variables,
       resource: "arn:${instance.partition}:kms:${instance.region}:${instance.account}:key/*",
       conditions: [{kind: native, key: kms:ViaService, operator: StringEquals,
                     values: ["lambda.${instance.region}.amazonaws.com"]}],
       note: Lambda's grant on its key for the environment variables}
  dismissed:                                        # CloudFormation handler actions not derived, and why
    lambda:PublishVersion: AutoPublishAlias / versions are not served
  beyond_cfn:                                       # derived actions the handlers do not list, and why
    lambda:GetFunctionConfiguration: every write waits for the function to settle
  resource_tag_off:                                 # object resource types whose aws:ResourceTag is not evaluated here
    s3:bucket: ABAC is off on the buckets the provider makes
```

Expressions are the mapping language (`$props.X`, `${instance.region}`,
JMESPath); a value the query does not know (a reference, an autoname in
stack mode, a computed value) becomes `*` in an ARN (a pattern) and makes a
`when` undecided (`conditional`). A classification's dict form also takes
`resource`, `conditions`, `certainty` and `contingent`.

### Adding a type's permissions

1. Write the mapping; run `uv run python -m buldoz_aws.permissions.derive --write`.
2. If the type calls a service not in the snapshot: `scripts/sync_service_reference.py --refresh`.
3. Fix what the derivation refuses, in `x-permissions`: classify each
   dependent action it names (`never` when the mapping never sends the
   parameter that triggers it; `{when: …}` when a property does), bind the
   resource types it names (`arn`, `related`).
4. Read `registry/aws/permissions-crosscheck.json` for the type: each
   action the CloudFormation handlers list and the derivation does not
   (`cfn_only`) is either a property the mapping does not serve (`dismissed`
   with that reason) or a service-side call (`extra`); each derived action
   the handlers do not list (`derived_only`) gets a `beyond_cfn` reason.
   The test suite fails on an unexplained difference or a stale reason.
5. A hook: declare its calls in `hooks.CALLS` and give it a scenario in
   `conformance/aws/test_permissions.py` (the recorder test fails on an
   undeclared call, and on a declared call no scenario reaches).
6. `uv run pytest packages/buldoz-aws/tests/test_permissions.py` checks the
   type's sample answers every engine operation by the contract-kit rules.

## Answers (`runtime.py`)

`Extension.call_requirements` maps each call the SDK makes for a query
(`buldoz_provider.permissions.calls_for`) to the mapping's parts:

- `create`: the create calls, `returns_existing` reads ("an existing object
  answered: ours?"), `after_create` updates whose properties are set, the
  read back, and the delete `contingent` when the mapping rolls a failed
  wait back;
- `update` (a step or the whole type): the read, the entries covering the
  step (`conditional` when several entries could run, `unset` / `remove`
  conditional), the read back; `tag` / `untag`: the tag API, or the
  whole-set read-merge-put;
- `delete`, `delete:<step>`; `list` by selector: `by_ids` (one read per
  object when the list takes no ids), `by_natural_key` (the lookup),
  `by_owner` (the list, its tag reads, each object's read, and the Tagging
  API index `conditional`);
- the generic Cloud Control tier (and a native type under `api:
  cloudcontrol`): the caller's `cloudformation:*Resource` actions plus the
  type's CloudFormation handler permissions, run with the caller's rights
  (no `RoleArn` is ever passed): resource `any`, `possible`, no region
  condition (a handler may call a global service);
- untyped: `get_secret` / `put_secret` / `secret_meta` on the SSM parameter
  or Secrets Manager secret of the URI, `owned_types` (`tag:GetResources`),
  `check_permissions` (`iam:SimulatePrincipalPolicy` on roles and users,
  `iam:GetRole`).

Conditions: the ownership markers (`marker_conditions` from the SDK) only
where they hold: `request_tag` / `request_tag_keys` on actions taking
`aws:RequestTag` / `aws:TagKeys`, `resource_tag` on the object's own
resource type when it supports `aws:ResourceTag` and the selector is not
`any`; never on related resources (a passed role carries no marker of this
object) nor on lists. `native aws:RequestedRegion` on every action of a
regional service. EC2's `ec2:CreateTags` under a create carries
`ec2:CreateAction = <the create's operation>`. In a read-only phase,
write-labelled actions are dropped (a Cloud Control read handler listing
`kms:Decrypt`, labelled write by the reference). Identical requirements of
one call appear once.

## Render (`aws-iam-policy`)

Per phase: one statement per (condition block, resource) merged into one
per (condition block, action set), sorted, `Sid` `<Phase><Service><n>`;
bin-packed in order into documents of at most `max_document_size`
characters without whitespace (default 6,144, a managed policy); a
statement too large alone is split by resources, then by actions; one
action on one resource still too large is `not_rendered`, never dropped.
Names `<prefix>-<phase>-<n>`. Warnings: `split` (with the 10 managed
policies a role takes by default), `widened` (a name holding `*` or `?`),
`compacted` (`compact`: a wildcard only where every action of the snapshot
it matches is required), `unguarded`. Conflicting conditions on one key
(`StringEquals` values that do not intersect) are `not_rendered`.

### The marker guard (◆ settled)

With `guard_markers` and `scope_tags`, the phase's first document opens
with `Deny` statements on the set's tagging-labelled actions that take
`aws:TagKeys` (a create's own action is scoped by its allow's
`request_tag` already; the guard stops any other statement of the set from
rewriting a marker), for the managed-by and stack keys only (never the address
key, spec § Rendering):

```json
{"Sid": "ApplyGuardMarkersBuldozStack", "Effect": "Deny", "Resource": "*",
 "Action": ["sqs:TagQueue"],
 "Condition": {"ForAnyValue:StringEquals": {"aws:TagKeys": ["buldoz:stack"]},
               "StringNotEquals": {"aws:RequestTag/buldoz:stack": ["app"]}}}
{"Sid": "ApplyGuardMarkersRemoval", "Effect": "Deny", "Resource": "*",
 "Action": ["sqs:UntagQueue", …],
 "Condition": {"ForAnyValue:StringEquals": {"aws:TagKeys": ["buldoz:managed-by", "buldoz:stack"]},
               "Null": {"aws:RequestTag/buldoz:managed-by": "true", "aws:RequestTag/buldoz:stack": "true"}}}
```

- one `<Phase>GuardMarkers<Key>` per key, on the actions taking
  `aws:RequestTag`: writing the key with any value but those the set's
  `request_tag` conditions write is denied (no such value: any write of the
  key);
- `<Phase>GuardMarkersRemoval` on every guarded action: a request naming a
  marker key without a value for it (an untag) is denied — `Null` rather
  than a negated operator, whichever way IAM evaluates those on an absent
  key;
- `<Phase>GuardMarkersRelease`: when the set holds `release` requirements
  (`request_tag_keys` ⊆ the marker keys), their actions are denied the
  removal except on the released stacks' own objects (`StringNotEquals
  aws:ResourceTag/<stack key>` the released stacks); the removal deny then
  leaves those actions out.

Actions without `aws:TagKeys` (S3 `PutBucketTagging`, CodeBuild
`UpdateProject` tags) cannot be guarded: warning `unguarded`, listing them.
Verified on Floci's simulator (`conformance/aws/test_permissions.py`): the
rendered documents allow the queue's create and read, and tagging it with
another stack's value is an explicit deny matched in `<prefix>-apply-1`.

## Check (`CheckPermissions`)

`check.batches` groups requirements by (resource, context) into
`SimulatePrincipalPolicy` calls of at most 100 actions; a pattern's `*`
becomes `buldozcheck` (the simulator matches resources literally); the
context carries `aws:RequestTag/<k>`, `aws:ResourceTag/<k>`, `aws:TagKeys`
(stringList) and native keys. An assumed-role session principal is mapped
to its role (`iam:GetRole`), which is the `evaluated_principal`; a root or
federated principal is refused (`Invalid/NotSimulable`). Pages are followed
(`Marker`), throttling retried; a batch the simulator refuses answers
`unknown` for its requirements. Decisions: `allowed`; `unknown` when the
simulator lacked context; `denied` by `organization`, `boundary`,
`explicit_deny` or `not_granted`.

## Tests

- `packages/buldoz-aws/tests/test_permissions.py` (offline, ~270 cases,
  ~1.5 s with 4 workers): snapshot and `derived.json` current, every call
  resolves, an unclassified / stale classification / unknown overlay key
  fails, every sampled type (18) and two Cloud Control types answer every
  engine operation the contract kit asks by its rules, named answers (SQS,
  S3 autoname, IAM global, Lambda `PassRole`, `by_owner`, Cloud Control,
  untyped), render (coverage, size, names, determinism, split,
  `not_rendered`, guard shape, `scope_tags` off, compaction), check
  (principals, batches and context, decisions, results), a 1,000-query
  timing bound.
- `conformance/aws/test_permissions.py` (Floci only: raw IAM objects the
  sweep cannot find, a simulator call the nightly runner may not make):
  `CheckPermissions` through the provider process on rendered documents
  attached to a role, the root refused, the hook recorder.
- `conformance/aws/test_contract_kit.py::test_cf02_extension_mode[permissions]`:
  the SDK kit's `check_permissions` (pure RPCs make no call, render covers
  every requirement).

## M7.4 as built

**(2026-12-19)** For the engine spec (18 § AWS realization, Build order).
Where the doc left a choice (◆):

- **The marker guard's statement shape** (§ Rendering ◆): as above —
  per-key `Deny` on `aws:TagKeys` + `StringNotEquals aws:RequestTag/<key>`
  the set's values; a removal `Deny` with `Null aws:RequestTag/<key>`; a
  release exception on `aws:ResourceTag/<stack key>`; only on actions taking
  `aws:TagKeys` (others: warning `unguarded`); managed-by and stack keys
  only; in the phase's first document.
- **`x-permissions` is a top-level mapping key**, not per call (spec §
  Derivation 4 showed it under `create.call`): one overlay per type,
  classifications keyed by API operation (`calls.<Op>`), so a call used by
  several parts (a read in `read` and in `list`) is classified once; the
  mapping schema already leaves `x-*` free, the derivation validates it.
  `extra` entries name their operation (`op`).
- **`derived.json` ships in the package**, not in the registry bundle
  (spec § Derivation: "`permissions.json` next to the registry"): it derives
  from the mappings and the snapshot, both in this repository, not from the
  bundle's inputs; checked in and verified by `derive --check` like the
  registry report. It records the snapshot and mapping hashes.
- **Cloud Control handler permissions** (§ Cloud Control types): resource
  `any`, `possible`, no region condition (a handler may call a global
  service), no tag condition; write-labelled actions of a read handler are
  dropped in read-only phases. The caller's Cloud Control actions carry the
  region. ◆ still open: whether Cloud Control evaluates type-level
  conditions.
- **S3 buckets carry no `resource_tag`** (`resource_tag_off`): bucket tags
  are only evaluated with ABAC enabled on the bucket, which the provider
  does not do; names (and the `bdzt` prefix on the nightly) scope them.
- **Overlay choices worth knowing**: S3 `CreateBucket`'s
  `PutBucketOwnershipControls` `never` (the mapping sends no
  `x-amz-object-ownership` header; `OwnershipControls` is its own
  `PutBucketOwnershipControls` call after the create: the spec's ◆
  "verify" made moot by the mapping);
  Budgets' `aws-portal:*` dependent actions `never` (legacy billing
  actions, superseded); CloudWatch Logs `TagLogGroup` `possible` (the
  legacy action `CreateLogGroup` with tags still authorizes); an extra
  `s3:TagResource` on `CreateBucket` with tags; Lambda `kms:CreateGrant`
  (`kms:ViaService`), `s3:GetObject` for S3-sourced code and the EC2
  describes of a VPC config as `extra`; Lambda's event source mapping
  actions (`Create`/`Get`/`Update`/`DeleteEventSourceMapping`) on resource
  `any`, scoped by `lambda:FunctionArn` on the function they feed: the
  reference binds Get/Update/Delete to the mapping's ARN, but real AWS
  authorizes them on `*` (M7.5 trial, 12-21: Get and Delete denied "on
  resource: *" under a statement on `event-source-mapping:*`). Lambda takes
  the key from the mapping, so a mapping being deleted or gone has none
  (night of 12-23: under `ArnLike`, every Get polling a deleted mapping until
  gone was denied, calls on live mappings passed): `Get` has no condition
  (a read that must see a gone mapping as `ResourceNotFoundException`, as in
  the Lambda guide's example policy), `Delete` takes `ArnLikeIfExists`,
  `Create`/`Update` (which send the function) `ArnLike`.
- **Related resources take no marker condition**: a passed role, the VPC of
  a subnet, a security group of a rule do not carry this object's markers.
- **The check's own requirements**: `iam:SimulatePrincipalPolicy` on
  `role/*` and `user/*` (any path), `iam:GetRole` `conditional` (an
  assumed-role session only).
- **Hook declarations** live in `native/hooks.py` `CALLS` (a dict beside
  `HOOKS`), not in the mapping next to the hook name: the hook's code and
  its calls change together.
- **Not served, left open**: another stack's `buldoz:` secret handles
  (M7.3 left them for M7.4: the AWS provider serves no `kms_wrap` /
  `kms_unwrap`, so `wrap_key` / `unwrap_key` answer unsupported and the
  engine lists them missing); an SSM SecureString parameter's customer
  key (`kms:Decrypt` on a CMK) for `get_secret` is not listed (the
  provider cannot know the key from the URI); IAM Access Analyzer
  `ValidatePolicy` on the rendered documents (nightly, spec ◆); the
  simulator's wildcard handling in `ResourceArns` on real AWS (spec ◆);
  sufficiency on real AWS under generated documents (M7.5).

Performance (this laptop): `derived.json` load + imports ~0.2 s once per
process; 1,000 `Permissions` queries across the 18 native and 2 Cloud
Control sample types ~0.23 s (~0.2 ms each, ~5,900 requirements); render of
a ~500-requirement stack ~7 ms; check batching ~4 ms (68 simulator calls).
