# Buldoz AWS provider

Native AWS provider for [Buldoz](https://github.com/buldoz-dev/buldoz), on
botocore: the `buldoz.v1` extension plus plain tfplugin6, driven by the AWS
registry bundle (CloudFormation schemas + curated overlays).

| Path | What |
|---|---|
| `packages/buldoz-aws` | the provider (native APIs, Cloud Control path for LROs) |
| `packages/buldoz-aws/src/buldoz_aws/mappings` | declarative native mappings, one YAML per type, run by one interpreter ([docs/plan/m2-native-mapping.md](docs/plan/m2-native-mapping.md)); types that don't fit stay in `types/*.py` |
| `packages/buldoz-faultproxy` | fault-injection HTTP proxy for AWS-compatible endpoints |
| `registry/upstream/cloudformation` | vendored CloudFormation resource schemas (`SOURCES.json`) |
| `registry/aws/curated` | curated overlays (ownership, composites, normalizers) |
| `conformance/aws` | the full AWS suite, on Floci (or real AWS: `BULDOZ_TEST_REAL_AWS=1`): contract kit, engine lifecycle, drift, rebuild, credentials, secrets, Cloud Control, faults |
| `test-infra` | the nightly run on real AWS (CodeBuild, reported on GitHub): a CloudFormation bootstrap + a Buldoz stack the bootstrap's deploy job applies: [test-infra/README.md](test-infra/README.md) |
| `docs/plan` | M2 (native provider, native mappings), M3 (Cloud Control, fault proxy), M4 (real AWS) plans |

The engine repository never depends on this one: all AWS testing lives here.
CI runs the suite against the engine commit pinned in `BULDOZ_REV` on every
push, and nightly against the engine's `main`.

When a test here reveals a behaviour the engine must handle (an error path, a
retry or consistency pattern), the engine's fake provider learns to reproduce
it and an engine test covers it there (engine `docs/specs/m0/07-conformance.md`
§ Fake backend); the case stays here too, naming that engine test.

## Development

The engine repository must be checked out next to this one (`../buldoz`, or
set `BULDOZ_REPO` for the conformance helpers): the workspace takes the engine
packages from it as editable path dependencies. CI checks it out at the commit
pinned in `BULDOZ_REV`; bump that file to move to a newer engine.

```sh
podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
uv sync
BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run pytest
uvx ruff check packages conformance
uv run python -m buldoz_aws.registry.build   # rebuild the bundle after registry changes
```

License: Apache-2.0.
