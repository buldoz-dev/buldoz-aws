# M4 — Nightly conformance on real AWS

M2/M3 prove the provider on Floci. M4 runs the same suite on real AWS every
night, to find what an emulator cannot show (IAM eventual consistency, policy
normalization, service defaults, real error codes), and feeds each finding
back as a normalizer, a registry hint or a fake-provider behaviour with an
engine test (engine `docs/specs/m0/07-conformance.md` § Fake backend).

Decisions (Antoine, 12-14): the nightly runs **in AWS** (CodeBuild, started by
EventBridge Scheduler), results are reported **in GitHub**; a **standalone
account**, region **eu-west-1**; GitHub access through a **GitHub App** owned
by buldoz-dev. Proposals are marked ◆.

## Design

```
EventBridge Scheduler (02:30 Europe/Paris) ──StartBuild──▶ CodeBuild buldoz-nightly-aws
  role buldoz-nightly-runner (policies.py)
  1. GitHub App key (Secrets Manager) → JWT → installation token (contents:read)
  2. clone buldoz-aws main + buldoz at BULDOZ_REV; uv sync --locked
  3. pytest conformance/aws with BULDOZ_TEST_REAL_AWS=1   → results.xml
  4. sweep.py: rebuild + destroy every test stack still tagged → sweep.json
  5. report.py: token (statuses+issues, buldoz-aws only) → status + streak issue
```

Everything AWS-side is the Buldoz program `test-infra/` (stack `test-infra`):
the S3 bucket of its own state, the App secret (container only), the log
group, the two roles and their managed policies, the CodeBuild project (the
buildspec embedded, no source), the schedule, the budget. It needs the M4
types, added in parallel by `docs/plan/m4-infra-types.md`.

## Real-AWS mode of `conformance/aws`

`conformance/aws/conftest.py` has two targets:

| | Floci (CI on every push) | real AWS (nightly) |
|---|---|---|
| switch | `BULDOZ_TEST_FLOCI_ENDPOINT` | `BULDOZ_TEST_REAL_AWS=1` + `BULDOZ_TEST_AWS_ACCOUNT` |
| credentials | fixed test keys | ambient (the CodeBuild role) |
| region | eu-west-3 | `BULDOZ_TEST_AWS_REGION`, default eu-west-1 |
| store id | random per test | `BULDOZ_TEST_STORE_ID`, default `buldoznightlytests22222222` |

Real AWS is refused unless explicitly enabled: both switches together are an
error, a missing or malformed account id is an error, and STS
`GetCallerIdentity` must return that account before the first test (else the
session exits with code 4). With no switch, every test is skipped.

On real AWS, names carry the `bdzt` prefix, roles live under `/buldoz-test/`,
stacks are suffixed with the run id, and every object carries
`buldoz:managed-by=buldoznightlytests22222222`, so the sweep finds whatever a crashed test
left. Floci-only tests are skipped on real AWS ◆ (`FLOCI_ONLY` in the
conftest, each with its reason): fault injection (the proxy fronts Floci
only), the account-mismatch and per-phase-identity tests (Floci's per-key
accounts; one real account here), error mapping and secrets inventory (they
create raw objects without ownership markers, which the sweep could not
find), and the contract kit (some checks leave objects in kit stores, not
swept yet).

## Sweep

`sweep.py` lists the tagging API (and IAM roles under `/buldoz-test/`, which
the tagging API does not cover) for `buldoz:managed-by=buldoznightlytests22222222`, groups by
`buldoz:stack`, and for each stack writes a throwaway project declaring only
the AWS backend, runs `bdz state init --store-id buldoznightlytests22222222`,
`bdz state rebuild`, `bdz apply --destroy --yes`, then lists again. What is
still there is reported as left over. The sweep is Buldoz's own
ownership-and-rebuild model used for cleanup: a leftover means a delete or a
rebuild bug. Tested on Floci (`test-infra/nightly/tests/test_sweep.py`).

## Reporting

`report.py` (unit-tested against a fake GitHub API):

- a commit status `nightly-aws` on the tested buldoz-aws commit, linking to
  the CodeBuild build;
