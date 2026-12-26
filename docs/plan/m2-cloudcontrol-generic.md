# M2: generic Cloud Control tier (every provisionable CloudFormation type)

Status: **implemented, not merged**, branch `m2/cloudcontrol-generic`. Builds on M2
([m2-aws.md](m2-aws.md)), M3 ([m3-cloudcontrol-faults.md](m3-cloudcontrol-faults.md))
and M4 ([m4-infra-types.md](m4-infra-types.md)). Needs the engine branch
`feat/registry-at-scale` (§ Engine changes): merge that first, then bump
`BULDOZ_REV`.

## Goal

Every CloudFormation type that Cloud Control can provision works with no
per-type code: the registry is generated for all of them, and a generic
Cloud Control handler serves every type without native code. Native APIs
stay the default (owner decision): the natively implemented types (M2, M4,
and the declarative mappings of [m2-native-mapping.md](m2-native-mapping.md),
15 types today) keep their drivers and curated overlays, unchanged; Cloud
Control is only the fallback.

## Upstream schemas

- Source: `https://schema.cloudformation.eu-west-1.amazonaws.com/CloudformationSchema.zip`,
  used **verbatim** as `registry/upstream/cloudformation-archive/CloudformationSchema.zip`
  (sha256 and retrieval date in that directory's `SOURCES.json`). The zip is
  read in memory (`zipfile`, member names checked: flat `*.json`); nothing is
  extracted. Since the weekly refresh (aws-coverage.md § Tracking AWS, ◆13)
  the file is no longer tracked: `SOURCES.json` pins its digest and the build
  fetches those bytes (a content-addressed release asset, else upstream),
  refusing any others (`buldoz_aws/registry/inputs.py`).
- The per-file schemas of `registry/upstream/cloudformation/` stay pinned
  for the curated types: a type present there is taken from there, not from
  the archive, so refreshing the archive never moves a reviewed type
  (refreshing those files is a separate, reviewed step, as before).
- Archive of 2026-12-14 (eu-west-1): 1,808 schemas (1,807 `AWS::`, 1
  `Alexa::`). Counts in § Results.

## Which types (decisions)

| Upstream | Entry |
|---|---|
| no `create` handler (NON_PROVISIONABLE) | skipped, reason `no create handler` |
| no `read` handler | skipped, reason `no read handler` (Cloud Control cannot read it back, 7 types) |
| nested `primaryIdentifier` (`/properties/Schedule/ScheduleId`) | skipped: the pid, `TypeSpec.primary` and the front-end key on top-level properties (3 types) |
| any build diagnostic on a type no curated overlay touches | skipped with the diagnostics (engine `build(skip_invalid=True)`); a curated type's diagnostic still fails the build |
| everything else | generated entry, served by Cloud Control |

Skipped types and their reasons are written to
`registry/aws/generated-report.json` (committed; a test rebuilds and compares).

## Ownership defaults (importer, engine)

- `tagging.taggable` with a top-level tag property → `tags` (`list_kv` or
  `map`, also for a `patternProperties` map without `type`), `tag_on_create`
  from `tagOnCreate`.
- Not taggable (or tag property nested, e.g. `TagSpecifications/*/Tags`) and
  identity `derived` (the primary identifier is a property the user sets) →
  `natural_key` (**changed**, was `state_only`): the stack owns the object by
  its name; `rebuild` finds it through the program (`by_ids`). Same caveat as
  M4 ◆2: an object of that name made by hand is adopted.
- Otherwise → `state_only`.
- `idempotency: none` everywhere (the engine identifies before re-sending a
  create).

## Observe (importer, engine)

- `bulk` iff a `list` handler **that needs no parent**: 334 list handlers
  require a property in their `handlerSchema` (`AWS::ApiGateway::Resource`
  needs `RestApiId`); those types are observed by `by_ids` only (**changed**:
  they were `bulk` with `by_owner`, which `ListResources` cannot serve).
- `observe.list_complete` **(proposal, engine schema + 02)**: `true` when the
  type's list operation returns complete models (properties and tags), so
  bulk observe can trust it. Absent = unknown = not trusted. Nothing in the
  CloudFormation schema says it; the generated layer never sets it, curated
  overlays may (after a real-AWS check, M4 nightly).

## Generic Cloud Control handler (`buldoz_aws/generic.py`)

Operations of `AwsCloud` for a type served by Cloud Control:

- **create**: `CreateResource` with `DesiredState` = the writable properties
  plus, when `tag_on_create`, the ownership + user tags in the type's tag
  property (list or map). `ClientToken` = the engine's client token. When the
  type does not tag on create, the create carries no tags and the tags are
  written by a follow-up `UpdateResource` once the create succeeded; the LRO
  token carries those tags (`lt`) so that `Poll` can finish the job, and a
  repeated poll is idempotent (tags already there → done).
- **read**: `GetResource`; properties outside the entry's schema dropped,
  primary identifier values filled in from the identifier.
- **update**: JSON Patch (RFC 6902) computed from the current model
  (`GetResource`) to the desired one, at top-level granularity: `add` for a
  property the model lacks, `replace` for one that differs (whole arrays and
  objects), `remove` for a property set back to its default. Read-only paths
  are never patched; a create-only path that changed is refused (the planner
  replaces). Tags are patched in the same call: for Cloud Control types the
  provider treats `tag_api` as `inline` (foreign tags preserved by the merge
  the extension already does). `UpdateResource` without a change is not sent.
- **delete**: `DeleteResource`.
- **tag / untag** (plain surface, separate tag APIs): `UpdateResource` patching
  the tag property.
- **list** (bulk observe, `by_owner`, `by_natural_key`, `inventory`,
  `unowned_since`): `ListResources`, paged (`NextToken`). See § List
  completeness.
- Every mutation answers `Pending` + `cc1:` LRO token while Cloud Control
  reports `PENDING`/`IN_PROGRESS`, `done` on `SUCCESS`, the 05 class of the
  `ErrorCode` on `FAILED` (M3's token, `Poll` and error table, unchanged
  except the optional `lt` field).
- A create whose read-back lacks our markers is `AlreadyExists` (M3 rule),
  for tagged types.

## List completeness (verified on Floci 2.6.0)

`ListResources` answers per type:

| Type (Floci) | `ListResources` |
|---|---|
| `AWS::EC2::VPC` | complete models, tags included |
| `AWS::IAM::Role` | `Arn`, `RoleName`, `Path` only (no tags, no policy document; `GetResource` is no better) |
| `AWS::S3::Bucket` | `BucketName` only (identifiers) |
| SQS Queue, Logs LogGroup, SNS Topic | `UnsupportedActionException` |

AWS documents the same for real list handlers: the contract only requires
the primary identifier. So observe does not trust a list unless the entry
says `list_complete: true`:

1. page through `ListResources`;
2. `by_owner`: an item whose listed model carries the tag property is
   filtered on it directly (not ours → dropped without a read); an item
   without it is read;
3. every item kept is read with `GetResource` (bounded concurrency, 8
   threads per request); an item gone in between (`NotFound`) is dropped,
   any other read error fails the selector (`Partial`).

With `list_complete: true` the listed models are used as they are.

## Tier selection

- Default per type: **native** when the type has native code — a mapping
  file (`mappings/`, run by the generic native driver) or a hand-written
  driver (`types/`), i.e. `types.DRIVERS` — else **cloudcontrol**. Adding a
  mapping moves a type from the fallback to native with no other change.
- The backend config `api` (M3, unchanged shape) overrides:
  `{"AWS::SQS::Queue": "cloudcontrol"}`, `{"*": "cloudcontrol"}`, `native`.
  `cloudcontrol` now means the whole generic handler (create, read, update,
  delete, list), not M3's create/delete only.
- An explicit choice the provider cannot serve is refused (`Invalid`):
  `native` for a type without a driver, `cloudcontrol` for a composite type
  (S3 Bucket steps). `"*"` skips those silently.
- `Describe` advertises every type of the bundle. Op families: the driver's
  service for native types, `cloudcontrol:mutate` / `cloudcontrol:read`
  (starting rates 5 / 20 per second) for the others.

## Scale

- Bundle (generated + curated, every type) measured in § Results. It is
  **not committed**: `python -m buldoz_aws.registry.build` writes it into
  `src/buldoz_aws/bundle/` (gitignored) and the wheel ships it. The build is
  deterministic; the expected root and counts are committed in
  `registry/aws/generated-report.json`, and a test fails when a build gives
  another root (reproducible builds, same role as the former freshness test).
  The test session builds the bundle when it is missing or stale.
- Lazy loading: the engine's `Bundle` already reads one entry per type on
  first use; the provider's registry (`FakeRegistry`, engine change) and the
  plain surface now load entries on first use too, so a provider process
  starts in O(index), not O(types).
- Front-end: `from buldoz.providers import aws` builds lazy placeholders from
  the index only; the import budget (`import buldoz` + the provider module +
  one class < 60 ms) is measured by a test against the full bundle.
- Names: snake names that collide with Python keywords or with `Resource`'s
  own arguments/attributes get a trailing `_` (`key_`, `address_`); the
  `lambda` service module is `aws.lambda_` (engine, `buldoz_core.naming`).
  Two types mapping to the same Python class path, or two sibling paths with
  the same snake name, make the type invalid → skipped with that reason.

## Engine changes (branch `feat/registry-at-scale`)

Listed with their tests in the engine plan; summary:

1. CloudFormation importer: archive input, provisionable filter with reasons,
   ownership defaults above, nested-tag fallback, map tags without `type`,
   parent-requiring list handlers.
2. Build: `skip_invalid` for generated-only types (`BuildResult.skipped`),
   reserved/keyword snake names, Python binding collisions.
3. `observe.list_complete` (proposal) in the entry schema and 02.
4. Front-end and `bdz sdk stubs`: keyword service modules (`lambda_`).
5. buldoz_fake (the surfaces the AWS provider reuses): lazy registry and
   plain caches; map-format tags in the extension.

## Tests

- Unit (`packages/buldoz-aws/tests/test_aws_generic.py`, botocore `Stubber`):
  create sync / async / with late tags, read, update patch generation
  (scalars, arrays, objects, removal, tags list and map, no-op, create-only
  refused), delete, list complete vs identifiers-only fallback with bounded
  reads, `by_owner` pre-filter, FAILED → error class, `cc1:` token round
  trip with `lt`, tier selection.
- Registry (`test_aws_registry.py`): the build over all types passes the
  checks and reproduces the committed root and report; skipped reasons;
  sample of generated types synthesizes through `buldoz.testing.synth`;
  stubs for every type compile; import budget with the full bundle.
- Floci (`conformance/aws/test_generic.py`): engine lifecycle through the
  generic path with `api: cloudcontrol` for SQS Queue and EC2 VPC (create →
  empty plan → destroy; bulk observe through `ListResources` for the VPC);
  update skipped (Floci has no `UpdateResource`); IAM Role skipped (Floci's
  `GetResource` returns neither tags nor the policy document).
- M3 fault scenarios unchanged in intent, now through the full generic path.

## Results

Archive of 2026-12-14 (eu-west-1, sha256 `238c1379…abaff3`, 1,808 schemas):

| | Types |
|---|---|
| in the bundle | **1,698** (15 native: mappings or hand-written drivers, 1,683 Cloud Control) |
| skipped: no create handler (non-provisionable) | 100 (+ `AWS::Budgets::Budget`, handler-less in the archive, kept from its pinned schema: native) |
| skipped: no read handler | 7 |
| skipped: nested `primaryIdentifier` | 3 |
| skipped: registry rule (reserved name, binding collision…) | 0 |
| ownership `tags` / `natural_key` / `state_only` / `parent_exclusive` | 1,174 / 226 / 297 / 1 |
| tags as list / as map | 1,045 / 129 |
| no tag on create (late tags) | 14 |
| bulk observe / `by_ids` only (list needs a parent, or no list) | 1,296 / 402 (333 + 69) |
| compound primary identifier | 305 |

- Name collisions: none in this archive (no two types bind to the same
  Python class, no sibling snake names collide); 5 types have a top-level
  property named like a `Resource` argument (`key_`, `address_`); `lambda`
  becomes `aws.lambda_`.
- Bundle: 1,702 files, **30.1 MB** (2.3 MB gzipped); 73 % of it is the
  `names` maps (QuickSight Dashboard/Analysis/Template ≈ 6 MB each).
  Not committed (§ Scale); a clean build takes ~23 s.
- Import budget: `import buldoz` + `from buldoz.providers import aws` +
  one class ≈ **30 ms** (≈ 26 ms for `buldoz`, ≈ 5 ms for the index of
  1,698 types and one entry), budget 60 ms.
- Provider start: the registry and the plain surface read the index only;
  `Describe` advertises all 1,698 types.
- Tests: Stubber unit tests (`test_aws_generic.py`, 33), registry at scale
  (`test_aws_scale.py`, 8), Floci lifecycle through the generic path
  (`conformance/aws/test_generic.py`: SQS Queue and EC2 VPC, VPC rebuild
  through `ListResources`; update and IAM Role skipped with reasons), M3
  fault scenarios through the full generic path (the unknown-token case
  moved to a VPC: Floci has no `ListResources` for queues).
- Full suite (rebased on main 5ef885e: native mappings #4, bootstrap split #5; engine branch
  `feat/registry-at-scale` rebased on engine main 1b7c6a4, Floci 2.6.0): 264 passed,
  17 skipped; ruff clean.

## Open issues / proposals

1. **`observe.list_complete` (proposal, engine).** Never set by the generated
   layer; curated overlays may set it per type once the nightly real-AWS
   suite has checked the list handler. Until then every listed object kept
   by `by_owner` is read with `GetResource` (8 at a time).
2. **Rebuild cost at scale (proposal).** `state rebuild` asks `by_owner` of
   every bulk tagged type of the bundle: 1,174 `ListResources` paginations
   per region, and with identifier-only lists a `GetResource` per object
   whose listed model lacks tags. On Floci (most types unsupported) the VPC
   rebuild test takes ~70 s. Options: the engine scopes discovery to the
   types of the program (IR) when it has one, and/or the AWS provider
   answers `by_owner` from the Resource Groups Tagging API
   (`GetResources` filtered on the store marker: one paged call for every
   service, ARNs of our objects only), then reads those objects.
   **Done (12-16)** as the engine's `owned_types` (05, ◆ proposal, engine
   71c39d4): `buldoz_aws/tagindex.py` maps the ARNs `GetResources` returns to
   type groups (the IAM prefix of each schema's tagging permissions) and
   declares complete every regional type GetResources documents; the engine
   lists only those types plus the uncovered ones (IAM, Auto Scaling, global
   services), concurrently. Floci, network.py: 1,027 listings / ~60 s → 73 /
   ~12 s. Off by default on an emulator (`BULDOZ_AWS_OWNED_TYPES`).
   ◆ (review of 12-17) GetResources covers a listed set of services and
   resource types, not every regional tagged type: against AWS the answer
   is now complete only for `tagindex.VERIFIED_TYPES` (VPC, Subnet,
   SecurityGroup, Queue, Bucket: found through the index by
   `conformance/aws/test_owned_types.py`, nightly on real AWS), so a
   rebuild lists every other type again until the check verifies more.
3. **Retry of a FAILED operation.** A Cloud Control operation that FAILED
   with a retryable class (`Throttling`, `NetworkFailure`…) is retried by the
   engine by polling the same token again, which answers FAILED again (M3
   semantics, unchanged). A retry should send the operation again (new
   request, same client token): engine change, not in this slice.
4. **Late tags failing.** When the follow-up `UpdateResource` of a type
   without tag-on-create fails, the object exists untagged and the Apply
   fails; the engine's recover identifies by tags, which do not exist yet:
   for those 14 types the object is found only by `by_ids` (journaled
   identifier). Same window as the native create-then-tag path (M3 fault
   "failed tag call after a create").
5. **`children_of` for Cloud Control types.** 333 list handlers need a
   parent property (`handlerSchema.required`): `ListResources` with a
   `ResourceModel` could serve `children_of`, once the registry links the
   child's property to its parent type (`ownership.parent`); not generated
   today.
6. **Write-only properties.** Never returned by `GetResource`: an update
   re-sends the desired value of each updatable write-only property, and a
   create-only write-only property is never compared (the planner decides
   replacement from the program, as for any create-only change).
7. **Floci gaps** (skipped here, nightly real AWS): no `UpdateResource`, no
   `ListResources` for SQS/Logs/SNS, IAM Role read without tags or policy,
   `DeleteResource` of a missing VPC/Role answers SUCCESS (real AWS:
   `NotFound`).
8. **List handlers that read a whole family (12-25).** `AWS::KMS::ReplicaKey`'s
   list handler describes every key of the account to keep the replicas: in
   the nightly account (~600 keys pending deletion) each rebuild's listing
   cost ~600 `DescribeKey` (~2,270 a night). Not verifiable for the tag
   index (a replica's primary is in another region; the runner writes in
   one). **Done** as `generic.NARROWED`: the provider lists the type itself
   (`ListKeys`, `DescribeKey` of the `mrk-` keys only, the handler's filter),
   then reads each kept key with `GetResource`. Other handlers of the same
   shape join it with their documented identifier test.
