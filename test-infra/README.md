# Test infrastructure

The nightly run of `conformance/aws` on real AWS, in the standalone test
account (eu-west-1), defined as a Buldoz program. Design, costs and security:
[docs/plan/m4-real-aws.md](../docs/plan/m4-real-aws.md).

| Path | What |
|---|---|
| `main.py`, `buldoz.toml` | the stack `test-infra`: state bucket, GitHub App secret, log group, runner role + policy, CodeBuild project, scheduler role + policy + schedule, budget |
| `policies.py` | the IAM documents (what the tests may do), unit-tested |
| `nightly/buildspec.yml` | the CodeBuild job: token → checkout → tests → sweep → report |
| `nightly/sweep.py` | destroys what the tests left, found by Buldoz ownership tags |
| `nightly/report.py` | commit status `nightly-aws` + one issue per failure streak |

`main.py` needs the M4 types (`aws.iam.ManagedPolicy`, `aws.logs.LogGroup`,
`aws.codebuild.Project`, `aws.scheduler.Schedule`,
`aws.secretsmanager.Secret`, `aws.budgets.Budget`).

## Bootstrap (once, by hand, with admin credentials)

CodeBuild cannot create the role it runs as, so the first apply is local.
`<account>` is the test account id, never committed.

```sh
cd buldoz-aws/test-infra          # buldoz (the engine) checked out beside buldoz-aws
export AWS_PROFILE=<admin profile of the test account>
export BULDOZ_CONFIG_AWS__ACCOUNT=<account>
export BULDOZ_CONFIG_BUDGET_EMAIL=<address for budget alerts>

# 0. Account guard rails the program does not manage
aws s3control put-public-access-block --account-id <account> --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

# 1. First apply on a local SQLite store, with a fixed store id
#    (a store id is 26 characters of a-z and 2-7; this one is the stack's for good)
uv run bdz state init --store-id m2gza2chktjdn7z6vmuvdztsad
uv run bdz plan --out .                       # review it; writes test-infra.<hash>.bdz-plan
uv run bdz apply test-infra.*.bdz-plan
rm test-infra.*.bdz-plan

# 2. Move the state into the bucket it just created: same store id, rows rebuilt
#    from the ownership tags (the schedule, untagged, by its name from the program)
export BULDOZ_STORE="s3://buldoz-test-infra-<account>/test-infra?region=eu-west-1"
uv run bdz state init --store-id m2gza2chktjdn7z6vmuvdztsad
uv run bdz state rebuild
uv run bdz apply --yes                        # no cloud change: writes the stack's exports,
                                              # which rebuild does not restore
uv run bdz plan                               # expect "No changes."
rm -r .buldoz                                 # the SQLite store is no longer the truth
```

`bdz state migrate` is not a store-to-store copy (it upgrades row schemas in
place), hence `init --store-id` + `rebuild` (proposal: a `bdz state copy`).

## GitHub App

Create it in the buldoz-dev organization settings → Developer settings →
GitHub Apps → New:

- **Name** `buldoz-nightly`; homepage: the repository URL; **Webhook**: off.
- **Repository permissions**: Contents *read*, Commit statuses *read & write*,
  Issues *read & write* (Metadata *read* is implied).
- **Where can it be installed**: only this account.

Then *Install* it on buldoz-dev, **only select repositories**: `buldoz` and
`buldoz-aws`. Note the App id (App settings page) and the installation id (the
number at the end of the installation's settings URL), and generate a private
key (`.pem`). Each token the job mints is narrowed further: contents read for
the checkout; statuses and issues on buldoz-aws only for the report.

Put the key in the secret, then delete the file:

```sh
jq -n --arg app_id <app id> --arg installation_id <installation id> --rawfile private_key app.pem \
  '{app_id: $app_id, installation_id: $installation_id, private_key: $private_key}' \
| aws secretsmanager put-secret-value --region eu-west-1 --secret-id buldoz-nightly/github-app \
    --secret-string file:///dev/stdin
shred -u app.pem
gh label create nightly-aws --repo buldoz-dev/buldoz-aws --description "nightly real-AWS run"
```

## Running it

- The schedule starts the job every night at 02:30 Europe/Paris (30-minute
  window). By hand: `aws codebuild start-build --project-name buldoz-nightly-aws`.
- Results: the `nightly-aws` status on the tested buldoz-aws commit, and an
  open issue labelled `nightly-aws` while nights are red.
- Later changes to this stack: `bdz plan --out` / `bdz apply <plan>` with the
  S3 store, from the same admin profile.