- one issue per failure streak (label `nightly-aws`, found by title if GitHub
  dropped the label): opened on the first red night with the failed tests and
  the engine/provider commits, a comment per red night, a comment and closed
  on the next green one.

A red night is a failed or errored test, no results (the suite crashed), or
◆ a sweep that failed or left objects behind. A run that fails before the
checkout (secret unreadable, GitHub down) reports nothing on GitHub; the
CodeBuild build is red in the console ◆ (an EventBridge rule on failed builds
→ issue can come later).

## Security

The runner's policy (`test-infra/policies.py`, unit-tested):

- the types under test only: EC2 VPC/subnet/security group/rules and Cloud
  Control conditioned on `aws:RequestedRegion` = the test region; SQS and S3
  on names containing `bdzt`; IAM roles under `/buldoz-test/` only;
- **no escalation**: explicit denies on attaching/putting policies, policy
  creation or versions, permissions-boundary changes, users/keys/logins,
  `iam:PassRole`, `sts:AssumeRole`. A role the tests create has no permission
  at all, so creating one grants nothing;
- no bucket exposure (bucket policies, ACLs, deleting public-access blocks
  denied; account-level S3 Block Public Access set at bootstrap);
- hands off the infrastructure: `iam:*` denied on `buldoz-nightly-*` roles and
  policies;
- reads: the App secret, its own log group, describes/lists.

◆ The directive asked for a permissions **boundary**. The M2 `Role` type does
not serve `PermissionsBoundary` yet, so the limits are the runner's own policy
with explicit denies (the runner cannot change its policy: denied). With
`PermissionsBoundary` served, the stronger form is: the runner may create
roles only with `iam:PermissionsBoundary` = a test boundary policy.

◆ EC2 is bounded by region, not by ownership tag: tag conditions on EC2
(`aws:RequestTag` / `ec2:ResourceTag`) interact with untagged security-group
rules and are worth tightening once the first real nights show which calls
need what. The account is dedicated to these tests.

Trust policies of both roles are bound to the account (`aws:SourceAccount`).
The GitHub tokens are narrowed per use (`contents:read` for the checkout;
`statuses`+`issues` on buldoz-aws only for the report), never on a command
line or in a log. The account id and the budget address are config values
set in the environment, never committed.

## Bootstrap

`test-infra/README.md`. The first apply is local with admin credentials on a
SQLite store with a fixed store id; the state then moves to the S3 bucket by
`bdz state init --store-id` (same id) + `bdz state rebuild` ◆ — `bdz state
migrate` upgrades row schemas in place, it does not copy between stores; a
`bdz state copy` would make this one step. Then the GitHub App is created,
installed on `buldoz` and `buldoz-aws`, and its key put in the secret.

## Cost (estimate)

To check against the price list before relying on it:

| Item | Estimate / month |
|---|---|
| CodeBuild arm1.small (ARM, 2 vCPU), ~20 min × 30 nights | ~600 min × ~$0.0034 ≈ **$2**, partly free tier |
| Resources under test (VPC, SG, SQS, IAM: free; S3: cents), minutes each | < $0.10 |
| Secrets Manager, 1 secret | $0.40 |
| CloudWatch Logs (30-day retention, a few MB per night) | < $0.10 |
| Scheduler, Budgets (2 free), S3 state | ~$0 |
| **Total** | **~$3** |

◆ Budget cap: `budget_usd`, default **20 USD**; e-mail at 80 % actual and
100 % forecast.

## Proposals (◆)

1. Budget cap 20 USD (config `budget_usd`).
2. Sweep failures and leftovers make the night red.
3. Floci-only tests skipped on real AWS (list above).
4. Limits by the runner's policy with explicit denies, until `Role` serves
   `PermissionsBoundary`.
5. EC2 bounded by region; tag conditions after the first real nights.
6. State moved by `init --store-id` + `rebuild`; a `bdz state copy` command.
7. Failures before the checkout visible in CodeBuild only.

## Remaining

- `test-infra/main.py` synthesizes against the in-progress types bundle
  (10 resources); planning and applying it waits for the types branch.
- The first real night: expect Forbidden errors to tune the policy, and
  findings for the normalizer catalog.
