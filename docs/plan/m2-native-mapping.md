# M2: declarative native mappings

Status: **first slice done**, branch `m2/native-mapping`. Builds on M2
(docs/plan/m2-aws.md, the native provider) and M3 (Cloud Control as the path for
types without native code). Choices marked *(proposal)* are open for review.

## Why

Native AWS APIs (botocore) are the default path; Cloud Control is the fallback
for types without native code. Native code cannot be generated from metadata
alone: the CloudFormation schema says *what* a resource is, the botocore model
says *which calls* exist, nothing maps one to the other:

- property ↔ parameter: names, nesting, conversions (int → string attribute,
  object → JSON string, tag list ↔ map ↔ `Key`/`Value` or `TagKey`/`TagValue`);
- which call carries which property, in what order (an S3 bucket is
  `CreateBucket` + up to ~15 `PutBucket*`);
- update semantics: per-property calls, a `Delete*` to unset, add/remove pairs
  for collections (attach/detach), the value that resets an attribute;
- read-back assembled from several `Get*`/`Describe*` calls, some of whose
  "not found" errors mean "unset", not "gone";
- identity from the create response, error-code meaning (05 classes), retries,
  bulk observe.

Until now each native type was a hand-written `Driver` (types/*.py). This plan
replaces that, for the types that fit, by **one mapping file per type**
(~30–80 lines of YAML) interpreted by **one generic driver**
(`buldoz_aws.native`). Types that don't fit stay in Python, unchanged.

## Layout

| Path | What |
|---|---|
| `packages/buldoz-aws/src/buldoz_aws/mappings/AWS/<Service>/<Type>.yaml` | one mapping per type (path = CloudFormation type name) |
| `packages/buldoz-aws/src/buldoz_aws/mappings/SOURCES.md` | provenance of mappings drafted from outside sources |
| `.../native/mapping.schema.json` | JSON Schema of the format (`format: 1`) |
| `.../native/__init__.py` | load + check (`load_all`, `check`) |
| `.../native/expr.py` | values: expressions, templates, `$pack`, codecs, JMESPath functions |
| `.../native/driver.py` | `MappedDriver`: the `Driver` interface over a mapping |
| `.../native/hooks.py` | named Python hooks a mapping may call (escape hatch) |

## Dispatch

`types/__init__.py` builds `DRIVERS` (type name → `Driver`) from two sources:
`HAND_WRITTEN` (the Python drivers) and `MAPPED` (`native.load_all()`, one
`MappedDriver` per file). A type in both is an error at load. **A type with a
mapping file is native**; a type with neither goes to Cloud Control (the
parallel `buldoz-aws-generic` work), as before.

`MappedDriver` implements the same `Driver` interface as the hand-written
drivers (types/base.py): `create`, `read`, `update`, `update_step`, `delete`,
`delete_step`, `tag`, `untag`, `list_all`, `cc_desired`, plus the new
`plan_identifier` (below). So `AwsCloud` (cloud.py) and the extension
(provider.py) run it unchanged: views, read-after-write, refusal of create-only
changes, composite steps and their journaling, selectors (`by_ids`, `by_owner`,
`by_natural_key`, `unowned_since`), tag-on-create vs. tags after create, error
translation and the Cloud Control path all stay where they are. The interpreter
only turns mapping calls into botocore calls and responses back into
registry-shaped properties.

The mappings are loaded lazily on first use of `DRIVERS` (avoids an import
cycle with `types/base.py`) and fully validated at load (schema, codecs, hooks,
every expression compiled): a bad file fails the provider start, not a run.

## Composition with the registry entry

The mapping does **not** restate the schema. It names registry properties
(top-level property names of the curated entry) and only says how they travel.
Everything else comes from the registry entry, as for hand-written drivers:

| From the registry (curated overlay) | Used for |
|---|---|
| `schema`, `read_only`, `create_only`, `write_only` | what the engine sends; create-only changes refused before the driver |
| `properties/*/default` | update: a property set back to `None` is sent as its default |
| `properties/*/normalize`, `set_key` | comparisons (engine side) |
| `derive` | derived attributes (e.g. S3 `DomainName`): not read back by the mapping |
| `identity`, `ownership` (`tag_property`, `tag_on_create`, idempotency) | identifier shape; markers on create; `returns_existing` |
| `steps` (composites) | which update entries serve which step |
| `observe` | selectors; bulk list |
| `api_calls`, `timeouts` | permissions, deadlines (unchanged) |

Tests check the two agree (`test_mapping_agrees_with_registry_and_botocore`):
every property a mapping names exists in the registry schema; every updatable
property is covered by an update entry; every readable property (minus
write-only and derived) is read back; every `op` exists in the botocore model
of its service.

## The format (version 1)

### Values

Wherever a mapping gives a value (params, identifiers, properties, `cleared`…):

| Form | Meaning |
|---|---|
| `"$<jmespath>"` | an expression over the context (below) |
| `"…${<jmespath>}…"` | a template; any `None` piece makes the whole value `None` |
| `{$pack: [P, …]}` | a map of the listed properties' wire values that are set (`Attributes` maps) |
| a map / list | built recursively; `None` entries dropped, a map left empty becomes `None` |
| anything else | literal; `$$` escapes a leading `$` |

A `None` parameter is not sent, so optional parameters need no condition.

JMESPath functions added: `tag_list(map)`, `tag_map(list)`,
`kv_list(map, k, v)` / `kv_map(list, k, v)` (other tag shapes),
`json_encode`, `json_decode`, `epoch`, `epoch_ms`, `when(cond, value)`,
`nonempty` (`""`/`[]`/`{}` → null), `to_bool`, `last_segment(s, sep)`,
`remove_suffix`, `remove_prefix`, `compact`, `inline_zip(runtime, source)` (CloudFormation's
inline Lambda package, a deterministic zip), `sha256_base64`, `get_ci(o, name)` (a member, its name
compared ignoring case: IAM condition keys). JMESPath traps: literals need backticks
(`` `true` ``), `!a.b` parses as `(!a).b` (write `!(a.b)`).

### Context names

| Name | Where | Value |
|---|---|---|
| `instance` | everywhere | `partition` (default `aws`), `account`, `region` (+ `api`) |
| `props` | create, update | desired properties (update: current merged with the change) |
| `wire` | create, update | `props` through the codecs |
| `tags`, `tags_kv` | create, tag | wanted tags as a map / as `[{Key, Value}]` |
| `client_token` | create | the engine's idempotency token |
| `out` | create, lookup | the create (lookup) call's response |
| `key` | lookup | the natural key looked up |
| `id` | after create | the identifier |
| `current` | update | the observed properties |
| `patch` | update | the effective changed values (defaults and `cleared` applied) |
| `name`, `value` | `per_property` | the property and its wire value |
| `item` / `items` | add/remove, `for_each`, list | one item / one page |
| `keys` | untag | tag keys to remove |
| `<as>` | after a call with `as:` | that call's result |
| `<let name>` | once `id` is known | the mapping's `let` values |

### Top-level keys

| Key | Meaning |
|---|---|
| `format` | `1` (required, see Versioning) |
| `type` | registry type name (`aws:AWS::SQS::Queue`); must match the file path |
| `service` | botocore service of the calls (op family, client); a call may name another |
| `codecs` | property → wire form, both directions: `int_string`, `bool_string`, `json_string` (compact, sorted keys), `json`, `iam_json` (URL-decoded on read) |
| `errors` | AWS code → 05 class, over errors.py's table, for every call of the type |
| `gone` | codes meaning *the object itself* is gone (vs. an unset sub-resource) |
| `let` | named values over `id` (e.g. a log group ARN built from its name) |
| `natural_key` | `by_natural_key`: expressions over the properties compared between the key and an object; for a nested key (`$Budget.BudgetName`: the engine sends the top-level property whole). Default: the key's top-level values |
| `create` | the create call(s) and the identifier |
| `read` | read calls, identifier, property assembly |
| `update` | ordered update entries |
| `delete`, `delete_steps` | delete call(s); composite delete steps by name |
| `tags` | the tag API |
| `list` | bulk observe |
| `lookup` | `by_natural_key` by one read per key instead of listing (optional) |
| `x-permissions` | the IAM permissions overlay: what the derivation cannot read from the calls ([m7-aws-permissions.md](m7-aws-permissions.md)) |
| `x-*` | free: YAML anchors, notes |

### Calls

One call (or a list, run in order) is a map:

| Field | Meaning |
|---|---|
| `op` | API operation, botocore model name (`CreateQueue`) |
| `service` | another service than the type's |
| `params` | value of the request |
| `as` | bind the result under this name for later calls / assembly (`for_each`: `[{item, out}]`, one per item; `{items, out}` per page with `batch`) |
| `items` | JMESPath on each page: paginate (when the op can) and concatenate |
| `page_size` | pagination page size |
| `match` | pick the first item whose fields equal these values, else NotFound (`ListPolicies` by name) |
| `absent_if` | expression: the API answered but the object is gone (pending deletion, AWS-managed) → NotFound |
| `not_found` | the code of that NotFound |
| `optional` | codes (and any NotFound not in `gone`) meaning "not configured": binds `null` (S3 `GetBucketEncryption` without one) |
| `errors` | code → class for this call only (KMS: `KMSInvalidStateException` on delete = NotFound) |
| `retry` | `{classes, attempts, delay, max_delay}`: retry these 05 classes with backoff (IAM eventual consistency) |
| `when` | run only when truthy (`EnableKey` only when `Enabled`) |
| `hook` + `args` | a named Python hook instead of an API call |
| `for_each` + `batch` | `{op, params, items}` list call; then this call once per item (`item`) or, with `batch`, once per page (`items`) |
| `fail` | `{if, class, code, message}`: fail the call when `if` (over `out`) holds, an answer the type cannot take (an ingress permission that gave two rules) |

### `create`

```yaml
create:
  omit: [{props: [FifoQueue, ContentBasedDeduplication], unless: $props.FifoQueue}]
  call: {op: CreateQueue, params: {QueueName: $props.QueueName, Attributes: {$pack: *attributes}, tags: $tags}}
  identifier: {QueueUrl: $out.QueueUrl}
  returns_existing: {code: QueueAlreadyExists, read: [t]}
```

- `omit`: properties the create API refuses in some combinations (standard
  queues/topics refuse `FifoQueue=false`); also applied to the Cloud Control
  desired state.
- `call`: tag-on-create happens by referencing `$tags` / `$tags_kv` / a
  `kv_list` in the params, when the registry says `tag_on_create`; otherwise
  the engine tags after create through `tags`.
- `identifier`: from `out`, `props`, `instance`.
- `returns_existing`: the create API returns an existing object instead of
  failing (SQS `CreateQueue`, SNS `CreateTopic` on the same name). The named
  read calls run, and if the `buldoz:` markers there differ from the wanted
  ones, the create fails `AlreadyExists` with `code` (adoption is explicit,
  never implicit). A retry of our own create matches and passes.
- After the create call, update entries marked `after_create` run for the
  properties set (non-composite types only; composites get their steps from the
  engine): attributes the create API can't take (`PutRetentionPolicy`,
  `EnableKeyRotation`, `DisableKey`).

**Identify at plan** *(proposal)*: when `create.identifier` needs no `out`
(only `props` and `instance`, e.g. the SNS topic ARN built from its name) and
the identity is `derived`, the extension's `Identify PLAN` returns it as
`found` (`MappedDriver.plan_identifier`). Before, a derived identity was
known at plan only if its primary keys were themselves desired properties.

### `read`

```yaml
read:
  calls:
    - {op: GetQueueAttributes, params: {QueueUrl: $id.QueueUrl, AttributeNames: [All]}, as: q}
    - {op: ListQueueTags, params: {QueueUrl: $id.QueueUrl}, as: t}
  identifier: {QueueUrl: $id.QueueUrl}
  unpack: {from: $q.Attributes, props: *attributes}
  properties: {QueueName: $last_segment(id.QueueUrl, '/'), Arn: $q.Attributes.QueueArn, Tags: $tag_list(t.Tags)}
  created_at: $epoch(q.Attributes.CreatedTimestamp)
```

Calls run in order, each bound by `as`. `unpack` copies same-named keys from a
map; `properties` assembles the rest (later wins). Codecs decode the result;
`None` values are dropped (absent = unset). A NotFound from a call (or `match`
/ `absent_if`) is NotFound for the read, unless the call is `optional`.

### `update`

An ordered list of entries; each covers properties:

| Field | Meaning |
|---|---|
| `covers` | the properties this entry updates |
| `call` | the call(s) sending them |
| `unset` | call(s) when every covered value is now empty and was set (`DeleteRetentionPolicy`, `DeleteBucketEncryption`) |
| `cleared` | the wire value sent for a property set back to "no value" when the API has no unset call (scalar for all covered, or per property; may be a template: the KMS default key policy) |
| `per_property` | one call per changed property, with `name`, `value` (`SetTopicAttributes`) |
| `add` / `remove` | collection diff (one covered list property): `remove` per item gone, then `add` per new item (`DetachRolePolicy` / `AttachRolePolicy`) |
| `key` | with `add` / `remove`: items compared by this key (`$item.PolicyName`): `remove` per key gone, `add` per key new or whose item changed, nothing removed in between (an upsert: IAM `PutRolePolicy`; 12-18, DX audit A4) |
| `after_create` | also run after the create call (above) |

Semantics:

- Update (`patch` from the engine): each entry runs for its covered keys in
  the patch, in declared order (order matters: KMS enable → rotation →
  disable). A `None` in the patch means "back to default": the registry
  `default` if there is one, else `cleared`, else the `unset` call.
- Composite step (`update_step`): the entries covering the step's properties
  run with the full desired values of the step; an absent property is reset
  (`unset`), no default substitution. Journaling of steps is the existing
  cloud.py / engine machinery.
- A patch key no entry covers → `Invalid NotUpdatable` (the registry should
  have marked it create-only).

### `delete`, `delete_steps`

Call(s) with `id` in context: `for_each` covers "delete children first"
(detach policies, drop non-default versions); `delete_steps` names composite
delete steps (S3 `empty`: `ListObjectVersions` pages → `DeleteObjects`
batches). A NotFound on delete is "already gone" for the engine, as before.

### `tags`

Either `tag` + `untag` (incremental APIs; context `tags`/`tags_kv`, `keys`),
or `replace` + `clear` (whole-set APIs like `PutBucketTagging`): the
interpreter reads the current set, merges or removes, then replaces or clears.
Which tag property and the ownership markers come from the registry.

### `list` (bulk observe)

```yaml
list: {call: {op: ListQueues, items: QueueUrls, page_size: 1000}, identifier: {QueueUrl: $item}}
```

Either `identifier` (each item gives an identifier, then a full `read`;
NotFound between list and read skips the item) or `as` (seed mode: each item
*is* the result of the read call bound under that name, the other read calls
run: `DescribeLogGroups` items are log groups). `where` filters items
(S3: the bucket's region), `created_at` overrides, `items` picks the items
inside the call's result (a batched `for_each`: `"[].out[]"`, CodeBuild's
`ListProjects` page → one `BatchGetProjects`). Tag selectors filter on the
read tags (`observe.tag_filter: client`) unless `params` serves them on the
server: `params.<selector>` are params added to the list call for `by_ids`
(context `ids`: one describe for a set of ids, absent ones just don't come
back), `by_owner` (`tags`: EC2 `tag:<key>` filters, `observe.tag_filter:
server`) and `children_of` (`parent_id`: a group's rules).

The listed objects are read 8 at a time, in order (`READ_CONCURRENCY`, as
the Cloud Control tier). Two additive keys (format 1) make `by_owner`
cheaper on the client tag filter (DX audit A5: an account's ~300 leftover
queues read one by one took 2.7 s of a 4.3 s plan):

- `tag_reads: [t]`: the read calls (by `as`) that yield the tag property run
  first for every listed object; the full read only for the objects carrying
  the owner's tags (a tag read that is Forbidden leaves the decision to the
  full read and `unreadable`). Floci, 326 queues, 2 owned: 0.9 s → 0.3 s.
  The full read does not make the tag calls again (real AWS 12-28: an IAM
  role listing throttled; one call less per owned role).
- `owned: {resource_type, call?, identifier}`: where the provider trusts the
  Tagging API's index for the type (`tagindex.complete_for` under
  `BULDOZ_AWS_OWNED_TYPES`: the verified types against AWS, none on an
  emulator unless its namespace is named), `by_owner` asks `GetResources` on
  the owner's tags and `resource_type`, turns each ARN (`arn`) into an
  identifier through the call(s) (`out`), and reads those objects alone; an
  ARN the index still holds after a delete (NotFound) or whose object no
  longer carries the tags is left out; `tag:GetResources` denied falls back
  to the listing. SQS: `GetQueueUrl` from the ARN's name; Floci, same
  account: 20 ms. KMS keys (12-25): the KeyId from the ARN, no call. The
  nightly account held 583 keys, nearly all test leftovers pending deletion
  (ListKeys gives no state), and the listing read the tags of each on every
  owner search: ~6,200 ListResourceTags a night. Through the index: one
  `GetResources` page and the owner's keys read, whatever the account holds.
  A search naming one address (identify RECOVER after a lost create) still
  lists: the index lags fresh keys, and a key has no natural key to find it
  by otherwise.

### `lookup` (natural key without listing)

```yaml
lookup: {call: {op: GetQueueUrl, params: {QueueName: $key.QueueName}}, identifier: {QueueUrl: $out.QueueUrl}}
```

`by_natural_key` (e.g. rebuild's natural-key lookups) lists every object
and matches by default. With `lookup`, each key (`key`) gives the identifier
through its call(s) (`out`), then a full `read`; NotFound skips the key. For
a type whose list lags its creates while a read by name does not: SQS
`ListQueues` missed a queue created a few seconds earlier (M4 nights of 12-16
and 12-17), `GetQueueUrl` finds it.

## Errors

Every call's `ClientError` goes through errors.py's table (code → 05 class,
retryability, throttling), then the type's `errors`, then the call's `errors`
(narrowest wins). `gone` and `optional` decide NotFound vs. unset for reads.
`absent_if` / `match` raise NotFound with `not_found` as the code. The engine
sees the same `CloudError`s as from hand-written drivers.

## Waits

`wait: {call, until, fail_if, fail_class, code, message, delay, max_delay,
timeout}` on any API call (added with Lambda, additive, still `format: 1`, see §
Versioning; ◆ the schema refuses it on a `for_each` or a `hook`, which the
driver would run without waiting, review of 12-17): after the call succeeds, `call` is polled with `out` (and the
call's `as`) bound to its result and `poll` to the poll's (`null` on NotFound,
so "until gone" is `until: $!poll`), first at once, then every `delay` s
doubling up to `max_delay` (1 / 5). `fail_if` raises `fail_class` (default
`Invalid`) with `code`/`message`; no `until` within `timeout` (default 300 s)
raises `OperationInProgress`/`WaitTimeout`, retryable. ◆ (real AWS 12-19) A
poll answered `Throttled` or `Transient` is no answer: polled again (at least its
`retry_after` later), never raised, since the call it follows succeeded (a create
raising `Throttled` there was sent again and met its own object; spec § 9.6).
◆ (review of 12-17)
The wait, and a call's busy `retry`, also stop 1 s before the deadline the
engine sends with `Apply` (engine 05 § apply, Deadline; `call_deadline`):
the engine's call lasts until that deadline, and a create answered
`OperationInProgress` is looked for, not abandoned. Turning long waits into
`Pending` + `Poll` (an LRO token naming the wait) is left for later. Used by Lambda
functions (`State`, `LastUpdateStatus`) and event source mappings (`State`);
details in [m2-lambda.md](m2-lambda.md). IAM's eventual consistency stays a
`retry` on the call or a registry consistency pair. Long waits remain Cloud
Control's (LRO tokens, M3).

`settle: {reads, every}` (top level, additive, still `format: 1`; SQS, M4 run
of 12-18 (c)): every update's read-back reads again while a value just set
does not show (≈10 s at most, cloud.py `_read_updated`). A type whose writes
propagate for a while (registry `observe.lag`) answers the old and the new
value in turn meanwhile, so one read showing it proves nothing: with
`settle` the read-back answers once `reads` reads in a row, `every` s apart,
show the values set, or one does after `observe.lag` has passed since the
update; at the latest after `observe.lag` + `reads` × `every` s or at the
engine's deadline, with the last read (the engine's own lag wait, EN-45,
takes over). Values compared as for `_read_updated` (registry normalizers;
a removed property as its registry default, since the run of 12-18 (d); not
one cleared without default, nor a write-only one). It costs every update of
the type (`reads` − 1) × `every` s at least, on Floci too. KMS Key and
SecretsManager Secret settle `{5, 2}` since the run of 12-18 (d); a type with
`settle` declares `observe.lag` (test_native_mapping checks it).

## Escape hatches

1. **Named hooks** (`hook: <name>`, `args`): Python functions in
   `native/hooks.py` with `(driver, ctx, env, args)`; the schema check refuses
   unknown names. One today: `iam_policy_version_room` (delete the oldest
   non-default policy version at the 5-version quota before
   `CreatePolicyVersion`). A hook declares the API calls it may make in
   `hooks.CALLS` (the permission derivation cannot read Python; a Floci test
   records each hook's calls against it). *(proposal)* A hook must stay under ~20 lines and be
   reusable; beyond that the type stays hand-written.
2. **Hand-written drivers**: a type in `HAND_WRITTEN` is untouched. A mapping
   and a Python driver for the same type is an error.

## Versioning

- `format: 1` is required; the interpreter refuses other values.
  *(proposal)* Additive constructs (new optional keys, new functions/codecs,
  new hooks) keep `format: 1`, since a provider release ships the mappings and
  the interpreter together and the schema is closed (`additionalProperties:
  false`): an older interpreter refuses a file using a newer key at load. A
  change of meaning of an existing construct bumps to `format: 2`; the
  interpreter then serves both until every file is migrated.
- The schema has a versioned `$id` (`…/aws-native-mapping-1.json`).
- Mappings are provider code, not registry data: they ship in the provider
  package and are not part of the registry bundle or its provenance.
  *(proposal)* If mappings are ever shipped separately (third-party types),
  they go into the bundle with a sha256 like the schemas.

## Test plan

| Test | What |
|---|---|
| `tests/test_native_mapping.py` (provider, no network) | the schema is valid JSON Schema; every mapping file validates and its path matches its type; mapping ↔ registry ↔ botocore agreement; each type served exactly once; bad mappings refused (unknown codec, hook, bad expression, format); interpreter constructs on botocore `Stubber` (exact params, in order): pack/omit, returns_existing, decode, update with default/cleared/unset, per_property, add/remove with retry, hooks, for_each batch, optional vs gone, whole-set tags, composite steps, call/type error tables, `plan_identifier`, when-ordered calls |
| existing provider + conformance tests | unchanged, against the mapped types (the proof the port kept behaviour) |
| `conformance/aws/test_matrix.py` over `conformance/aws/samples/AWS/<Service>/<Type>.yaml` (Floci, real AWS) | per type, as data: the contract kit (extension + plain tfplugin6) with the type in the roles its samples name; engine lifecycle create → empty plan → update → back → replace → drift reverted → rebuild after losing the store → destroy, with API-side checks after each stage. A new mapping adds its samples file (the matrix fails on a native type without one) |

## Results of this slice

### Ported (behaviour unchanged: the existing tests pass untouched)

| Type | Python before | Mapping after |
|---|---|---|
| `aws.sqs.Queue` | 117 (types/sqs.py) | 41 |
| `aws.logs.LogGroup` | 74 (types/logs.py) | 38 |
| `aws.iam.ManagedPolicy` | ~98 (iam.py; 207 → 104) | 55 + hook (31-line hooks.py) |
| `aws.secretsmanager.Secret` | 70 (types/secretsmanager.py) | 33 |
| `aws.s3.Bucket` (composite) | 189 (types/s3.py) | 81 |
| **total** | **548** | **248** YAML + 31 hook |

Interpreter: ~800 lines of Python (`driver.py` 405, `expr.py` 263,
`__init__.py` 96, `hooks.py` 31) + 157 lines of schema; it breaks even after
about eight types.

### Drafted from the CloudFormation handlers

| Type | Mapping | Overlay | Notes |
|---|---|---|---|
| `aws.sns.Topic` | 41 | curated subset (derived identity `TopicArn`, natural key `TopicName`, FIFO autoname) | identity known at plan via `plan_identifier` |
| `aws.kms.Key` | 63 | curated subset (provider-assigned `KeyId`, found by tags; `KeyUsage`/`KeySpec` create-only; `KeyPolicy` provider-computed) | ordered enable/rotation/disable, pending deletion = gone |

Sources and licences: `mappings/SOURCES.md` (both Apache-2.0). DynamoDB was
the first choice but its handler is not open source (no
`aws-cloudformation-resource-providers-dynamodb` repository).

Drafting workflow (what it took, per type):

1. Probe Floci for the service (create/read/update/delete/tag calls).
2. Fetch the handler repository at a commit into an empty temp dir; check the
   licence; read `Create/Read/Update/Delete/ListHandler` and the translator as
   data (never built or run).
3. Copy the CloudFormation schema verbatim into
   `registry/upstream/cloudformation/` (sha256 in `SOURCES.json`), write the
   curated overlay (served subset, identity, ownership, observe, defaults,
   overrides with their bases), rebuild the bundle.
4. Write the mapping: the handler gives the call order, the reset values and
   the error meanings; the botocore model gives parameter shapes.
5. Write the samples file (`conformance/aws/samples/AWS/<Service>/<Type>.yaml`), run the
   mapping/registry agreement test, then the matrix for the type (`BULDOZ_MATRIX=full
   pytest conformance/aws/test_matrix.py -k <Service>.<Type>`).

The mapping itself was the short part (well under an hour each); the curated
overlay and the conformance run took most of the time, as for a hand-written
type. Two gaps surfaced and were fixed in the provider, not the engine:
derived identities computed from a name (`plan_identifier`), and a
property whose provider default depends on the account (KMS `KeyPolicy`:
`provider_computed` rather than a static `default`).

### Written from the API (no open-source handler)

| Type | Mapping | Overlay | Notes |
|---|---|---|---|
| `aws.lambda_.Function` | 93 | 232 | waits on `State`/`LastUpdateStatus`, configuration and code as separate calls, reserved concurrency put/delete |
| `aws.lambda_.Permission` | 36 | 132 | tagless, `natural_key`; read from the function's policy |
| `aws.lambda_.EventSourceMapping` | 67 | 142 | waits on `State`, delete waits until gone |

No hook. Details, Floci findings and engine gaps: [m2-lambda.md](m2-lambda.md).

### Ported with the per-type matrix (branch `m2/test-matrix`)

Every type served natively is now a mapping; `HAND_WRITTEN` is empty (kept as
the escape hatch). Each port was checked by the matrix
(`conformance/aws/test_matrix.py`, samples in `conformance/aws/samples/`), and
the test-infra program (CodeBuild, Scheduler, Budgets, IAM roles and policies)
applied on Floci with the hand-written drivers then planned with the
mappings: no action.

| Type | Python before | Mapping after | Format 1 additions it needed |
|---|---|---|---|
| `Budgets::Budget` | 118 (budgets.py) | 67 | `natural_key`, `for_each` results (`as`), `number()` |
| `Scheduler::Schedule` | 71 (scheduler.py) | 46 | `truncate()` (the 64-character client token) |
| `CodeBuild::Project` | 153 (codebuild.py) | 101 | `list.items` (batched list) |
| `IAM::Role` | 122 (iam.py) | 56 | none (Floci's `UpdateRole` answer: `optional: [KeyError]`) |
| `EC2::VPC`, `Subnet`, `SecurityGroup`, `SecurityGroupIngress` | 307 (ec2.py) | 56 + 49 + 43 + 80 | `list.params` (`by_ids`, `by_owner`, `children_of` on the server), `fail`; creates `wait` for `available` |
| **total** | **771** | **498**, no hook | |

Differences, all inside what the tests pin: a budget's identity (`Id`, from
its name) is known at plan, as for every mapped derived type; a VPC's DNS
attributes and a subnet's `MapPublicIpOnLaunch` are set after create
whenever the program sets them (the Python skipped a value equal to the
default); VPCs and subnets are waited `available` before those calls.

Known small differences, all inside what the tests pin:

- S3 tags step: the unset call runs only when the current set is non-empty
  (the Python called `DeleteBucketTagging` unconditionally).
- SQS `RedrivePolicy` removed is sent as `""` (`cleared`), as before.
- `returns_existing` reads only the named calls, not the whole read.

## Proposals summary

1. Format 1 as above; additive changes stay format 1, meaning changes bump.
2. `Identify PLAN` from `create.identifier` when it needs no create response.
3. `wait` construct for eventual consistency and status polling (done, format 1,
   with Lambda: m2-lambda.md).
4. Done: `list.params` (server-side `by_ids`, `by_owner`, `children_of`),
   `where` for the default VPC/group, `fail`; every native type is a mapping.
5. Hooks small and reusable; anything bigger stays a hand-written driver.
6. Drafting from CloudFormation handlers only from Apache-2.0 repositories,
   recorded in `mappings/SOURCES.md` (repo, commit, files, licence).
