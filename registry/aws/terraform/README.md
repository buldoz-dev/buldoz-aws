# The Terraform map (tfmap) of hashicorp/aws

What `bdz convert` and `bdz import terraform` know about each Terraform type
the native `aws` types replace (engine
[11 § Terraform map](https://github.com/buldoz-dev/buldoz/blob/main/docs/specs/m0/11-registry-format.md#terraform-map),
[tf-convert § The tfmap artifact](https://github.com/buldoz-dev/buldoz/blob/main/docs/plan/tf-convert.md#the-tfmap-artifact),
build step C5). One file per Terraform resource type, `<tf_type>.yaml`; data
sources under `data/`.

- `generated:` — rewritten by `uv run python -m buldoz_aws.registry.tfmap
  [<tf_type>…]` (every file present without arguments; `--check` fails when
  one is stale, and so does `test_tfmap.py`). The draft matches the recorded
  hashicorp/aws schema (`registry/upstream/tfplugin`: names, types and
  nesting only, never a description) against the native entry: the
  ranking's CloudFormation type for a `same` row, attribute renames through
  `names` and the hand-written `classic_aliases`, `json_string` and
  `number_string` codecs, units in names, nested blocks, `tags`,
  `name_prefix` → autoname, computed attributes → `ignore`, `refs`. What it
  cannot place is left out. `property` and `none` rows get no generated
  part.
- `curated:` — by hand, wins per key (per attribute in `attrs`, `refs`,
  `drop`; `null` removes a generated key): `id` refs, the `import` rule (the
  Terraform import-ID format → the native primary identifier), `property`
  targets (parent, `parent_by`, item, exclusivity, method), `plain` and
  mechanism decisions, `drop` reasons, `state_only`.

`_provider.yaml` holds the provider-level keys, curated only:
`account_from` (tf-import ◆6), how `bdz import terraform` reads a
provider's account from its resources' `arn` when the state has no
`aws_caller_identity`, and `exclude`, the types whose `arn` names another
account's object (an argument such as an event target's target; a
subscription under the topic owner's account). `test_tfmap.py` checks that
every `arn` argument in the recorded schema is excluded.

The registry build compiles the files into the bundle's `tfmap.json`,
listed in the manifest's `files` and **outside the root**: editing the map
moves no program's pin. The exception is the `classic_aliases` its
top-level renames generate (rule 10), which do move the root.

Entries so far: the IAM and Organizations types of an organization member
account stack (C5's first set), `curated`, not yet `verified` (the read
oracle, tfaws read vs native read, is still to build).

Licence: Apache-2.0. Terraform attribute names, types and nesting are schema
facts (aws-coverage ◆10, decided 12-22); no MPL text or code is copied.
