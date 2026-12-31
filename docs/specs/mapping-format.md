# Native mapping format, version 1: specification

Status: normative for `format: 1`, as served by the Python interpreter
(`buldoz_aws.native`, provider 12-2026). Design notes and history:
[m2-native-mapping.md](../plan/m2-native-mapping.md). Machine-readable parts:
[`mapping.schema.json`](../../packages/buldoz-aws/src/buldoz_aws/native/mapping.schema.json)
(structure) and the conformance vectors under
[`conformance/mapping-vectors/`](../../conformance/mapping-vectors) (behaviour).

The key words MUST, MUST NOT, SHOULD and MAY are used as in RFC 2119. "The Python
driver" means `MappedDriver` (`native/driver.py`, `native/expr.py`,
`native/hooks.py`) with botocore 1.44, jmespath 1.1.0, PyYAML 6. Where this text and
a vector disagree, the vector is the reference and the text is a bug; where the
Python driver depends on an accident of Python or botocore, the text says so and
lists it under [◆ Open](#18-open-items).

Contents: 1 Scope · 2 Layers · 3 Documents · 4 Top-level keys and versioning ·
5 Values · 6 Expressions and functions · 7 Value shapes (the SDK boundary) ·
8 Evaluation context · 9 Calls · 10 Operations · 11 Update read-back and `settle`
(shell) · 12 Codecs · 13 Hooks · 14 Errors · 15 Pagination · 16 SDK-dependent rules ·
17 Conformance · 18 Open items

---

## 1. Scope

A mapping file describes how one registry resource type (CloudFormation-shaped
properties, `aws:AWS::<Service>::<Name>`) is created, read, updated, tagged, listed
and deleted through one AWS service's API. An interpreter turns operations on the
type into a sequence of SDK calls and turns the answers back into properties. The
format is data, with no code: beyond JMESPath it extends only through a closed list of
functions, codecs and named hooks.

An implementation is conformant when it passes every vector of
`conformance/mapping-vectors/` (§ 17). Today 18 types are mapped:

| Service | Types |
|---|---|
| SQS, SNS, Logs, SecretsManager, KMS, S3, Budgets, CodeBuild, Scheduler | Queue, Topic, LogGroup, Secret, Key, Bucket, Budget, Project, Schedule |
| IAM | ManagedPolicy, Role |
| Lambda | Function, EventSourceMapping, Permission |
| EC2 | VPC, Subnet, SecurityGroup, SecurityGroupIngress |

## 2. Layers

Two layers take part in an operation; vectors pin both, separately.

- **Interpreter** (this format): `create`, `plan_identifier`, `read`, `update`,
  `update_step`, `delete`, `delete_step`, `tag`, `untag`, `list`, `list_by_owner`,
  `read_many`, `children`, `find_by_natural_key`. It sees the registry only through
  a few facts: the tag property, composite steps, defaults, create-only and
  write-only properties, `observe.lag` (vector field `registry`).
- **Provider shell** (`cloud.py` `AwsCloud`, not part of the format): read after
  write, create-only refusal (`CreateOnly`), change detection with the registry's
  normalizers, the update read-back and `settle` (§ 11), `list_by_owner` from the
  Tagging API's index (`list.owned`, § 10.8). Vectors of operations `apply_update`
  and `list_by_owner_indexed` exercise it; an implementation that only ports the
  interpreter MAY skip them.

## 3. Documents

- A mapping is a YAML file `mappings/AWS/<Service>/<Name>.yaml`; its `type` MUST be
  `aws:AWS::<Service>::<Name>`. One file per type; a type mapped twice is an error.
- Loading: YAML 1.1 as PyYAML `safe_load` reads it: anchors, aliases and merge keys
  (`<<: *x`) resolved; plain scalars typed by YAML 1.1 rules (`yes`/`no`/`on`/`off`
  are booleans, `1_000` an integer). Mappings MUST NOT contain YAML timestamps or
  other non-JSON values (no file does; the digest below would fail).
- The loaded document is a JSON value. Its **digest** is the sha256 of its canonical
  JSON: keys sorted, separators `,` and `:` without spaces, UTF-8, non-ASCII
  characters unescaped, numbers as Python's `json.dumps` writes them. Each vector
  carries the digest of the mapping it was recorded against, so an implementation
  checks its YAML loading against the Python one (and a mapping changed since
  recording is reported).
- Keys starting with `x-` are free (anchors, notes) and have no meaning.
- Load-time checks (an implementation MUST refuse the file): the JSON Schema
  (draft 2020-12, closed: unknown keys refused), `format == 1`, codec names (§ 12),
  hook names (§ 13), `list.params` selectors among `by_ids`, `by_owner`,
  `children_of`, and every JMESPath expression compiling (every `$…` value and
  `${…}` template piece outside `codecs`, every `items`).

## 4. Top-level keys and versioning

| Key | Required | Meaning |
|---|---|---|
| `format` | yes | `1` |
| `type` | yes | registry type name |
| `service` | yes | botocore service name (`sqs`, `lambda`, `iam`…) of the calls; a call MAY name another (`service`) |
| `codecs` | | property → codec name (§ 12) |
| `errors` | | AWS error code → class, for every call of the type (§ 14) |
| `gone` | | error codes meaning the object itself is gone, as opposed to an unset sub-resource (§ 9.4) |
| `let` | | name → value, evaluated in order once `id` is known (§ 8) |
| `natural_key` | | expressions over properties compared for `find_by_natural_key` (§ 10.10) |
| `create` | yes | § 10.1 |
| `read` | yes | § 10.3 |
| `update` | | ordered update entries, § 10.4 |
| `settle` | | `{reads, every}`, shell read-back, § 11 |
| `delete` | yes | call(s), § 10.6 |
| `delete_steps` | | step name → call(s), § 10.6 |
| `tags` | | `{tag, untag}` or `{replace, clear}`, § 10.7 |
| `list` | | § 10.8 |
| `lookup` | | § 10.10 |

**Versioning.** `format` is `1`; an interpreter refuses any other value. Constructs
added after the first release are additive and keep `format: 1`: `call.wait`,
`call.fail`, `call.retry` deadline cut, top-level `settle`, `create.returns_existing.before`,
`list.unreadable`, `lookup`, `natural_key`, `inline_zip`/`sha256_base64`/`truncate`/`number`
functions; then `list.tag_reads`, `list.owned`, update entries' `key`, a call list as
`create.call`'s value in the schema (the text always allowed one) and the `iam_json` function;
then `call.retry.message` and `wait.in_row`; then the `get_ci` function; then `for_each.values`, the `split`
function and `create.generated` (batch G1: types Cloud Control cannot serve, docs/plan/aws-coverage.md). (The task that produced this document called them "1.1"; no such version
string exists, see ◆ O-1.) Because the schema is closed, an older interpreter refuses
a file using a key it does not know rather than ignoring it. A change of meaning of an
existing construct would bump to `format: 2`.

## 5. Values

Every place that takes a value (call `params`, `identifier`, `read.properties`,
`let`, `cleared`, `match`, `fail.code`…) is evaluated against a context object
(§ 8) by these rules, applied recursively:

| Form | Result |
|---|---|
| string starting with `$$` | the string without its first `$` (literal; templates disabled too: `"$${a}"` → `"${a}"`) |
| string starting with `$` | the JMESPath expression after the `$`, searched over the context (§ 6) |
| other string containing `${` | a template, see below |
| other string | itself (`"a$b"` stays `"a$b"`) |
| object with exactly one key `$pack` | the pack, see below |
| other object | each member evaluated; members evaluating to `null` are **dropped**; an object all of whose members were dropped is `null`; the empty object literal `{}` stays `{}` |
| array | each item evaluated; `null` items dropped; never `null` (all dropped: `[]`) |
| number, boolean, `null` | itself |

Consequences an implementation MUST reproduce:

- A parameter whose value is `null` is not sent; an optional structure whose members
  are all unset disappears. `false`, `0`, `""`, `[]` and `{}` are values and are
  sent.
- Dropping happens on the mapping's own literal structure only. A value produced
  by an expression is taken whole (an expression yielding `{"a": null}` keeps it;
  use `compact()` to drop).
- **Templates.** The pieces `${expr}` are found with the regular expression
  `\$\{([^}]+)\}` (so an expression in a template cannot contain `}`). Each piece is
  searched; if any piece is `null`, the whole value is `null`. Otherwise the pieces
  are converted to text and concatenated with the literal text around them. Text
  conversion: a string is itself, an integer its decimal digits. Other types are
  written as Python's `str()` does (◆ O-2); mappings only template strings and
  integers.
- **`$pack: [P…]`** yields an object of the *wire* values (§ 8, `wire`) of the
  listed properties that are present and not `null`, in list order. With no wire
  values in scope (any operation but create and update) it yields `{}`. The result
  is never `null`, so `Attributes: {$pack: […]}` with nothing set sends
  `Attributes: {}`. A `$pack` key beside other keys is an ordinary member.

## 6. Expressions and functions

Expressions are [JMESPath](https://jmespath.org/specification.html) as implemented by
jmespath-python 1.1.0, including its built-in functions (`merge`, `contains`,
`starts_with`, `sort`, `to_string`, `length`, `join`…), plus the functions below.
JMESPath truthiness applies to `||`, `&&`, `!` and filters: `null`, `false`, `""`,
`[]`, `{}` are false; `0` is true. Two traps mappings rely on: literals need
backticks (`` `true` ``, `` `{}` ``), and `!a.b` parses as `(!a).b` (write `!(a.b)`).

Where this format takes a condition (`when`, `until`, `fail_if`, `fail.if`,
`absent_if`, `where`, `omit.unless`, `returns_existing.before`), the value is
**truthy** when it is not `null`, `""`, `[]`, `{}` or `false` (so `0` is true): the
same as JMESPath truthiness.

### 6.1 Added functions (21)

All accept `null` where noted and return `null` for it. "Any" means the argument is
not type-checked by JMESPath; a type the function cannot handle is a runtime failure
(§ 14.4). `values.json` pins each with an example.

| Function | Semantics | Edge cases |
|---|---|---|
| `tag_list(v)` | tags as `[{Key, Value}]` sorted by key. `v`: a map (values converted to text, `null` → `""`) or a list of `{Key, Value}` (missing/`null` `Value` → `""`) | `null`, `""`, `[]`, `{}` → `[]` |
| `tag_map(v)` | the same tags as a map `{key: value}` | empty → `{}`; list items without `Key` fail |
| `kv_list(v, k, val)` | as `tag_list` with member names `k`, `val` in the output (KMS `TagKey`/`TagValue`, CodeBuild `key`/`value`) | a list input is read with `Key`/`Value` names (◆ O-3) |
| `kv_map(v, k, val)` | list of `{k, val}` → map | missing value → `""` |
| `json_encode(v)` | JSON text: members in insertion order, separators `", "` and `": "`, non-ASCII escaped as `\uXXXX` (lowercase hex) | `null` → `null`; numbers as § 7.3 |
| `json_decode(v)` | a string parsed as JSON | `""` and `null` → `null`; a non-string is returned as is; invalid JSON fails |
| `iam_json(v)` | an IAM policy document as IAM answers it: as the codec `iam_json` decodes (§ 12), for documents read inside a call's result (IAM `GetRolePolicy`) | `null` → `null`; an object passes |
| `get_ci(o, name)` | the member `name` of object `o`, names compared ignoring ASCII case (IAM condition key names are case-insensitive: Lambda answers `AWS:SourceArn`, other implementations `aws:SourceArn`) | an exact match wins, else the first member in order matching ignoring case; none, or `o` `null` → `null`; a non-object `o` fails |
| `epoch(v)` | seconds since the Unix epoch, a float: a timestamp, a number, or a numeric string | `""`/`null` → `null`; a non-numeric string fails |
| `epoch_ms(v)` | `v / 1000` (a float) for a number of milliseconds | `null` → `null`; a string fails |
| `when(c, v)` | `v` when `c` is truthy, else `null` | `when(0, x)` → `x` |
| `nonempty(v)` | `null` for `""`, `[]`, `{}`, else `v` | keeps `0` and `false` |
| `to_bool(v)` | Python `bool(v)`: false for `null`, `false`, `0`, `""`, `[]`, `{}` | `to_bool('false')` is **true** |
| `last_segment(s, sep)` | the text after the last `sep`, ignoring trailing separators | no `sep`: `s`; `null` → `null`; non-string `s` fails (◆ O-4 for multi-character `sep`) |
| `remove_suffix(s, suf)` | `s` without the suffix `suf` when it ends with it | `null` → `null` |
| `split(s, sep)` | the pieces of `s` between each `sep`, as Python's `str.split(sep)` (an identifier built from several values: an SQS policy's queue URLs) | `null` → `null`; `""` → `[""]`; an empty `sep` fails |
| `number(v)` | a number from a number or numeric string; a whole value becomes an integer (`"20.0"` → `20`), else a float | `""`/`null` → `null`; `"1e3"` → `1000`; non-numeric fails (◆ O-5) |
| `truncate(s, n)` | the first `n` characters (Unicode code points) | `null` → `null` |
| `compact(v)` | `v` without `null` object members, recursively (through arrays too); `null` array items are kept | |
| `inline_zip(runtime, source)` | CloudFormation's inline `Code.ZipFile`: a zip (bytes) holding `source` (UTF-8) as `index.py` when `runtime` starts with `python`, else `index.js`. Byte-exact: one entry, stored (no compression), timestamp 1980-01-01 00:00:00, created on Unix (`create_system` 3) with mode `0100644` in the external attributes, as Python's `zipfile` writes it | `source` `null` → `null`; `runtime` `null` → `index.js` |
| `sha256_base64(v)` | base64 (standard alphabet, padded) of the SHA-256 of bytes, or of a string's UTF-8 | `null` → `null` (◆ O-6) |

The byte-exact zip matters: Lambda compares `CodeSha256` with `sha256_base64` of
the same bytes to decide whether code changed. `values.json` carries the expected
bytes.

## 7. Value shapes (the SDK boundary)

Expressions see SDK requests and responses as JSON-like values. An implementation
MUST present AWS answers to expressions in exactly these shapes, whatever its SDK
does on the wire. The vectors write them in the **vector value model**: JSON, plus
`{"$timestamp": "<ISO-8601 UTC, Z, fractional seconds only when non-zero>"}` and
`{"$bytes": "<base64>"}`.

### 7.1 Responses

- A response is the operation's output structure with the API model's member names
  (`QueueUrl`, `Attributes`, camelCase for CodeBuild…), whatever the protocol
  (query/XML, JSON, REST-JSON, REST-XML, CBOR). Members absent from the answer are
  **absent**, never `null`. Lists and maps the service left out are absent, not empty.
- `ResponseMetadata` (and any other SDK bookkeeping) is removed from a call's result
  (the value bound by `as` / `out`). Exception: on a non-paginated call with `items`,
  `items` is searched over the response including `ResponseMetadata` (◆ O-7).
- **Timestamps** (`timestamp` shapes: `CreatedDate`, `LastModified`…) are opaque
  timestamp values, timezone-aware. They are truthy; `epoch()` turns them into
  seconds; passed unchanged into a request parameter they are sent back as the same
  instant. Any other use (comparison, `to_string`, `sort`, templates) is undefined
  (◆ O-8). Timestamps that a service sends as numbers or strings inside string
  members (SQS `CreatedTimestamp`, a string of epoch seconds) are strings.
- **Blobs** (`blob` shapes) are byte strings. No mapped operation answers one today;
  requests carry them (`Code.ZipFile` from `inline_zip`).
- **Numbers**: `integer`/`long` members are integers; `double`/`float` members are
  numbers the way the protocol carries them (JSON protocols: as written, so `80`
  and `80.0` may both appear; XML protocols: floats). Vectors compare numbers by
  value (§ 17.3). Use `number()` to normalize a string or float amount.
- **Booleans** are booleans. Strings carrying booleans (`"true"`, SQS/SNS
  attributes) stay strings: codecs (§ 12) convert them.
- **IAM policy documents** (members of shape `policyDocumentType`:
  `AssumeRolePolicyDocument`, `PolicyVersion.Document`…) arrive URL-encoded JSON text
  on the wire; expressions MUST see them **decoded to a JSON object** (botocore's
  `json_decode_policies` handler does it). Other services' policy strings (KMS
  `GetKeyPolicy`, Lambda `GetPolicy`, SQS `Policy`) stay JSON text.

