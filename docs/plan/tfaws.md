# tfaws — hashicorp/aws through the plain-provider layer (tf-aws step 6)

The engine's plan is `docs/plan/tf-aws.md` in buldoz-dev/buldoz (Measurements,
Design § 1–9, Build order); steps 1–5 are in the engine (engine 0bea91d,
`BULDOZ_REV`). Step 6 is this repository's: the tfaws content and its Floci CI.
The engine never depends on any of it. Role (Antoine, 12-14): a user escape
hatch beside the native `aws` provider, not a tier of it. Proposals are marked
◆.

Status: **built 2026-12-19**, on Floci; real AWS is step 7 (the nightly:
buldoz-testinfra `aws/`, not touched here). The engine and kit changes it asked for
landed the same day (engine 7f18a41, buldoz#29; buldoz-python 9fd2b60,
buldoz-python#14), the last kit fix with buldoz-python#15 (649d0b5, engine
a316e2f): `BULDOZ_REV` a316e2f, nothing left as a strict xfail (§ Engine
changes, § Kit changes).

## What step 6 built

| Path | What |
|---|---|
| `registry/upstream/tfplugin/hashicorp-aws-6.75.0.json.gz` | `bdz-registry record` of the installed provider (OpenTofu's build, linux_amd64 zip `sha256:165a8e11…62be`): `GetProviderSchema` + `GetMetadata` + `GetResourceIdentitySchemas`, 51.8 MB of JSON, 1.28 MB gzipped. **MPL-2.0**: `NOTICE.md` beside it (provenance, command, file hash, MPL Exhibit A), as the engine's step 4 did for hashicorp/random |
| `registry/tfaws/curated/aws_*.yaml` | curated layer for the M2 type set (Apache-2.0, no schema text), each replaced value with `override: {base, reason}` |
| `registry/tfaws/overlay-base.json` | provider-wide overlay keys: `region` and the phase's credentials (`access_key`/`secret_key`/`token` from `credentials.*`, null without them: the SDK's chain), `aws_caller_identity` as identity source, the AWS owner-marker codec, `list_config: {region}`, `read_id: id` for the two natural identities. No `endpoints`, no `default_tags`/`ignore_tags` |
| `registry/tfaws/buldoz.lock` | a `buldoz.lock` with `providers.tfaws`: every platform's zip hash from the signed `SHA256SUMS`, this platform's executable hash. The CI cache key |
| `registry/tfaws/generated-report.json` | root and overlay hash of a build, counts, curated types, the 135 skipped types and why |
| `packages/buldoz-tfaws` | `buldoz_tfaws` (Apache-2.0 code; licence `Apache-2.0 AND MPL-2.0` for the package, its built bundle being MPL): `python -m buldoz_tfaws.build [--write-report \| --check]` builds `bundle/` (namespace `tfaws`, 1,640 types, 44 MB, `NOTICE.md`) and `overlay/tfaws.json` (gitignored, as the native bundle); `ensure()` rebuilds a stale copy under a file lock (xdist workers) |
| `conformance/tfaws` | the Floci suite (`BULDOZ_TEST_TFAWS=1`): contract kit, backend operations, engine lifecycle, drift, rebuild, registry |
| `.github/workflows/tfaws.yml` | its CI job (§ CI) |

The M2 type set as hashicorp/aws spells it (`buldoz_tfaws.M2_TYPES`):
`aws_vpc`, `aws_subnet`, `aws_security_group`,
`aws_vpc_security_group_ingress_rule` (the separate-rule resource, plugin
framework), `aws_sqs_queue`, `aws_iam_role`, `aws_s3_bucket`. Program classes
are the type names as they are (`tfaws.aws_vpc(...)`, tf-aws.md ◆ 11 left
open).

Curated decisions (per type, measured on Floci):

