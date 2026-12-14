# Buldoz AWS provider

Native AWS provider for [Buldoz](https://github.com/buldoz-dev/buldoz), on
botocore: the `buldoz.v1` extension plus plain tfplugin6, driven by the AWS
registry bundle (CloudFormation schemas + curated overlays).

| Path | What |
|---|---|
| `packages/buldoz-aws` | the provider (native APIs, Cloud Control path for LROs) |
| `packages/buldoz-faultproxy` | fault-injection HTTP proxy for AWS-compatible endpoints |
| `registry/upstream/cloudformation` | vendored CloudFormation resource schemas (`SOURCES.json`) |
| `registry/aws/curated` | curated overlays (ownership, composites, normalizers) |
| `conformance/aws` | the full AWS suite on Floci: contract kit, engine lifecycle, drift, rebuild, credentials, secrets, Cloud Control, faults |
| `docs/plan` | M2 (native provider) and M3 (Cloud Control, fault proxy) plans |

The engine's own CI runs one AWS smoke test against a pinned commit of this
repository; the thorough AWS testing lives here.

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