### 7.2 Requests

- `params` are passed to the SDK as the evaluated value: an object of member names,
  `null` members already dropped (§ 5). The SDK serializes them for the protocol.
- Before sending, the SDK MUST validate them against the operation's input shape as
  botocore's `ParamValidator` does: unknown members, missing required members, the
  type of each value, and the `min` constraint (string length, list length, numeric
  value). It does not check `max`, `pattern` or `enum`. A failure is the SDK error
  `ParamValidationError` (§ 14.3), raised before anything is sent; mappings rely on it
  (`errors: {ParamValidationError: NotFound}`: an identifier that cannot be one).
- Idempotency tokens (members with the `idempotencyToken` trait: Secrets Manager
  `ClientRequestToken`, Scheduler `ClientToken`) the mapping does not set are filled
  by the SDK with a random UUID v4. Vectors record parameters **before** that filling.

### 7.3 Text forms

Where the format turns a value into text (`json_encode`, codecs `json`, `iam_json`,
`json_string`, templates), numbers are written as Python writes them: integers in
decimal, floats in shortest round-trip form with Python's conventions (`20.5`,
`80.0`, `1e-05`, `1e+16`), and JSON object members in insertion order unless sorted.
Insertion order of an object is the order of the input: the order of the properties
as the engine sends them (vector `input` order), of the mapping's keys, or of the
service's answer. An implementation MUST preserve object member order end to end
(◆ O-9).

