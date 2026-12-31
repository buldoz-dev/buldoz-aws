<p align="center">
  <a href="https://buldoz.dev">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/buldoz-logo-dark.svg">
      <img src=".github/buldoz-logo.svg" alt="Buldoz" width="240">
    </picture>
  </a>
</p>

<p align="center"><a href="https://buldoz.dev">buldoz.dev</a></p>

# Buldoz AWS provider

Native AWS provider for [Buldoz](https://github.com/buldoz-dev/buldoz), on
botocore: the `buldoz.v1` extension plus plain tfplugin6, driven by the AWS
registry bundle (CloudFormation schemas + curated overlays). Every
CloudFormation type Cloud Control can provision is served: natively when
the provider has native code for it (a declarative mapping, 18
types), by the generic Cloud Control tier otherwise (~1,700 types;
`docs/plan/m2-cloudcontrol-generic.md`).

| Path | What |
|---|---|
| `packages/buldoz-aws` | the provider (native drivers, generic Cloud Control tier) |
| `packages/buldoz-aws/src/buldoz_aws/mappings` | declarative native mappings, one YAML per type, run by one interpreter ([docs/plan/m2-native-mapping.md](docs/plan/m2-native-mapping.md)); a type that doesn't fit would get a hand-written driver in `types/` (none today) |
| `packages/buldoz-aws/src/buldoz_aws/permissions` | least-privilege permissions (engine spec 18): derivation from the mappings at build time (`derive.py` → `derived.json`), `Permissions` answers, `aws-iam-policy` render, `SimulatePrincipalPolicy` check ([docs/plan/m7-aws-permissions.md](docs/plan/m7-aws-permissions.md)) |
| `packages/buldoz-faultproxy` | fault-injection HTTP proxy for AWS-compatible endpoints |
| `packages/buldoz-tfaws` | **tfaws**: the unmodified hashicorp/aws Terraform provider through the engine's plain-provider layer, a user escape hatch beside the native provider — its registry bundle (types `tfaws:aws_*`, generated from the provider's schema: MPL-2.0) and plain-provider overlay, built by `python -m buldoz_tfaws.build` ([docs/plan/tfaws.md](docs/plan/tfaws.md)) |
| `registry/upstream/cloudformation` | CloudFormation schemas pinned for the natively implemented types (`SOURCES.json`) |
| `registry/upstream/service-reference` | AWS Service Authorization Reference files of the services the provider calls, gzipped, pinned (`SOURCES.json`; `scripts/sync_service_reference.py`) |
| `registry/aws/permissions-crosscheck.json` | derived permissions vs the CloudFormation handler permissions, per type, each difference explained (checked) |
| `registry/upstream/cloudformation-archive` | the whole CloudFormation schema archive, used verbatim, pinned by digest in `SOURCES.json` and fetched on first build (not tracked: `buldoz_aws/registry/inputs.py`) |
| `registry/aws/generated-report.json` | root, counts and skipped types of the registry build (checked; the bundle is not) |
| `registry/aws/curated` | curated overlays (ownership, composites, normalizers, front-end method names: [docs/plan/m2-aws.md § Method names](docs/plan/m2-aws.md#method-names)) |
| `registry/aws/terraform` | the **Terraform map** (tfmap): one file per hashicorp/aws type (`data/` for data sources), a `generated:` part drafted by `python -m buldoz_aws.registry.tfmap` from the recorded schema and the native entry, a `curated:` part by hand; compiled into the bundle's `tfmap.json` (outside the root), read by `bdz convert` and `bdz import terraform` (engine 11 § Terraform map, docs/plan/tf-convert.md) |
| `registry/upstream/tfplugin` | hashicorp/aws's recorded schema answers (MPL-2.0, `NOTICE.md`), the tfaws generated layer |
| `registry/tfaws` | tfaws: curated layer (the M2 type set), overlay base, provider pin (`buldoz.lock`), build report |
| `conformance/aws` | the full AWS suite, on Floci (or real AWS: `BULDOZ_TEST_REAL_AWS=1`): contract kit, engine lifecycle, drift, rebuild, credentials, secrets, Cloud Control, faults |
| `conformance/tfaws` | tfaws on Floci (`BULDOZ_TEST_TFAWS=1`; its own CI workflow, `.github/workflows/tfaws.yml`): contract kit (plain mode), backend operations, engine lifecycle, drift, rebuild |
| `conformance/aws/samples` | per-type test data, one YAML per type (`AWS/<Service>/<Type>.yaml`, format in `conformance/aws/matrix.py`): the matrix (`test_matrix.py`) runs the contract kit and the engine lifecycle over each; a natively served type needs one. `BULDOZ_MATRIX=changed\|sentinel\|full\|smoke` picks which types (default `changed`: the types touched vs `origin/main`, plus the sentinel set on a shared-code change; `BULDOZ_MATRIX_SHARD=k/n` for a share); checks Floci cannot pass are listed in `floci-divergences.yaml`; `python -m conformance.aws.coverage` lists what each native type still lacks |
| `docs/plan` | M2 (native provider, native mappings, generic Cloud Control tier), M3 (Cloud Control, fault proxy), M4 (real AWS), M7 (permissions) plans |

The engine repository never depends on this one: all AWS testing lives here.
The infrastructure that runs these suites nightly on a real AWS account (the
CloudFormation bootstrap, the `test-infra` Buldoz stack, the CodeBuild jobs,
the janitor and the sweep) lives in
[buldoz-dev/buldoz-testinfra](https://github.com/buldoz-dev/buldoz-testinfra)
(`aws/`): the nightly checks this repository out at the tested commit and runs
`conformance/aws` from here.
CI runs the suite against the engine commit pinned in `BULDOZ_REV` on every
push, and nightly against the engine's `main`.

When a test here reveals a behaviour the engine must handle (an error path, a
retry or consistency pattern), the engine's fake provider learns to reproduce
it and an engine test covers it there (engine `docs/specs/m0/07-conformance.md`
§ Fake backend); the case stays here too, naming that engine test.

## Development

The engine repository must be checked out next to this one (`../buldoz`, or
set `BULDOZ_REPO` for the conformance helpers), and the Python packages
repository next to it (`../buldoz-python`: the `buldoz` front-end,
`buldoz-core`, `buldoz-provider`): the workspace takes their packages as
editable path dependencies. CI checks the engine out at the commit pinned in
`BULDOZ_REV`, and buldoz-python at the commit that engine commit pins in its
own `BULDOZ_PYTHON_REV` (one source of truth); bump `BULDOZ_REV` to move to a
newer engine.

```sh
git clone git@github.com:buldoz-dev/buldoz.git ../buldoz
git -C ../buldoz checkout "$(cat BULDOZ_REV)"
git clone git@github.com:buldoz-dev/buldoz-python.git ../buldoz-python
git -C ../buldoz-python checkout "$(cat ../buldoz/BULDOZ_PYTHON_REV)"
```

```sh
podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
uv sync
BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run pytest -n 4 --dist loadgroup -m "not timing" && uv run pytest -m timing   # as CI; or serial: plain `uv run pytest`
uvx ruff check .
uv run python -m buldoz_aws.registry.build                  # rebuild the bundle
uv run python -m buldoz_aws.registry.build --write-report   # … and the tracked report + tag table, after registry changes
uv run python -m buldoz_aws.registry.build --check          # does a clean build give the recorded report?
uv run python -m buldoz_aws.permissions.derive --write      # derived.json + cross-check, after a mapping or x-permissions change
uv run python scripts/sync_service_reference.py --refresh   # fetch the service reference again (then derive --write)
uv run python scripts/input_diff.py /tmp/stage --fetch --bundle   # what upstream moved since the vendored inputs (the weekly refresh's report)
BULDOZ_AWS_RECORD=conformance/real-exchanges BULDOZ_MATRIX=full BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 \
  uv run pytest conformance/aws/test_matrix.py -k SQS.Queue   # record the AWS exchanges of these tests (replayed by -m offline)
```

The registry bundle (`src/buldoz_aws/bundle`, ~30 MB) is built, not checked
in: the test session builds it when it is missing or stale (`conftest.py`),
and a wheel build needs it built first. A stale bundle cannot run or ship: the
provider refuses to start from a checkout whose bundle is not the build the
report records (rebuild it), and CI checks that the wheel carries that build
(`--verify`; the Terraform map too: it is outside the root, so the report
records its hash). A change to the registry sources, the
importer or the build tool that moves the bundle's root fails the tests until
`registry/aws/generated-report.json` is regenerated and its diff reviewed.

License: Apache-2.0, except hashicorp/aws's schema content, MPL-2.0: the recording in
`registry/upstream/tfplugin` (its `NOTICE.md`) and the tfaws bundle built from it.