| Type | Curated |
|---|---|
| `aws_iam_role` | identity `name` (+ overlay `read_id: id`), **global** (pid `tfaws/<account>/-/…`), `assigned: provider` (`name_prefix`); `list_complete` stays false (IAM list objects have no tags) |
| `aws_s3_bucket` | identity `bucket` (+ `read_id: id`), regional, `list_complete: true` |
| `aws_vpc`, `aws_subnet`, `aws_security_group`, `aws_vpc_security_group_ingress_rule` | `list_complete: true` (list objects carry every attribute and the tags: no read per listed object) |
| `aws_sqs_queue` | `list_complete: true`, `observe.lag: PT1M` (the native queue's, M4 night of 12-16) |
| all seven | `region` **read-only** (◆ tf-aws.md 7, proposed there: one backend = one region; the provider fills it) |

Every other type keeps the generated defaults (identity `id`, regional, each
listed object read): usable, uncurated.

**Diagnostics table** (tf-aws.md § 9): generated at build time from the native
provider's own table (`buldoz_aws.errors`: one source of truth in this
repository), as rules over the SDK's text: `api error <Code>:` → the native
class (exact codes grouped per class, the message cases, then `errors.PATTERNS`),
then `StatusCode: <n>` (429, 5xx, 404, 403), then SDKv2's `couldn't find
resource` → `NotFound`. One deliberate difference: `ExpiredToken*` and
`RequestExpired` are `Transient` + `refresh_credentials` (the engine's default
table, the fake's overlay), not the native `Forbidden`.
`packages/buldoz-tfaws/tests` (in the main CI, offline) checks every native code
through the engine's own `classify`.

## Floci without Floci in the overlay

hashicorp/aws (AWS SDK for Go v2) honours `AWS_ENDPOINT_URL` and
`AWS_ENDPOINT_URL_<SERVICE>`, so the tests route by environment and the
overlay stays the real-AWS one (step 7 runs it as is):
`AWS_ENDPOINT_URL=http://127.0.0.1:19566`, and **`localhost`** for S3 and S3
Control (`AWS_ENDPOINT_URL_S3`, `AWS_ENDPOINT_URL_S3_CONTROL`). Their
virtual-host names (`<bucket>.localhost`, `<account>.localhost`) resolve to the
loopback (Go and glibc treat `*.localhost` so), where `<x>.127.0.0.1` did not:
**`aws_s3_bucket` runs on Floci** — create, read (with the S3 Control
`ListTagsForResource` it always sends), list, import, delete — contrary to
tf-aws.md § Stray calls ("cannot run Floci-only"), no `s3_use_path_style`
needed. Keys are Floci's dummy ones, the host's AWS configuration masked
(as `conformance/aws`); real AWS is refused in this suite.

## Measurements (Floci 2.6.0, this machine, 2026-12-19)