## 8. Evaluation context

The context is an object; names are its top-level members. `instance` is always
present.

| Name | Bound in | Value |
|---|---|---|
| `instance` | every evaluation | `{partition, account, region, …}` of the instance; `partition` defaults to `"aws"` |
| `props` | create; update entries; `omit.unless`; `plan_identifier` | create: the desired properties after `omit`, `null`s removed. Update entry: `current` with the changes over it (defaults applied) |
| `wire` | create; update entries | `props` (create) or the changed properties (update) through the codecs; a cleared property as its `cleared` value |
| `tags`, `tags_kv` | create; `tag`; whole-set `untag` | the wanted tags as a map, and as `[{Key, Value}]` sorted by key. Create: `null` when there are none (also for an empty map) |
| `client_token` | create | the engine's idempotency token, or `null` |
| `out` | create (after the create call), `lookup`, `fail.if`, `absent_if` (call without `as`), `wait` | the call's result (create, lookup: the result of the last call of the list) |
| `id` | everywhere once the identifier is known (read, update, delete, tags, after_create, `returns_existing`) | the identifier object |
| `<let name>` | wherever `id` is bound (not in create's own calls, not in `plan_identifier`) | the `let` values, evaluated in declaration order (each sees the earlier ones) |
| `<as name>` | after a call with `as` in the same call list | that call's result (`null` if its `when` was false or it was `optional` and unset) |
| `current` | update entries | the observed properties (`update`'s `current`) |
| `patch` | update entries | the effective changed values: defaults and `cleared` applied |
| `name`, `value` | `per_property` | the property and its wire value |
| `item` | `add`/`remove`, `for_each`, `list` | one item |
| `items` | `for_each` with `batch` | one page of items |
| `poll` | `wait` | the last poll's result, `null` on NotFound |
| `keys` | `untag` (incremental) | the tag keys to remove |
| `key` | `lookup` | the natural key looked up (an object of properties) |
| `ids`, `tags`, `parent_id` | `list` with a selector (§ 10.8) | the selector's argument |

Bindings by `as` are made in the context of the operation in progress: later calls
of the same list and the operation's final evaluations (identifier, properties)
see them. A name bound by `as` shadows a context name of the same spelling.

## 9. Calls

A call list (`calls`) is one call object or an array run in order. A call object has
exactly one of `op` (an API operation, botocore model name, e.g. `CreateQueue`) or
`hook` (§ 13).

### 9.1 Running one call

For a call `C` with context `E`:

1. **`when`**: present and not truthy → the call is skipped; its result is `null`.
2. **`hook`**: the named hook runs with `E` and `args`; its return value is the
   result.
3. **`for_each: {op, service?, params?, items}`** or **`for_each: {values}`**: a
   list call or an evaluated array (§ 9.5). For each
   page of its items, in order:
   - without `batch`: for each item, `C` runs once (step 4) with `item` bound;
     result entry `{item, out}`;
   - with `batch: true`: if the page is not empty, `C` runs once with `items` bound
     to the page; result entry `{items, out}`.

   The result is the array of entries. Pages are fetched lazily: the calls for the
   items of page *n* are made before page *n+1* is requested.
4. **Once**: evaluate `params` (missing or `null` → `{}`), invoke (§ 9.2) with retry
   (§ 9.3), then the checks (§ 9.4) in the order `fail`, `match`, `absent_if`.
5. **`wait`**: if present, poll (§ 9.6).
6. In a call list, if `C` has `as`, bind its result under that name.

The result of a call list is the result of its last call.

### 9.2 Invoking

The SDK operation `op` of service `service` (the call's, else the mapping's) is
called with the parameters, for the instance's region.

- Without `items`: the result is the response (§ 7.1).
- With `items` (a JMESPath expression): if the operation has a paginator (§ 15),
  every page is requested and `items` is searched on each page; the results (`null`
  counts as `[]`) are concatenated in page order. `page_size` sets the paginator's
  page size (the operation's limit parameter, § 15). Without a paginator, `items` is
  searched once over the response, `null` → `[]`.
- A failure is an error with a class and a code (§ 14). Then:
  - **`optional`**: if the call has `optional` (an array, possibly empty) and the
    error's code is in it, or its class (before any remap) is `NotFound` and its code
    is not in the mapping's `gone`, the call's result is `null` (the sub-resource is
    not configured), and the checks of § 9.4 still run on `null` (◆ O-10).
  - otherwise the error is **remapped** (§ 14.2) and raised.

### 9.3 `retry`

`retry: {classes, attempts = 5, delay = 0.5, max_delay = 8, message}`. When the invocation
fails with a class (after remapping) in `classes`, it is made again after sleeping
`delay` seconds; the delay then doubles, capped at `max_delay`. With `message`, only
a failure whose message contains that text (case-insensitive) is: one code meaning
several things (Scheduler's `ValidationException` for a role IAM has not propagated
yet, among other invalid inputs). The error is raised
instead when it was the last of `attempts`, or when the engine's deadline is set
and `now + delay` would pass it (§ 9.7). `retry_after` hints in errors are not used.
Example (`IAM/ManagedPolicy/create-attach-retry`): sleeps `0.5, 1.0`;
(`Scheduler/Schedule/create-role-propagating`): sleeps `1, 2, 4`, then the create goes through.

### 9.4 Checks

- **`fail: {if, class = Invalid, code = "Unexpected", classify, message}`**: `if`
  is evaluated with `out` bound to the result. Truthy → the call fails with `code`
  (evaluated, converted to text), the class `class`, or with `classify: true` the
  class the provider's table gives `code` (§ 14.1, no HTTP status), and `message`
  (evaluated; default non-normative).
- **`match: {field: value…}`**: the result must be an array of objects; `match` is
  evaluated (§ 5) and the first item whose every listed field equals the value is
  the result. None → NotFound with code `not_found` (default `"NotFound"`). The
  criteria object follows § 5: a criterion evaluating to `null` is dropped, and an
  empty criteria object matches the first item (◆ O-11). Equality is JSON equality
  (◆ O-12).
- **`absent_if`**: evaluated when the result is not `null`, with the result bound
  under the call's `as` name if it has one, else as `out`. Truthy → NotFound with
  code `not_found` (the object is gone though the API still answers: pending
  deletion, deleted state, AWS-managed).

### 9.5 `for_each` sources

`for_each` names a list call (`op`, `service`, `params`, `items`). Its `params` are
evaluated in the call's context; it is paginated when the operation has a paginator
(no `page_size`), else called once and `items` searched over the whole response. Its
errors are remapped with the mapping's `errors` only (the source has no `errors`, no
`optional`, no `retry`).

Or `for_each: {values}` (and none of the list call's keys): `values` is evaluated in
the call's context and is the one page, no call made — the objects a mapping already
knows (an SQS queue policy sets the `Policy` of each queue it names). `null` is an
empty page; a value that is not an array fails (`Fatal`/`TypeError`).

### 9.6 `wait`

`wait: {call, until, fail_if, fail_class = Invalid, code = "WaitFailed", message,
delay = 1, max_delay = 5, in_row = 1, timeout = 300}` follows a successful API call (never a hook
or a `for_each`: the schema refuses both). The scope is the call's context plus
`out` and, if the call has `as`, that name, both bound to the call's result.

```
deadline = now + timeout; if the engine deadline (§ 9.7) is earlier, deadline = it
every = delay; held = 0
loop:
    poll = once(wait.call)          # § 9.1 step 4: params, retry, fail/match/absent_if;
                                     # its when, as, hook, for_each, wait are ignored
           NotFound → poll = null
           Throttled, Transient → no answer:          # ◆ (real AWS 12-19)
               held = 0; pause = max(delay, the error's retry_after); delay = min(delay × 2, max_delay)
               if now + pause > deadline: fail OperationInProgress, code "WaitTimeout"
               sleep(pause); next loop (fail_if and until are not evaluated)
           other errors are raised
    if fail_if is truthy: fail with fail_class, code (evaluated, or "WaitFailed"), message
    if until is truthy:
        held += 1; if held >= in_row: done
        pause = every
    else:
        held = 0; pause = delay; delay = min(delay × 2, max_delay)
    if now + pause > deadline: fail OperationInProgress, code "WaitTimeout"
    sleep(pause)
```

`in_row` is for an API whose replicas answer the old and the new state in turn for a
while: one poll showing the change proves nothing (Secrets Manager's `DescribeSecret`
right after a forced `DeleteSecret`, real AWS 12-19). Example
(`SecretsManager/Secret/delete-wait-in-row`): gone, there again, then gone 5 times:
sleeps `2, 2, 2, 2, 2, 2`.

◆ (real AWS, run of 12-19) A poll answered `Throttled` or `Transient` is no answer,
polled again rather than raised: the call the wait follows succeeded, so its object
exists, and a create failing `Throttled` tells the engine that nothing was made (engine
05 § Executor details): its re-sent create meets the object. Lambda's shared
control-plane quota throttled an event source mapping's `GetEventSourceMapping` poll;
the re-sent `CreateEventSourceMapping` answered ResourceConflictException "already
exists". Out of time while unanswered, the wait fails `WaitTimeout` (the outcome is
unknown: the engine looks for the object before sending again). Examples
(`Lambda/EventSourceMapping/create-poll-throttled`: a 429 then a 500, sleeps `1, 2`;
`delete-wait-throttled-timeout`). A poll call's own `retry` still runs first (`once`).
Before this, both errors were raised: a mapping file means the same, only an
unanswered poll waits longer.

The first poll is immediate; `fail_if` is checked before `until`. "Until gone" is
written `until: $!poll`. A `fail_if` failure during `create` makes the create roll
back (§ 10.1). Example (`SecretsManager/Secret/delete-wait-timeout`, timeout 60):
sleeps `2, 4, 5 × 10`, then WaitTimeout.

### 9.7 The engine's deadline

An operation MAY run under the engine's deadline for the call (engine 05 § apply).
Waits and retries stop **1 second before** it (the margin leaves the answer time to
arrive): a wait fails `OperationInProgress`/`WaitTimeout` rather than sleep past it,
a retry raises the last error. Vectors give it as `input.deadline` (seconds after the
operation's start).

## 10. Operations

### 10.1 `create`

```yaml
create:
  omit: [{props: [FifoQueue, ContentBasedDeduplication], unless: $props.FifoQueue}]
  call: …            # call(s)
  identifier: {QueueUrl: $out.QueueUrl}
  returns_existing: {code: QueueAlreadyExists, read: [t], before: …}
  generated: {SecretAccessKey: $k.AccessKey.SecretAccessKey}   # IAM AccessKey
```

Inputs: desired properties (the tag property removed by the shell), tags (map or
none), client token.

1. **`omit`**: for each rule in order, if `unless` (evaluated over `{props}` only, no
   `instance`) is not truthy, its `props` are removed from the properties (SQS/SNS
   refuse `FifoQueue: false` on standard queues/topics).
2. Properties whose value is `null` are removed. `wire` = each property through its
   codec. The context: `instance`, `props`, `wire`, `tags`, `tags_kv`,
   `client_token`, and the pack source (`wire`).
3. **`returns_existing.before`** (truthy): the existing-object check (step 6) runs now,
   with the identifier evaluated without `out`.
4. The `call` list runs; `out` = its result. A failure whose origin is a `wait`'s
   `fail_if` **rolls back**: `out` is bound to the result of the call that waited, the
   identifier is evaluated, and `delete` (§ 10.6) runs. A NotFound from the delete or
   a successful delete → the original error is raised; another delete failure → the
   original class and code, with a message naming the object left behind.
5. The **identifier** is evaluated (with `out` and the `as` bindings).
6. **`returns_existing`** without `before`: the create API answers success with an
   existing object of the same name (SQS `CreateQueue`, SNS `CreateTopic`). The
   wanted ownership markers are the tags whose key starts with `buldoz:`; with none,
   nothing is checked. Otherwise the read calls whose `as` is listed in `read` run
   (in `read.calls` order, context `id`, lets), the tag property is evaluated from
   `read.properties` and read as a tag map; if any wanted marker differs, the create
   fails `AlreadyExists` with code `code` (default `"AlreadyExists"`). With `before`:
   a read failing NotFound or Forbidden passes (the create makes it, or answers for
   another account's object); with no wanted markers the check fails whenever the
   object exists. (S3 `CreateBucket` in us-east-1 answers success on an existing
   bucket and rewrites its tags, so the check must come first.)
7. **`after_create`** entries (non-composite types only): for each update entry with
   `after_create: true`, in order, the covered properties that are set (not `null`) run
   the entry (§ 10.4) in mode *create*, with `current = {}`.

Result: the identifier.

**`generated`** (operation `create_generated`): read-only sensitive properties that only
the create answers and no read gives back (IAM `CreateAccessKey`'s `SecretAccessKey`).
After step 7, each member is evaluated in the create's final context (`out`, the `as`
bindings); members evaluating to `null` are left out. The result is the pair
`{identifier, generated}`; `create` alone returns the identifier and never evaluates
`generated`. The provider shell adds the values to the create's answer, where the SDK
marks them sensitive (the registry's `sensitive` + `read_only`: a generated secret) and the
engine seals them (engine 15 § Storage classes); an implementation never logs them. A read
leaves them out (the mapping's `read.properties` does not name them). Example
(`IAM/AccessKey/create-generated`).

### 10.2 `plan_identifier`

The identifier evaluated over `{instance, props}` (desired properties as given: no
`omit`, `null`s kept, no lets). It is returned when every key of `create.identifier` is
present and not `null`; otherwise `null` (the identity is known only after create).

### 10.3 `read`

```yaml
read:
  calls: [{op: GetQueueAttributes, params: {…}, as: q}, {op: ListQueueTags, …, as: t}]
  identifier: {QueueUrl: $id.QueueUrl}
  unpack: {from: $q.Attributes, props: [DelaySeconds, …]}
  properties: {QueueName: $last_segment(id.QueueUrl, '/'), Tags: $tag_list(t.Tags)}
  created_at: $epoch(q.Attributes.CreatedTimestamp)
```

1. Context: `instance`, `id`, then the lets; the calls run in order (§ 9).
2. Properties: `unpack` copies the listed keys present in the `from` object; then each
   `properties` member is evaluated (later wins over `unpack`; members evaluating to
   `null` are not dropped yet).
3. Each property is decoded by its codec (§ 12); then properties whose value is `null`
   are removed (absent = unset). `""`, `[]`, `{}` stay.
4. The result is `{identifier, properties, created_at}`: `identifier` evaluated from
   `read.identifier`, `created_at` from `read.created_at` (seconds since the epoch, or
   `null` when absent).

Any error of a call (after `optional`, § 9.2) is the read's error: a NotFound means
the object does not exist.

### 10.4 `update` entries

`update` is an ordered array of entries. Each has `covers` (properties) and one of:
`call` (with optional `unset`, `cleared`, `per_property`) or `add` + `remove` (one
covered property, a collection).

**Operation `update(identifier, patch, current)`.** `patch`: the changed properties,
`null` meaning "back to the default"; `current`: the observed object.

- If a patch key is covered by no entry, the update fails `Invalid`/`NotUpdatable`
  before any call (the registry should have made it create-only; the shell refuses
  create-only changes first, as `Invalid`/`CreateOnly`, § 11).
- Each entry, in declared order, runs for its covered keys present in the patch
  (taken in `covers` order), in mode *update*.

**Running an entry** (modes *update*, *step*, *create*) for `changes`:

```
props = copy of current properties; effective = {}; wire = {}
base = {instance, id, lets…, current}
for key, value in changes:
    if value is null and mode is update: value = registry default of key (may be null)
    props[key] = value
    if value is null and the entry has `cleared`:
        raw = cleared[key] if cleared is an object else cleared    # missing key → null
        effective[key] = wire[key] = evaluate(raw, base)           # not encoded
    else:
        effective[key] = value; wire[key] = encode(key, value)
context = base + {props, patch: effective, wire, pack source: wire}
```

Then:

1. **`add`/`remove`**: `want` = items of `props[key]`, `have` = items of `current[key]`
   (missing → `[]`), each keyed by itself (strings, numbers, booleans) or by its
   JSON text with sorted keys (objects). `remove` runs once per key in `have` not in
   `want`, then `add` once per key in `want` not in `have`, each in ascending key
   order, with `item` bound (◆ O-13). With the entry's **`key`** (an expression over
   `item`), items are keyed by its value instead, and `add` also runs for a key in
   both whose item differs (JSON equality): an upsert, for APIs that replace by name
   (IAM `PutRolePolicy`), with no `remove` before it.
2. **`per_property`**: `call` runs once per changed key (in `changes` order) with
   `name` and `value` (its wire value).
3. Otherwise, if every `effective` value is empty (`null`, `""`, `[]`, `{}`) and the
   entry has `unset` or the mode is not *update*: `unset` runs if the entry has one and
   some changed key has a non-empty current value, or, in mode *step*, the entry
   declares its own `settle` (its reads trail its writes: `current` cannot tell the
   sub-resource is already gone; S3 lifecycle rules, runs of 12-23: the read before the
   reset answered none up to 2 min after the put, DeleteBucketLifecycle was never sent
   and the rules stayed); nothing else runs.
4. Otherwise `call` runs.

So in mode *update* an entry without `unset` sends its `call` even when the values are
empty (the API's way to clear), and in modes *step*/*create* an all-empty change
sends nothing unless there is something to unset.

**Operation `update_step(identifier, step, props, current)`** (composite types,
registry `steps`): the step must exist (else `Invalid`/`UnknownStep`). `props` holds the
step's full desired values; a covered property of the step that is absent counts as
`null` (reset; no default substitution). If the tag property is among `props` and the
mapping's tags are whole-set (`replace`/`clear`), its value becomes the whole set (§
10.7: current tags with the wanted ones over them, `aws:` keys dropped) as
`[{Key, Value}]`. Each entry runs, in order, for its covered keys belonging to the
step, in mode *step*.

Result of `update` and `update_step`: `null`.

### 10.5 `after_create`

See § 10.1 step 7. Only set values run, so an entry never unsets at create.

### 10.6 `delete`, `delete_steps`

`delete` runs with `instance`, `id`, lets. A NotFound is the engine's "already gone";
the interpreter raises it like any error. `delete_step(identifier, step)` runs
`delete_steps[step]` the same way (unknown step: `Invalid`/`UnknownStep`); S3's
`empty` step lists object versions and deletes them in batches (`for_each` + `batch`),
failing through `fail` when a batch reports errors. Result: `null`.

### 10.7 Tags

Which property holds tags is the registry's `tag_property`; a type without `tags`
fails `tag`/`untag` with `Invalid`/`TagsUnsupported`.

- Incremental (`tag` + `untag`): `tag(identifier, tags)` runs `tag` with `tags` (map)
  and `tags_kv`; `untag(identifier, keys)` runs `untag` with `keys`.
- Whole-set (`replace` + `clear`, e.g. S3 `PutBucketTagging`, CodeBuild
  `UpdateProject`): the object is first read (§ 10.3) and its tag property taken as a
  map. `tag`: the set is the current tags with the wanted ones over them; `untag`: the
  current tags minus `keys`. In both, keys starting with `aws:` are dropped (no
  caller may write them). A non-empty set runs `replace` with `tags`/`tags_kv`; an empty
  one (untag) runs `clear`.

### 10.8 `list` and selectors

```yaml
list:
  call: {op: ListQueues, items: QueueUrls, page_size: 1000}
  identifier: {QueueUrl: $item}          # or  as: <read call name>
  items: …  where: …  created_at: …  unreadable: [t]  tag_reads: [t]
  params: {by_ids: {…}, by_owner: {…}, children_of: {…}}
  owned: {resource_type: sqs, call: …, identifier: …}   # provider shell, below
```

`list` (all objects), `list_by_owner(tags)`, `read_many(identifiers)` and
`children(parent_id)`:

1. The call is `list.call`; for a selector served by `list.params.<selector>`, those
   params are merged over the call's own (shallow, selector wins), and the context
   holds `ids` (the identifiers), `tags` or `parent_id`. The call runs as in § 9 (it
   may be a `for_each`).
2. `list.items`, if present, is searched over the call's result (a batched
   `for_each`'s `[].out[]`).
3. For each item, in order, with `item` bound: `where` not truthy → skipped. Then:
   - **`identifier`** mode: the identifier is evaluated and the object fully read.
   - **`as`** (seed) mode: the item *is* the result of the read call bound under that
     name: the context gets it, `id` is evaluated from `read.identifier`, the lets, and
     the other read calls run (the seeded one is skipped); properties as § 10.3.
   - A NotFound skips the item (gone between list and read). A Forbidden skips it when
     `unreadable` is declared and the object is not *marked*: the read calls named in
     `unreadable` alone are run (in `read.calls` order) and the tag property evaluated;
     the object is marked when a tag key starts with `buldoz:` or `buldoz-`, or when
     those calls themselves fail Forbidden; a NotFound there means not marked. Other
     errors are raised.
   - `list.created_at`, if present, replaces `created_at` (evaluated with `item`).

   The per-item reads MAY run concurrently (the Python driver runs 8 at a time); the
   results keep the item order. Vectors give the calls of a sequential run, item after
   item, and the Python runner reads one item at a time.

Without a selector's `params`: `read_many` reads each identifier (NotFound → absent;
result `{found, absent}`, where with `by_ids` the absent ones are those not returned);
`list_by_owner` lists all and keeps the objects whose tag property (a `[{Key, Value}]`
list) carries every wanted tag. With **`tag_reads`** (read calls by `as`; the schema
refuses it alongside `params.by_owner`), `list_by_owner` first runs, for each listed
item (after `where`), only the read calls named there (in `read.calls` order, `id`
from `identifier`, or the seed for `as`) and evaluates the tag property: an item
without every wanted tag is skipped before its full read; a NotFound there skips it;
a Forbidden leaves the decision to the full read (and `unreadable`). The full reads
then proceed as in step 3, except that the calls named in `tag_reads` are not made
again: their answers stand (◆ real AWS 12-28: one call less per owned object, of IAM
listings an account-wide throttle refused); the wanted tags are checked again on the result; `children` fails `Invalid`/`NoChildren`. Without
`list`, `list` fails `Invalid`/`NoListApi`.

**`owned`** is not interpreted by the driver: the provider shell may answer
`list_by_owner` from the Resource Groups Tagging API (`GetResources` with the owner's
tags and `ResourceTypeFilters: [resource_type]`) for the types whose index it trusts
(an emulator's is off unless configured). For each returned ARN (`arn` in the
context), `owned.call`, if present, gives `out`, `owned.identifier` the object to
read in full; a NotFound skips the ARN, and an object no longer carrying the tags is
left out (the index lags). A denied or untrusted index falls back to the listing, and
so does a search whose tags name one address (`buldoz:address`: identify RECOVER
looking for an object made moments ago, which the index may not hold yet). Vectors
of operation `list_by_owner_indexed(tags)` pin it: the shell's `by_owner` with the
index trusted as against AWS; result as `list_by_owner`.

### 10.9 Result shapes

| Operation | Result |
|---|---|
| `create` | identifier |
| `create_generated` | `{identifier, generated}` (§ 10.1) |
| `plan_identifier` | identifier or `null` |
| `read` | `{identifier, properties, created_at}` |
| `update`, `update_step`, `delete`, `delete_step`, `tag`, `untag` | `null` |
| `list`, `list_by_owner`, `list_by_owner_indexed`, `children`, `find_by_natural_key` | array of read results |
| `read_many` | `{found: [read results], absent: [identifiers]}` |

### 10.10 `lookup` and `natural_key`

`find_by_natural_key(keys)`. With `lookup: {call, identifier}`: for each key, the
calls run with `key` bound (`out` = their result), the identifier is evaluated and
the object read; a NotFound (lookup or read) skips the key; the found object is kept
if it matches the key, at most once per identifier. A read failing Forbidden, when
`list.unreadable` is declared, runs those calls alone (as in § 10.8): if they succeed
and the tag property carries no ownership marker, the object is
`{identifier, properties: key + the tag property, created_at: null}` (someone
else's; the engine reports it as existing); if they fail, or the tags carry a
marker, the read's Forbidden is raised. Without `lookup`: every object is
listed and kept if it matches one key.

Matching: with `natural_key` (expressions), each is evaluated over the key (as the
context root) and over the object's properties; it matches when all are non-`null`
and equal pairwise. Without it, every top-level key property equals the object's.

## 11. Update read-back and `settle` (provider shell)

Not interpreted by the driver, but declared in the mapping and pinned by the
`apply_update` vectors. `apply_update(identifier, properties, applied?)`:

1. Read the object (`current`). Composite types go through `update_step` instead,
   with the read-back of step 4 below (see the end of this section).
2. Changes: the properties (tag property excluded) whose value differs from the
   current one under the registry's normalizers; `null` means the registry default.
   A changed create-only property fails `Invalid`/`CreateOnly` before any write.
   A nested member the program leaves out (objects, recursively; lists are whole) is
   another's and kept from `current` for the comparison — unless `applied`, the
   engine's last applied inputs (`Prior.applied`, which the SDK hands over because
   the shell's `config` says `update_applied`; absent after a rebuild or an import),
   has it at that place: then the program removed it (engine 03 § three-way diff,
   `D=· A≠·`), a change. Only its presence counts (a sensitive value is an HMAC
   marker; a marker in place of an object tells nothing about its members). With
   `applied`, a changed property is sent with the members kept from `current`
   (never a read-only one) and without the removed ones, so the mapping keeps what
   the program never named and drops what it removed; without it, the program's
   value is sent (O-20).
3. `update(identifier, changes, current)` (§ 10.4), then the read-back.
4. Read-back: reads tolerate eventual consistency: a read failing `NotFound`,
   `Throttled`, `Transient` or `OperationInProgress` is retried up to 6 times, sleeping
   0.1 s doubling (at least the error's `retry_after`, at most 2 s). The values *waited
   for* are the changes, not write-only and compared exactly; a `null` change is waited
   for as its registry default (the value the update set, § 10.4), and not at all
   without one (a `cleared` value's read form is not known); a nested member removed
   (step 2) is waited for gone. (Until the run of 12-18
   (d) a `null` change was never waited for: KMS `EnableKeyRotation` back to `false`
   could read back `true` once the read-back had answered.)
   - Without `settle`: up to 8 reads, sleeping 0.25 s doubling to 2 s between them,
     until a read shows all waited values; the last read is answered regardless.
   - With `settle: {reads, every}` (SQS `{6, 5}`, KMS Key and SecretsManager Secret
     `{5, 2}`; the type MUST declare `observe.lag`, else the first read showing the
     values is answered, the lag being 0): reads `every` seconds apart; the
     answer is the first read that shows the values and either is the `reads`-th such
     read in a row or comes `observe.lag` or more after the read-back started; a read not
     showing them resets the count. At the latest, the read after which another would
     pass `start + lag + reads × every` or the engine's deadline (§ 9.7) is answered.

**Composite steps.** `apply_update(identifier, properties, step)` reads the object,
runs `update_step` (§ 10.4) and reads it back as in step 4, waiting for the step's
covered properties (the tag property aside) as `properties` gives them: a value as
sent, a property left out at its registry default or, without one, read **gone**
(the step's reset ran its entry's `unset`). An update entry covering the step may
declare its own `settle: {reads, every}` (same rules as the top-level one, which
applies otherwise): one sub-resource that propagates for a while on a type whose
other writes do not (S3 lifecycle rules: `{3, 1}`, with the registry's
`observe.lag` for the give-up time; AWS read the old rules back right after the
put, run of 12-19). Before 12-19 a step's read-back was a single read.

## 12. Codecs

`codecs: {Property: codec}` converts a property between its registry form and the
API's wire form. Encoding (to wire) applies to create `wire`/`$pack` and update
values; decoding (from wire) to read properties. `null` passes both ways unchanged.

| Codec | Encode | Decode |
|---|---|---|
| `int_string` | the number as text (`30` → `"30"`) | `""` → `null`; else integer parse of the text (`"45"` → `45`); a number is truncated to an integer |
| `bool_string` | `"true"` if truthy (Python), else `"false"` | `""` → `null`; a boolean passes; else `true` iff the lowercased text is `"true"` |
| `json_string` | compact JSON: separators `,` `:`, keys **sorted**, non-ASCII escaped | `""` → `null`; a string is parsed; a non-string passes |
| `json` | JSON with separators `", "` `": "`, insertion order, non-ASCII escaped | as `json_string` |
| `iam_json` | as `json` | a string is URL-decoded (percent-decoding, `+` kept) then parsed (`""` → `null`); a non-string (already decoded by the SDK, § 7.1) passes |

Edge cases (◆ O-14): `int_string` of a boolean or float, `int_string` decode of
`"1.5"` (fails).

## 13. Hooks

`{hook: name, args: {…}}` calls named code with the driver, the call context and
`args`; unknown names are refused at load. One hook exists.

**`iam_policy_version_room`** (IAM managed policies, before `CreatePolicyVersion`):

1. `iam ListPolicyVersions {PolicyArn: id.PolicyArn}`, all pages (§ 15).
2. If there are 5 or more versions (IAM's quota): among the versions whose
   `IsDefaultVersion` is false, the one with the smallest `CreateDate` (the first in
   answer order on a tie) is deleted: `iam DeletePolicyVersion {PolicyArn, VersionId}`.
3. Result `null`. Errors of these calls are raised as classified by § 14.1, without
   the mapping's `errors` remap.

Vectors: `IAM/ManagedPolicy/update-document` (4 versions: no delete) and
`update-document-room` (5: the oldest non-default goes).

## 14. Errors

Every failure is an error `{class, code, message}` (+ `retry_after`), class one of
`Transient`, `Throttled`, `AlreadyExists`, `PreconditionFailed`,
`DependencyViolation`, `OperationInProgress`, `NotFound`, `Invalid`, `Forbidden`,
`QuotaExceeded`, `Fatal` (engine 05 taxonomy: retryable are `Transient`, `Throttled`,
`OperationInProgress`).

### 14.1 Classification of AWS errors

An AWS error answer has a code, an HTTP status and a message. Its class:

1. the exact-code table `EXACT` (`errors.py`, 110 codes);
2. else the first matching pattern: `\.NotFound$|^NoSuch|NotFound(Error|Exception)?$`
   → NotFound; `\.Duplicate$|AlreadyExists` → AlreadyExists; `LimitExceeded$` →
   QuotaExceeded; `\.Malformed$|^Invalid` → Invalid;
3. else by status: 429 Throttled, ≥ 500 Transient, 404 NotFound, 403 Forbidden, else
   Fatal (an unknown code is never guessed retryable).

Then two message rules (case-insensitive substring of the message):
`ResourceConflictException` whose message contains `already exist` → AlreadyExists
(Lambda uses that code for duplicates and for "update in progress");
`InvalidParameter` + `already exists` → AlreadyExists (SNS); `InvalidRequestException`
+ `scheduled for deletion` → OperationInProgress (Secrets Manager). The error's code
is the AWS code, or the status as text when the answer has none; `retry_after` is
60 s for `AWS.SimpleQueueService.QueueDeletedRecently` / `QueueDeletedRecently`.
`classification.json` pins every `EXACT` entry, the patterns, the status fallbacks
and the message rules.

### 14.2 Remapping

A call's error is remapped by the call's `errors` table, else the mapping's: if the
code is listed with a different class, the class is replaced (code and message
kept). Remapping happens after the `optional` decision and before `retry`. Errors
raised by the format itself (`match`, `absent_if`, `fail`, `wait`, `NotUpdatable`…)
are not remapped.

### 14.3 SDK failures

| Failure | Class | Code |
|---|---|---|
| parameters refused by validation (§ 7.2) | Fatal | `ParamValidationError` |
| an answer the SDK could not parse | Fatal | `KeyError` (◆ O-15) |
| endpoint unreachable, connect or read timeout, connection closed | Transient | `EndpointConnectionError`, `ConnectTimeoutError`, `ReadTimeoutError`, `ConnectionClosedError` |
| no credentials | Forbidden | `NoCredentials` |
| pagination loop (§ 15) | Fatal | `PaginationError` |

These codes are what `errors` and `optional` match (`errors: {ParamValidationError:
NotFound}`, `optional: [KeyError]` for Floci's unparseable `UpdateRole` answer).

### 14.4 Errors of the format

| Situation | Class / code |
|---|---|
| patch key no entry covers | Invalid / `NotUpdatable` |
| unknown step | Invalid / `UnknownStep` |
| tags on a type without `tags` | Invalid / `TagsUnsupported` |
| `list` without `list`; `children` without selector | Invalid / `NoListApi`, `NoChildren` |
| `match` without a match, `absent_if` | NotFound / `not_found` or `NotFound` |
| `fail` | § 9.4 |
| `wait` | § 9.6 (`WaitFailed`, `WaitTimeout`) |
| `returns_existing` | AlreadyExists / `code` |
| an expression failing at run time (wrong argument type, invalid JSON, non-numeric text) | Fatal; code: an implementation-defined name (Python: the exception type, e.g. `ValueError`, `JMESPathTypeError`) |

Messages are not normative except where the mapping defines them (`fail.message`,
`wait.message`): vectors compare class and code, and the message only then.

## 15. Pagination

Paginators are botocore's `paginators-1.json` definitions for the service (from the
SDK's data, not from the mapping): `input_token`, `output_token` (one or several),
`more_results`, `limit_key`, `result_key`. An implementation MUST page exactly like
botocore:

1. First request: the parameters, plus `limit_key = page_size` when `page_size` is set.
   A `page_size` on an operation whose paginator has no `limit_key` fails Fatal
   `PaginationError` before any request.
2. After each page: if `more_results` is defined and false in the page, stop.
   Otherwise each output token is read from the page; an empty string counts as
   absent. All absent → stop.
3. Tokens identical to the previous page's → fail `PaginationError` (Fatal).
4. Next request: the same parameters with each present token set into its input
   parameter and each absent one removed.
5. `items` is searched on each **whole page** (not on `result_key`), so it may combine
   keys (`[Versions, DeleteMarkers][]…`).

Paginated operations in the mappings:

| Service, operation | Tokens (in → out) | more_results | limit_key | Used by |
|---|---|---|---|---|
| sqs ListQueues | NextToken | | MaxResults | Queue list (`page_size` 1000) |
| sns ListTopics | NextToken | | — | Topic list |
| logs DescribeLogGroups | nextToken | | limit | LogGroup list |
| iam ListPolicies, ListRoles, ListPolicyVersions, ListEntitiesForPolicy, ListPolicyTags, ListRoleTags | Marker | IsTruncated | MaxItems | ManagedPolicy, Role, the hook |
| kms ListKeys, ListResourceTags | Marker → NextMarker | Truncated | Limit | Key (`page_size` 1000 on ListKeys) |
| lambda ListFunctions, ListEventSourceMappings | Marker → NextMarker | | MaxItems | Function (50), ESM (100) |
| s3 ListBuckets | ContinuationToken | | MaxBuckets | Bucket list |
| s3 ListObjectVersions | KeyMarker, VersionIdMarker → NextKeyMarker, NextVersionIdMarker | IsTruncated | MaxKeys | Bucket `empty` step |
| secretsmanager ListSecrets | NextToken | | MaxResults | Secret list |
| budgets DescribeBudgets, DescribeNotificationsForBudget, DescribeSubscribersForNotification | NextToken | | MaxResults | Budget |
| codebuild ListProjects | nextToken | | — | Project list |
| ec2 DescribeVpcs, DescribeSubnets, DescribeSecurityGroups, DescribeSecurityGroupRules | NextToken | | MaxResults | EC2 types |
| scheduler ListSchedules | NextToken | | MaxResults | Schedule list |

Calls with `items` on operations without a paginator (one request): budgets
DescribeBudget, ListTagsForResource; codebuild BatchGetProjects; lambda GetPolicy.

## 16. SDK-dependent rules

The Python driver inherits these from botocore; an implementation on another SDK
MUST reproduce them (each is pinned by at least one vector or by `classification.json`):

1. **Shapes** (§ 7.1): model member names, absent ≠ `null`, timestamps as instants,
   `ResponseMetadata` removed, IAM `policyDocumentType` members URL-decoded and parsed.
2. **No SDK retries**: one attempt per call (`total_max_attempts: 1`); retrying is the
   mapping's `retry`, the shell's read-back and the engine's.
3. **Parameter validation** before sending (§ 7.2): required, unknown, types, `min`
   only; failure code `ParamValidationError`.
4. **Idempotency tokens** filled with UUID v4 when unset (Secrets Manager, Scheduler).
5. **S3 `ListObjectVersions`**: the SDK adds `EncodingType=url` and URL-decodes the
   keys of the answer; expressions see decoded keys. S3 requests to a bucket of
   another region are redirected by the SDK (transparent to the mapping). S3 HEAD
   requests answering 404 without a body give the code `"404"` (classified NotFound).
6. **Error codes**: SQS (JSON protocol, query-compatible) answers the legacy codes
   (`AWS.SimpleQueueService.NonExistentQueue`); the code is that of the error
   structure (query/XML `Error.Code`, JSON `__type` without namespace, REST headers).
7. **Paginators** from `paginators-1.json` (§ 15), including two-token pagination and
   the same-token-twice failure.
8. **Operation names**: the model name (`CreateQueue`); the Python driver calls
   botocore's snake_case method (`xform_name`), which is not observable.
9. **Global services** (IAM, Budgets) are called with the instance's region; the SDK
   resolves the partition's global endpoint.
10. **Unparseable answers** surface as Fatal `KeyError` (§ 14.3, ◆ O-15).

## 17. Conformance

### 17.1 Files

```
conformance/mapping-vectors/
  vector.schema.json        JSON Schema of a vector
  <Service>/<Type>/<name>.json   one vector (252 today, 18 types)
  scenarios/<Service>/<Type>.yaml   the type's scenarios: inputs and AWS answers, as data
  scenarios.schema.json     JSON Schema of a scenarios file
  values.json               § 5, § 6, § 12: values, expressions, functions, $pack, codecs
  classification.json       § 14.1, § 14.3: AWS error → class; SDK failures
  vectorkit.py              the Python replay harness (reference for other runners)
  test_mapping_vectors.py   the pytest runner
scripts/record_vectors.py   runs the scenarios; (re)records every file
```

### 17.2 A vector

```jsonc
{
  "format": 1,
  "description": "what it pins",
  "covers": ["wait", "call.retry"],              // constructs exercised (informative)
  "mapping": {"path": "AWS/SQS/Queue.yaml", "type": "aws:AWS::SQS::Queue", "sha256": "…"},
  "registry": {"tag_property": "Tags", "steps": {}, "defaults": {…}, "create_only": […],
               "write_only": […], "observe_lag": "PT1M"},
  "instance": {"partition": "aws", "account": "123456789012", "region": "eu-west-3"},
  "operation": "create",
  "input": {"properties": {…}, "tags": {…}, "client_token": "…"},   // per operation
  "calls": [{"service": "sqs", "op": "CreateQueue", "params": {…},
             "response": {"output": {…}} | {"error": {"code", "message", "http_status"}}
                         | {"sdk_error": "ParamValidationError" | "KeyError" | …}}],
  "expect": {"result": … | "error": {"class", "code", "message"?}, "sleeps": [0.5, 1.0]}
}
```

`input` members by operation: `create` properties, tags, client_token;
`plan_identifier` properties; `read`/`delete`/`tag`/`untag` identifier (+ tags or
keys); `update` identifier, patch, current; `update_step` identifier, step,
properties, current; `delete_step` identifier, step; `list_by_owner`,
`list_by_owner_indexed` tags; `read_many` identifiers; `children` parent_id;
`find_by_natural_key` keys; `apply_update` identifier, properties. Any: `deadline`.

### 17.3 Replaying (what a runner does)

For each vector:

1. Validate it against `vector.schema.json`; check the mapping's digest (§ 3) and that
   the implementation's registry facts for the type equal `registry`.
2. Build an SDK client stub for the instance's region that, for each request the
   interpreter makes, in order:
   - checks service and operation against the next expected call, and its parameters
     (as the interpreter passed them, before SDK additions, § 7.2) for **JSON
     equality**: objects by members regardless of order, arrays in order, numbers by
     value (`20` = `20.0`), booleans never equal to numbers, `$timestamp`/`$bytes` by
     their decoded value;
   - answers: `output` (decoded from the value model, handed over as the SDK would,
     § 7.1), `error` (an AWS error with that code, message and HTTP status, default
     400), or `sdk_error`. `ParamValidationError` answers mean the implementation's own
     validation must refuse the parameters: the request must not reach the network
     layer (the Python runner checks that botocore refused them).
   - A request beyond the list, or out of order, fails the vector; so do expected
     calls left unmade.
3. Use a fake monotonic clock starting at 1000.0: `sleep(s)` records `s` and advances
   it; the engine deadline, if any, is `1000.0 + input.deadline`.
4. Run the operation (§ 10.9); compare the result (JSON equality, timestamps and
   bytes in the value model), or the error's class and code (and message when the
   vector has one), and the recorded sleeps (in order, by value).

`values.json`: each case evaluates `value` (§ 5) against `context` (with `wire` as the
pack source when present) and compares with `result`, or expects a failure (`raises`).
Codec cases run `encode`/`decode`. `classification.json`: each case classifies an AWS
error (code, status, message) and compares class, code and `retry_after`.

### 17.4 Running

```
uv run pytest conformance/mapping-vectors                      # Python driver (≈ 15 s)
uv run python scripts/record_vectors.py --check                # committed files = scenarios
uv run python scripts/record_vectors.py [--only SQS/Queue]     # re-record after a change
```

No network and no AWS profile are used: the stub session reads no AWS configuration
file. (The `conformance/` conftest needs the engine checkout next to this repository,
as for the rest of the conformance suite.) A recorded vector is reviewed by hand
before commit: it is the reference. When a mapping changes, its vectors fail on the
digest until re-recorded and re-reviewed.

A runner in another language mirrors `vectorkit.py` (value model, stub, clock,
operation dispatch, `check`) and `test_mapping_vectors.py` (one test per vector, per
`values.json` case, per classification case) over the same JSON files; the stub sits
between the interpreter and the SDK's serializer, so parameter validation, pagination
and response shaping stay the implementation's own.

### 17.5 Coverage

Per type, at least: create, read, read-not-found, update, update of a create-only
property (`NotUpdatable`), delete, tag/untag where the type has tags,
`plan_identifier` where the identity is derivable, list, `create_generated` where
`create.generated` is set. Special paths: `wait`
(until, `fail_if`, timeout, engine deadline), `settle` and `CreateOnly` (shell),
codecs (all five), `absent_if`, `fail`, `match`, `optional`/`gone`, pagination
(single and two-token, `more_results`, `page_size`), `for_each` (per item, batched),
the hook (with and without room), tag diffs (incremental, whole-set, `aws:` keys),
`returns_existing` (after, before), create rollback, selectors (`by_ids`, `by_owner`,
`children_of`), `unreadable` (listing and lookup), `tag_reads`, update `key`, `lookup`,
`natural_key`, `retry`, call/type `errors`,
`ParamValidationError` remap, HEAD 404, parse failure.

## 18. Open items

Behaviours of the Python driver that a second implementation cannot derive from a
language-neutral rule, or that look unintended. Vectors avoid depending on them
unless stated.

- **◆ O-1 Version naming.** Additive keys (`wait`, `settle`, `fail`, `lookup`…) keep
  `format: 1`; there is no `1.1`. Should the format carry a minor version (or a
  feature list) so an interpreter can say which additive keys it serves, rather than
  refusing a file at schema validation?
- **◆ O-2 Template text of non-strings.** Pieces go through Python `str()`: `True`,
  lists as `['a', 'b']`, floats as `20.5`/`1e-05`, timestamps as
  `2026-01-02 03:04:05+00:00`. Proposal: allow only strings and integers in
  templates (fail otherwise).
- **◆ O-3 `kv_list` of a list** reads it with `Key`/`Value` names, not `k`/`val`.
- **◆ O-4 `last_segment` with a multi-character separator** strips trailing
  *characters* of the set (Python `rstrip`), then splits on the whole separator.
- **◆ O-5 Python numerics.** `number()`/`epoch()` accept what Python's `float()`
  accepts (`" 12 "`, `"nan"`, `"inf"`, `"1_0"`); `number("nan")` is NaN (not JSON).
  `epoch(true)` is `1.0`. `truncate(s, -1)` slices from the end.
- **◆ O-6 `sha256_base64` of a number or list** hashes Python `bytes(v)` (a number
  `n` → `n` zero bytes). Only strings and bytes should be accepted.
- **◆ O-7 `ResponseMetadata` on non-paginated `items`**: visible to the expression.
- **◆ O-8 Timestamps in expressions**: only pass-through, truthiness and `epoch()`
  are defined. JMESPath comparisons, `to_string` (Python `str`), `sort` on them are
  implementation-specific.
- **◆ O-9 Member order and float text.** Codec `json`/`iam_json` and `json_encode`
  keep insertion order and Python's float repr; a different order or float format
  sends a different text (a needless update, a different `CodeSha256`). Proposal:
  sorted keys everywhere a text is compared.
- **◆ O-10 `optional` + `match`.** An unset optional call yields `null`, then `match`
  turns it into NotFound: `optional` does not protect a `match`.
- **◆ O-11 `match` criteria evaluating to `null`** are dropped (§ 5), so a missing
  `id` member matches the first item. Proposal: a `null` criterion is NotFound.
- **◆ O-12 `match` and `natural_key` equality** is Python `==`: `1 == 1.0` and
  `true == 1` hold, which JMESPath's own `==` refuses.
- **◆ O-13 `add`/`remove` ordering** sorts keys as Python sorts them (strings by code
  point; mixed strings and numbers fail); object items are keyed by Python's
  `json.dumps(sort_keys=True)` text.
- **◆ O-14 Codec edges.** `int_string` encodes with `str()` (`True` → `"True"`,
  `1.5` → `"1.5"`); `bool_string` encodes any truthy value as `"true"`; decoding a
  non-integer string with `int_string` fails Fatal.
- **◆ O-15 `KeyError` as an error code.** `optional: [KeyError]` (IAM Role,
  Floci) names a Python exception. Another SDK must map "unparseable answer" to that
  code, or the mapping should use a neutral code (e.g. `ResponseParseError`).
  Likewise `ParamValidationError` and the runtime error codes of § 14.4.
- **◆ O-16 `when` on a `wait.call`** (and its `as`, `hook`, `for_each`) is ignored.
- **◆ O-17 `absent_if` scope**: with `as`, the result is bound under that name only
  (`out` is not), unlike `wait`, which binds both.
- **◆ O-18 Hook errors** are not remapped by the mapping's `errors`.
- **◆ O-19 `create` env without lets**: `let` values (which need `id`) are not
  available in create's own calls or identifier; `plan_identifier` does not apply
  `omit`.
- **O-20 CodeBuild `Environment` update** (mapping behaviour, not format; mappings
  fixed 12-2026, shell part closed 12-18): `merge(raw.environment, compact({…}))` kept members
  the program removed:
  dropping `EnvironmentVariables` (or `PrivilegedMode`, `Source.Location`…) from a
  program left the old values on the project. Same pattern in `source` and in
  Scheduler's `Target` (`Input`, `RetryPolicy`). The pattern for an API that replaces
  a block whole, keeping what the mapping does not serve: every served member is set
  over the read block, `null` (or the API's default) when the program leaves it out,
  and `compact()` goes over the result: ``compact(merge(raw.x || `{}`, {a: patch.X.A,
  …}))``, never `merge(raw.x, compact({…}))`. Vectors `CodeBuild/Project/update-removed-members`,
  `Scheduler/Schedule/update-target-removed`; Floci `conformance/aws/test_codebuild.py`.
  Shell part (§ 11), closed 12-18: a removed nested member without a registry default
  reached the mapping only when something else in its property changed. The shell's
  change detection overlaid the observed object on the desired one (a nested member the
  program does not name is not managed), so removing only `Source.Location`, every
  `EnvironmentVariables` entry or `Target.Input` sent nothing, and the next plan was
  empty with the value still in the cloud. The SDK now hands the shell the applied side
  (`Prior.applied`, engine 03 § three-way diff ◆ nested key; 05 § apply, Nested
  members): a member there is the program's, removed when it leaves it out; one never
  applied is another's, kept and sent back as the object has it. After a rebuild
  (`applied_unknown`) the shell keeps every observed member, as before, until the next
  apply records the applied inputs. Vectors `CodeBuild/Project/update-location-removed-alone`,
  `update-variables-removed-alone`; Floci `test_codebuild.py` (`…_removed_alone_…`;
  the S3 source without a location is Floci only); unit `tests/test_aws_changes.py`.
- **◆ O-21 Digest freshness.** Every change to a mapping's data fails its vectors
  until they are re-recorded and reviewed (intended: the vectors are the reference).
  Comments and layout do not count (the digest is over the loaded data). Mapping
  edits made elsewhere meanwhile (provider DX work) will need a re-record.
