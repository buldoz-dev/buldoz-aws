# Terraform provider schema recordings — provider content, provider licence

Input of the tfaws registry bundle's `generated` layer
(`python -m buldoz_tfaws.build`, `generated:tfplugin:<recording>` of the
engine's registry tool, engine `docs/specs/m0/11-registry-format.md`
§ Layers). Each file is a provider's `GetProviderSchema`, `GetMetadata` and
`GetResourceIdentitySchemas` answers as recorded by `bdz-registry record`
(proto3 JSON, `type` fields as cty type JSON values). The schema — attribute
names, types and descriptions — is the provider's content and keeps the
provider's licence; it is not covered by this repository's Apache-2.0
licence. Bundles generated from these files carry the same notice
(`NOTICE.md` in the bundle) and ship apart from Apache-2.0 content (the
`buldoz-tfaws` package, licence `Apache-2.0 AND MPL-2.0`: its code is
Apache-2.0, its built bundle MPL-2.0).

## `hashicorp-aws-6.75.0.json.gz`

- Provider: `registry.opentofu.org/hashicorp/aws` 6.75.0, linux_amd64 zip
  `sha256:165a8e11567121976a305d34aad552e5ee0a1f971b74f005e0afd0492b0062be`
  (OpenTofu's signed `SHA256SUMS`, key `E3E6 E43D 84CB 852E ADB0 051D 0C0A
  F313 E5FD 9F80`; every platform's hash in `registry/tfaws/buldoz.lock`).
- Recorded: 2026-12-19, protocol 5, from the installed executable:
  `bdz-registry record --source registry.opentofu.org/hashicorp/aws
  --version 6.75.0 --licence MPL-2.0 --out hashicorp-aws-6.75.0.json.gz --
  ~/.cache/buldoz/providers/165a8e11…62be/terraform-provider-aws`.
  1,775 resource types (1,640 imported, 135 skipped: see
  `registry/tfaws/generated-report.json`), 51.8 MB of JSON, gzip without a
  timestamp.
- File sha256 `d3372699b432ee4840b98e2a51727d88d5c39a20c06a276e82bec538b77fc66b`.
- Licence: **MPL-2.0** (Copyright (c) 2017 HashiCorp, Inc.; OpenTofu's
  rebuild of the same source).

  This Source Code Form is subject to the terms of the Mozilla Public
  License, v. 2.0. If a copy of the MPL was not distributed with this file,
  You can obtain one at https://mozilla.org/MPL/2.0/.

Re-record (same command) when the pinned version changes, with the lock
(`registry/tfaws/buldoz.lock`) and the report
(`python -m buldoz_tfaws.build --write-report`);
`conformance/tfaws/test_registry.py` (`BULDOZ_TEST_TFAWS=1`) checks the file
still equals the live provider's answers.