Engine runs of the same M2 program (`conformance/fixtures/aws/network.py`
native, `conformance/tfaws/fixtures/network.py` tfaws), in-process
`adapter.run`, wall clock in seconds, median of 3 (tfaws with the queue: 1).
The machine is shared (other sessions' suites ran in the same hour).

| Run | native (7 types) | tfaws without the queue (6) | tfaws with the queue (7) |
|---|---|---|---|
| create | 0.77 | 0.69 | 25.5 |
| plan, no change (refresh auto) | 0.62 | **0.29** | 0.31 |
| plan, no change, `refresh=full` (every object read) | 0.63 | **0.30** | 0.31 |
| update (VPC attribute, rule added, role description, queue timeout, bucket tags/versioning) | 25.7 | 0.48 | 25.5 |
| plan after the update | 0.69 | 0.29 | 0.38 |
| destroy | 0.88 | 0.48 | 42.7 |
| `state rebuild` (store lost) | 51.0 | **1.04** | – |

- The **queue** costs the same 25 s update on both (the native mapping waits
  for SQS attribute propagation since the M4 nights, as the provider's waiter
  does); its create (25 s) and delete (42 s) waits are hashicorp/aws's alone
  (timers inside one `ApplyResourceChange`, the same on real AWS).
- tfaws plans are **faster** than native here: the schema cache makes its start
  ~0.04 s, Go answers reads in a few ms, and the overlay's per-type facts are
  built lazily; native reads go through botocore (Python).
- **Rebuild**: tfaws lists the 156 listable, tagged types of its overlay
  (Floci answers the services it lacks with a 404 at once: partial, `NotFound`);
  native sweeps its whole bundle (~1,700 types, its generic Cloud Control tier
  included) on Floci. Not a like-for-like cost on real AWS (step 7: owner
  discovery lists every object of a type, tf-aws.md ◆ 9).
- Backend operations (05 semantic ops through `BackendClient`, one process, 7
  cases): 2.2 s for create + by_ids + by_owner + identify recover + import +
  update + deletes of six types with their parents.
- The tfaws suite (16 conformance tests + 127 diagnostics cases), `-n 4`: **104 s**
  wall, bounded by the queue's lifecycle (95 s); everything else finishes beside
  it.
- A restored provider directory (the CI cache): `install()` re-hashes the 777 MB
  executable once (1.0 s; stamp's inode/ctime differ), no registry call (checked
  with the network blocked); the copy compresses to 132 MB (zstd).

## Provider behaviours found

1. **`AWS_ENDPOINT_URL*` honoured**: no `endpoints` block needed, the overlay
   stays real-AWS (above). S3 on Floci through `localhost` (above).
2. **Config-only SDKv2 attributes read back null** (`force_destroy` on
   `aws_s3_bucket`, `force_detach_policies` on `aws_iam_role`,
   `revoke_rules_on_delete` on `aws_security_group`): the API holds no such
   value; Terraform keeps it because `ReadResource` gets the prior state. The
   engine sent a state built from the identity alone, so a program setting one
   got a **perpetual `revert`** (measured: `force_destroy = true`, every run,
   `refresh` auto or full). **Fixed** by engine change 2 (the refresh sends the
   row's last provider state): `test_config_only_attribute_settles` passes on
   Floci. The M2 program still avoids them.
3. **IAM trust policy spelling**: IAM answers `assume_role_policy` minified and
   reordered; with the identity-only read the observation always has IAM's
   spelling, so every refresh sees drift the provider then plans as no change
   (one `PlanResourceChange` per plan of the role; step 5's owner question). After
   a **rebuild** this became a `record` **on every run**; **fixed** by engine
   change 1 (`test_record_after_rebuild_settles` passes on Floci).
4. **Inline `ingress` of `aws_security_group`** shows the rules of the separate
   `aws_vpc_security_group_ingress_rule` resources (optional+computed: no diff,
   no drift). The usual Terraform rule holds: never mix the inline blocks with the
   rule resources.
5. **Contract-kit assumptions a Terraform provider breaks** (§ Kit changes).
6. Unchanged from tf-aws.md: SQS waits (25/25/42 s), SQS import refused on Floci
   (`localhost:4566` queue URLs; Floci has a `floci.base-url` setting,
   `FLOCI_BASE_URL`, not tried: it would change the queue URLs the native suite
   sees too), IAM list objects without tags.

Perpetual-diff suspects as found, in short: (2) config-only attributes
(perpetual `revert`, a write action every run), (3) the trust policy after a
rebuild (perpetual `record`), and (3) one provider plan call per plan of a role
whose observation keeps IAM's spelling (no action, a cost). The first two are
fixed in the engine (§ Engine changes); the third should now apply only to
rows without a last provider state (rebuild, import; not measured). The post-apply check
(`suspects`) reported none for the M2 program (create, update).

## Engine changes (made in buldoz#29, engine 7f18a41)

Asked for here, built in the engine as WP-14 (1) and WP-15 (2); the two strict
xfails that stood for them are plain tests since `BULDOZ_REV` 7f18a41. As
found:

1. **`Executor._do_record` keeps `applied_unknown`** (`execute.py`, `_do_record`,
   ~l. 2245 at 0bea91d). A rebuilt row carries `applied_unknown: true` (03 §
   Rebuild: the next plan diffs desired against observed). The write path drops it
   (`_written`: `for transient in ("replacing", "move", "tombstone",
   "applied_unknown"): data.pop(...)`), the record path does not, so after a
   rebuild a provider-planned no-change (`record`, step 5) is planned again on
   every run (`diff.py`: `A = None if applied_unknown`). Fix: `data.pop(
   "applied_unknown", None)` (with the other transients) in `_do_record`. Engine
   test on the fake: rebuild a row of a `state_func:<Attr>` type (step 5 quirk)
   whose observation keeps the other spelling, run twice: the second plan is
   empty. Here: `test_record_after_rebuild_settles` (**passes**).
2. **`ReadResource` without the prior state** (`plain.py`, `PlainBackend._read`:
   `current = self._with_read_id(type_name, self._full(tf_type, identifier),
   identifier)`, `private=b""`). Terraform sends the prior state and private;
   SDKv2 resources copy what the API cannot return from it (config-only
   attributes, `timeouts`, and the equivalent-policy spelling: `PolicyToSet(old,
   new)` keeps the old JSON when equivalent). Fix: a refresh of a row
   (`observe by_ids` from the planner) sends the row's last provider state
   (`observed` as the last apply/read returned it, stored secrets decrypted as
   SC-12 does for plans) and its `private` as `current_state`; identity-only stays
   for rows without one (rebuild, import, owner search). It needs the observe
   request to carry the prior per identifier — inside the engine only (the plain
   layer is engine code; a `by_ids` item `{identifier, prior?, private?}` or a
   side map the planner hands `BackendClient.observe`), nothing on the
   buldoz.v1 wire. It would also remove suspect (3)'s per-plan provider call.
   Fake quirk to add: `config_only:<Attr>` (read returns the attribute from the
   current state only). Here: `test_config_only_attribute_settles`
   (**passes**).
3. **tf-aws.md § Stray calls / step 8 spec sync**: S3 runs on Floci through
   `localhost` endpoints; the test strategy's "keep S3 cases out" no longer holds.

## Kit changes (made in buldoz-python#14, 9fd2b60)

`PlainKit` assumed what a buldoz.v1 provider's tfplugin6 surface promises (as
found; each now a driver hook or kit behaviour, used by `TfawsDriver`):

1. `plain_check_schema`: an identity schema for **every** resource type
   (hashicorp/aws: 594 of 1,775; optional in tfplugin 5.10). Check only the
   driver's sample types, or make it a driver flag.
2. `plain_check_configure`: the invalid msgpack config is "every attribute
   null", valid for a provider whose attributes are all optional. Driver hook
   `invalid_provider_config()` returning a configuration the provider must
   refuse (or skip the refusal step without one).
3. `plain_check_lifecycle`: (a) the identity is read from the state by the
   identity schema's attribute names (`account_id`, `region` are not resource
   attributes): use the answer's `new_identity`; (b) the `ImportResourceState`
   answer is compared as it comes, without the `ReadResource` Terraform (and the
   engine's `import`) send after it (SDKv2 passthrough importers answer the id
   alone); (c) the list step sends `{"tags": {...}}`, which no hashicorp/aws list
   schema has: take the list config from a driver hook, or skip when the list
   schema has no `tags`.
4. Protocol 5: the kit spoke tfplugin6 only; a test-side `conformance/tfaws/v5.py`
   adapted a v5 channel (messages converted by field name: `Schema.Attribute`
   numbers differ, bytes cannot be relayed). Moved into the kit
   (`buldoz_provider.tfplugin5`): `PlainKit(..., protocol=5)`, the test-side
   adapter deleted.

The driver now sets `identity_schemas = "samples"` (1), `invalid_provider_config()`
(2: `allowed_account_ids` with `forbidden_account_ids`, which conflict; every
provider attribute is optional and `retry_mode`, `endpoints`… accept any value
at validation) and `list_config()` → `{"region"}` (3c). `schema` and `configure`
pass. `lifecycle` was a strict xfail (`KIT_BUGS`, `raises=KeyError`) until
buldoz-python#15 (649d0b5, `BULDOZ_REV` a316e2f): the import comparison read
`attributes[name].sensitive` for every key of the state, and `PlainKit.attributes`
lists the block's attributes only, so the event bus's nested block
`dead_letter_config` raised `KeyError`. The kit now compares blocks too (never
sensitive) and the lifecycle passes on Floci; `KIT_BUGS` is gone. Also passing: `unknowns`
(computed-only attributes unknown in a create plan), `composite`
(`aws_s3_bucket`, bucket + tags + its sub-resource reads in one apply),
`fault_diagnostics` (no injection: vacuous), `identity_data_source`
(`aws_caller_identity`). Skipped: `tag_after_create`, `lro`, `secrets` (no such
type in the slice). The `tagged` sample is `aws_cloudwatch_event_bus` (no list
resource: the list step is skipped); msgpack only (Terraform sends msgpack,
SDKv2 reads nothing else).
The engine-side contract — the 05 semantic operations over the plain path — is
`test_backend.py`, all green.

## CI (cost is a hard constraint)

`.github/workflows/tfaws.yml`, a workflow of its own: GitHub bills each started
job by the whole minute, so a job that starts only to skip costs a minute;
a workflow-level `paths` filter costs nothing. It runs:

- on a pull request touching `BULDOZ_REV`, `registry/tfaws/**`,
  `registry/upstream/tfplugin/**`, `packages/buldoz-tfaws/**`,
  `conformance/tfaws/**` or the workflow;
- on every push to `main`; by hand (`workflow_dispatch`);
- ◆ **not nightly**: the engine's `main` reaches tfaws through `BULDOZ_REV`
  bumps, each of which runs it. Adding `schedule` would cost ≈ 4 min a night.

The provider is never downloaded on a cache hit: `actions/cache` restores
`~/.cache/buldoz/providers` keyed by the hash of `registry/tfaws/buldoz.lock`
(+ runner OS/arch), 132 MB compressed; the installer finds its copy and makes no
registry call. A miss (a new pin) downloads 174 MB from GitHub releases, checks
the signature, unzips (≈ 10 s) and saves the cache (≈ 30 s).

Expected minutes per run (2-vCPU `ubuntu-latest`, from the local timings):
checkouts and `uv sync` ≈ 30 s, Floci ≈ 15 s, cache restore ≈ 10 s, bundle build
≈ 15–20 s, tests ≈ 105 s (the queue's lifecycle; four workers) → **≈ 3–3.5 min,
billed 4 min**; a cache miss ≈ 4.5 min, billed 5. The main `ci.yml` job is
unchanged but for the offline diagnostics tests (127 cases, 0.5 s) and the
`conformance/tfaws` tests it collects and skips. The repository is public
(standard runners are free there today); the budget is kept anyway.

## ◆ Decisions taken here (safer defaults, for review)

1. **Repository**: buldoz-aws (tf-aws.md ◆ 1, proposed there), in a package of
   its own (`buldoz-tfaws`, `Apache-2.0 AND MPL-2.0`) so the MPL bundle never
   ships in the Apache `buldoz-aws` wheel.
2. **Whole recording, whole bundle** (1,640 types), curated for the M2 set only;
   the recording is committed (1.28 MB, as the CloudFormation archive is), the
   bundle and overlay are built (as the native bundle).
3. Natural identities for IAM role and S3 bucket (measured types, tf-aws.md
   step 4's rule); IAM global; `region` read-only on the curated types.
4. Diagnostics derived from `buldoz_aws.errors` at build time (not a copied
   table: one table in this repository); expired tokens refresh credentials.
5. Floci routing by environment, not overlay; the overlay sets credentials from
   the phase (`credentials.*`) so step 12's per-phase identities apply.
6. Contract kit with the kit's own protocol-5 conversion (a test-side adapter
   until buldoz-python#14); kit assumptions and bugs as strict xfails rather
   than a weaker driver or another sample.
7. Its own CI workflow with a paths filter, push to main, no nightly.

## For step 7 (real AWS, needs Antoine's go: buldoz-testinfra `aws/`)

The runner policy needs the provider's extra calls (tf-aws.md § Test strategy:
`iam:GetUser` at configure, the S3 `GetBucket*` set and S3 Control
`ListTagsForResource`, `ec2:DescribeVpcAttribute`, route tables, ACLs…); the
overlay needs nothing more (no endpoints). The suite's names already carry the
`bdzt` prefix; IAM roles would need `/buldoz-test/` and the ceiling as
boundary (the M2 program sets `path="/"` and no boundary today, Floci only).
