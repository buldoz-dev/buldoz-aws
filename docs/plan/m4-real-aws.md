# M4 — Nightly conformance on real AWS

M2/M3 prove the provider on Floci. M4 runs the same suite on real AWS every
night, to find what an emulator cannot show (IAM eventual consistency, policy
normalization, service defaults, real error codes), and feeds each finding
back as a normalizer, a registry hint or a fake-provider behaviour with an
engine test (engine `docs/specs/m0/07-conformance.md` § Fake backend).

Decisions (Antoine, 12-14): the nightly runs **in AWS** (CodeBuild, started by
EventBridge Scheduler), results are reported **in GitHub**; a **standalone
account** (an AWS *project* account: one assigned region, **eu-north-1** — the stack follows the region it is created in, nothing names it); GitHub access through a **GitHub App** owned
by buldoz-dev. Then (12-14): the infrastructure is **split** into a
CloudFormation bootstrap deployed by hand by root and a Buldoz stack applied
every night by a deploy job, every role it creates bounded by a **ceiling**
(§ Design). Proposals are marked ◆ (proposal).

Then (12-19): the infrastructure moved out of this repository into
[buldoz-dev/buldoz-testinfra](https://github.com/buldoz-dev/buldoz-testinfra),
one folder per provider (`aws/` holds everything below, `shared/` the code no
cloud decides: GitHub reporting, results, schedule, deploy runner, nuke and
sweep frames); `aws/MIGRATION.md` there is the bootstrap update that points
the CodeBuild jobs at it. The conformance suites stay here: the nightly checks
this repository out at the tested commit and runs `conformance/aws` from it.
Paths below such as `nightly/sweep.py` are in buldoz-testinfra's `aws/`.

## Design

Two layers (decision 12-14: `test-infra` changes with every family of types
under test, the owner has only root on the account and wants no long-lived
secret on the laptop):

```
bootstrap.cfn.yaml — CloudFormation stack buldoz-bootstrap, by hand in the console, rarely
  state bucket · ceiling (permissions boundary) · deploy role · GitHub App secret (empty)
console, by hand: budget buldoz-bootstrap-cost (AWS::Budgets::Budget is refused by CloudFormation in eu-north-1)
  CodeBuild buldoz-bootstrap-deploy ◀──StartBuild── schedule buldoz-nightly-deploy (test-infra, 02:30
                                     Europe/Paris; the first deploy by hand)
    role buldoz-bootstrap-deploy
    1. GitHub App key → installation token (contents:read); clone buldoz-testinfra main + buldoz-aws main
       + buldoz at BULDOZ_REV
    2. deploy.py: bdz state init (first run) → bdz plan --out → guard → bdz apply <plan file>
       of the Buldoz stack test-infra (store s3://<bucket>/test-infra)
    3. status deploy-test-infra on the buldoz-testinfra commit (+ the streak issue in buldoz-aws on failure)
    4. StartBuild buldoz-nightly-aws with PROVIDER_REF = the buldoz-aws commit and TESTINFRA_REF = the
       buldoz-testinfra one, unless the latest nightly-aws status of both is green and < 7 days old
       (BULDOZ_NIGHTLY_FORCE=1 overrides)

buldoz-testinfra aws/ — Buldoz stack test-infra, applied by step 2
  runner role /buldoz-test/buldoz-nightly-runner (boundary: the ceiling) + policy (policies.py)
  CodeBuild buldoz-nightly-aws (nightly/buildspec.yml) + log group
  schedule buldoz-nightly-deploy + role /buldoz-test/buldoz-nightly-scheduler (boundary: the ceiling,
    which denies StartBuild of the deploy project to every other principal)
    1. token → clone buldoz-testinfra at TESTINFRA_REF + buldoz-aws at PROVIDER_REF + buldoz at BULDOZ_REV;
       uv sync --locked (in buldoz-aws)
    2. pytest conformance/aws with BULDOZ_TEST_REAL_AWS=1   → results.xml
    3. sweep.py: rebuild + destroy every test stack still tagged → sweep.json
    4. janitor.py: aws-nuke removes what is left but the allowlist → janitor.json
    5. report.py: status nightly-aws on both commits + streak issue (buldoz-aws)
```

### Trust chain

1. **Root** (MFA, no keys) creates and updates `buldoz-bootstrap` by hand: the
   only way to change the ceiling, the deploy role, the deploy job or the
   budget.
2. **The deploy role** is assumable only by the CodeBuild project
   `buldoz-bootstrap-deploy` of this account (`aws:SourceArn`), which runs the
   template's own buildspec.
3. It runs **`main` of buldoz-testinfra** (the program and `deploy.py`) with
   the provider bundle and workspace of **`main` of buldoz-aws**: write access
   to either `main` is the root of trust for everything below; the template
   bounds what they can reach.
4. It may create or change roles **only under `/buldoz-test/buldoz-nightly-*`
   and only with the ceiling as boundary**; it cannot remove a boundary, touch
   users or keys, or change any bootstrap resource.
5. So **the runner** acts at most within the ceiling: this region, no
   account/billing/identity, IAM writes under `/buldoz-test/` only, hands off
   the bootstrap. The ceiling is **self-propagating**: it denies `CreateRole`
   without itself as boundary, so every role a bounded role creates (the
   tests' roles included) is bounded too, whatever policies, trust or
   `PassRole` later runner policies allow: creating a role, granting it
   AdministratorAccess and assuming it still ends inside the ceiling.

Residual (accepted): a role's trust policy has no IAM condition key, so a
malicious `main` could let another account assume a `/buldoz-test/` role;
that role is still capped by the ceiling. The ceiling would be an SCP with an
organization; the account has none.

## Real-AWS mode of `conformance/aws`

`conformance/aws/conftest.py` has two targets:

| | Floci (CI on every push) | real AWS (nightly) |
|---|---|---|
| switch | `BULDOZ_TEST_FLOCI_ENDPOINT` | `BULDOZ_TEST_REAL_AWS=1` + `BULDOZ_TEST_AWS_ACCOUNT` |
| credentials | fixed test keys | ambient (the CodeBuild role) |
| region | eu-west-3 | `BULDOZ_TEST_AWS_REGION`, default `AWS_REGION` (the account's) |
| store id | random per test | `BULDOZ_TEST_STORE_ID`: one per build, `buldoznightly` + 13 characters of the build id's digest (`sweep.store_id_for`, the buildspec); default `buldoznightlytests22222222` (the one id of the runs before 12-18) |
| role boundary | none | `BULDOZ_TEST_ROLE_BOUNDARY` (required): the ceiling, on every role a test creates |

Real AWS is refused unless explicitly enabled: both switches together are an
error, a missing or malformed account id is an error, and STS
`GetCallerIdentity` must return that account before the first test (else the
session exits with code 4). With no switch, every test is skipped.

On real AWS, names carry the `bdzt` prefix, roles live under `/buldoz-test/`,
stacks are suffixed with the run id, and every object carries
`buldoz:managed-by=<the build's store id>`, so the sweep finds whatever a crashed test
left. The suite runs on 4 xdist workers (`-n 4 --dist loadgroup`; tests bound
by an account quota (`quota(name)` marker, EC2: 5 VPCs) or listing the whole account (`account_wide`) share one, see `conformance/aws/conftest.py`;
`PYTEST_ARGS`, a StartBuild override, ends the command line. The contract kit's objects carry the same marker there (its samples the
prefix too). Floci-only tests are skipped on real AWS ◆ (`FLOCI_ONLY` in the
conftest, each with its reason): fault injection and the Cloud Control
recordings (the proxy fronts Floci only; a queue through Cloud Control without
the proxy runs on both, its update on real AWS only), the account-mismatch and
per-phase-identity tests (Floci's per-key accounts; one real account here),
error mapping and secrets inventory (they create raw objects without
ownership markers, which the sweep could not find), and the role boundary
test (it sets boundaries other than the ceiling, which the runner may never
do).

## Sweep

`sweep.py` lists the tagging API (and IAM roles under `/buldoz-test/` but
test-infra's own `buldoz-nightly-*`, which the tagging API does not cover) for
`buldoz:managed-by` = this build's store id, and the stores of the nightly's
other builds once over (prefix `buldoznightly`; CodeBuild
`ListBuildsForProject` + `BatchGetBuilds`: a store whose build is
`IN_PROGRESS`, or of no build among the 25 latest (one started since), is left
alone, `running` in sweep.json; the janitor keeps its objects too and its real
run deletes only what its guard passed on the dry run), groups by store and
`buldoz:stack`, and for each stack (4 at a time) writes a throwaway project declaring only
the AWS backend, runs `bdz state init --store-id <its store>`,
`bdz state rebuild`, `bdz apply --destroy --yes`, then lists again. What is
still there is reported as left over; a call that fails while listing is
recorded (`errors`, a red night) and the sweep goes on. One night at a time:
the deploy starts no nightly while a build of it runs (`nightly_running`; a
project `ConcurrentBuildLimit` of 1 would also stop a start by hand, but the
CodeBuild type's served subset lacks that property ◆). A build started by hand
may still overlap; the rules above keep the two apart. The sweep is Buldoz's own
ownership-and-rebuild model used for cleanup: a leftover means a delete or a
rebuild bug. Tested on Floci (`nightly/tests/test_sweep.py`).

Two cases a rebuild + destroy cannot remove (night of 12-17): two objects
claiming one address are a conflict rebuild never resolves (engine RB-03) —
the kit makes them on purpose (`identify_recover`) and by reusing the stacks
`kit-plan`/`kit-import` night after night — so the sweep deletes the pids of
the rebuild's conflicts directly, through the provider's own delete (KMS:
`ScheduleKeyDeletion`), after the destroy (`direct` in sweep.json); an object
already being deleted (a KMS key pending deletion keeps its tags for 7 days,
a secret scheduled for deletion) is neither swept again nor left over
(`deleting`).

Time budget (12-16): each stack costs a rebuild (~3 min on real AWS); a red
night leaves many, and that night the sweep ran into the build's timeout (45
min then), so report.py never ran. The nightly project's timeout is now 90
min (`main.py`, `NIGHTLY_TIMEOUT_MINUTES`, also passed to the build as
`BULDOZ_NIGHTLY_TIMEOUT_MINUTES`), and the sweep spends at most until 5 min
before it (`--budget-seconds`, default from `CODEBUILD_START_TIME` and that
timeout, 30 min outside CodeBuild; 15 min since the janitor, 12-17): no stack is started after that, a running
stack's commands are cut at it, and those stacks are reported as `pending`
in sweep.json, listed by report.py but not red (the next night's sweep picks
them up). Not `success` either: the commit status is `pending`. The deploy
skips the nightly for a week after a `success` on the same commit, which left
such stacks a week (code review of 12-17); after a `pending` the next night runs. A faster sweep (one owned-types query instead of a rebuild per
stack) waits on the engine's tag index.

## Cleanup layers

Decision (12-17): three layers, each independent of the one before, so a
leftover goes even when Buldoz itself is broken:

1. **teardown**: each test destroys its stack;
2. **sweep** (above): Buldoz's rebuild from the tags + destroy; kept because
   it tests `state rebuild` every night;
3. **janitor** (`nightly/janitor.py`): [aws-nuke](https://github.com/ekristen/aws-nuke)
   (MIT) deletes every object of the types under test in the account, but an
   allowlist. No tag, no Buldoz: what a crashed create never tagged goes too
   (12-17: three days of contract-kit queues, topics, buckets and nine keys
   were still there).

**Binary**: `aws-nuke.toml` pins the release (v3.69.1) and the SHA-256 of
its linux amd64 and arm64 archives (the projects run on either `BuildArch`);
janitor.py downloads the one for the machine, refuses any other digest and
extracts the binary only. Updating: the steps in the file's header.

**Scope ◆: an explicit list of types**, not aws-nuke's ~600 with excludes.
`TYPES_BY_STATEMENT` maps each runner statement that creates something to
the aws-nuke types removing it (EC2 VPC/subnet/security group, KMS key, SNS
topic, SQS queue, S3 bucket, IAM role/attachment/inline policy/managed
policy, log group, secret, CodeBuild project, schedule, budget); a test fails
when a write statement has no entry. What the runner cannot create, the tests
cannot leave; the full set would need delete rights on everything (the
runner's policy is least privilege), would turn every type it may not touch
into a red night of AccessDenied, and could reach what an Organization member
account must keep. Regions: the test region and `global` (IAM, budgets).

**Filters** (generated in janitor.py from policies.py's names; either keeps
an object):

- *scope*: what the runner may not delete anyway: names without `bdzt` (queues,
  topics, buckets, log groups, secrets, projects, schedules outside the
  `default` group, budgets), IAM outside `/buldoz-test/`;
- *allowlist*: the bootstrap (names containing `buldoz-bootstrap`, the tag
  `aws:cloudformation:stack-name=buldoz-bootstrap`), test-infra (names
  containing `buldoz-nightly`, the tags `buldoz:stack=test-infra` and its store
  id), the account's roles (paths `/aws-service-role/`, `/aws-reserved/`,
  `/managed/`, `/service-role/`; `AccountFullAccessRole`,
  `OrganizationAccountAccessRole`, `AWSManagedAccount…`, prefixes
  `AWSReservedSSO_`, `AWSReservedSSM_`, `AWSServiceRoleFor`,
  `CloudFormationRoleManager-`), the console's `cf-templates-` bucket, the
  default VPC and its subnets, default security groups, AWS-managed keys and
  keys already pending deletion.

The scope alone keeps the bootstrap and the account's roles; the allowlist
alone keeps everything (tested on a fixture of every object the account held
on 12-17, and on every named resource of bootstrap.cfn.yaml). Nothing
Organization-wide is in the types (the ceiling denies `organizations:*`
anyway), nor CloudTrail or Config.

**Run**: a dry run (its list in the log and the report), then a **guard** ◆
re-checks that list in plain Python, without aws-nuke's filter engine (a
protected word, tag, default VPC part, AWS key or out-of-scope object), and
refuses the run, red, if anything matches or more than 300 objects would go;
then `--no-dry-run --no-prompt --max-wait-retries 60`. The account must be
the only one in the config (aws-nuke refuses any other). It has no alias, so
the alias check is bypassed for that account only (`--no-alias-check` +
`bypass-alias-check-accounts`); aws-nuke also wants a non-empty blocklist,
which holds `000000000000` (no real account).

**Time**: the sweep stops 15 min before the build's timeout, the janitor
runs until 5 min before it (`sweep.default_budget`, `JANITOR_RESERVE` = 10
min). Under 2 min left it does not start; a run cut at the budget reports what
it did not finish; neither is red (the next night's).

**Report** ◆: aws-nuke's failures (an object it could not delete, the guard,
a download refused, an error it logged) turn the night red; its known error
lines on the bootstrap's roles (the ceiling denies listing their policies)
are warnings. What it removed is listed in the status (`janitor: 3 removed`)
and in the issue, not red: the sweep already reds what it tagged and could
not delete.

**Permissions**: the deletes are the types' own (on `bdzt` names, the test
path, the region); the runner's policy gains list calls only:
`iam:ListAccountAliases`, `iam:ListAttachedRolePolicies`,
`iam:ListRolePolicies`, `kms:ListAliases`, `kms:ListGrants`,
`sqs:ListQueueTags`, `logs:DescribeLogStreams`. **The ceiling needs no
change.** Optional, to silence the bootstrap warnings (a stack update by
root): add `iam:ListAttachedRolePolicies, iam:ListRolePolicies,
logs:DescribeLogStreams` to `HandsOffTheBootstrap`'s `NotAction` (reads of
the roles' policy names and of the log group's stream names, not of events).

**Checks**: unit tests (config, fixture of protected names, guard, output
parsing, budget, download and checksum, report); on Floci, the real aws-nuke
in dry run against an account of its own (Floci maps a 12-digit access key to
an account): every protected object kept, exactly the test objects listed
(`BULDOZ_TEST_AWS_NUKE=<binary> BULDOZ_TEST_FLOCI_ENDPOINT=… pytest
aws/nightly/tests/test_janitor.py` in buldoz-testinfra). Never run against the real
account by hand: the first night is its first real run, read the dry-run list
in the log.

## Reporting

`report.py` (unit-tested against a fake GitHub API):

- a commit status `nightly-aws` on the tested buldoz-aws commit and on the
  buldoz-testinfra commit the night ran, linking to the CodeBuild build;
- one issue per failure streak in buldoz-aws (label `nightly-aws`, found by title if GitHub
  dropped the label): opened on the first red night with the failed tests and
  the engine/provider commits, a comment per red night, a comment and closed
  on the next green one.

A red night is a failed or errored test, no results (the suite crashed), or
◆ a sweep that failed or left objects behind, or a janitor that failed; stacks
the sweep's time budget did not reach and what the janitor removed are
listed, not red. A run that fails before the
checkout (secret unreadable, GitHub down) reports nothing on GitHub; the
CodeBuild build is red in the console ◆ (an EventBridge rule on failed builds
→ issue can come later).

## Security

**The ceiling** (`buldoz-bootstrap-ceiling`, bootstrap.cfn.yaml, each
statement commented there and asserted by `deploy/tests/test_bootstrap.py`):
allow `*`, then deny: other regions than the stack's (global services
excepted: IAM, STS, Budgets, CloudFront, Route 53); Organizations, account,
billing, cost, support, IAM Identity Center; IAM writes and `iam:PassRole`
outside `/buldoz-test/`; users, access keys, login profiles; removing a
boundary or setting another one; **creating a role without the ceiling as
boundary**; everything on the bootstrap's resources (name prefix
`buldoz-bootstrap`, the stack itself, so the ceiling's own versions and
deletion too) but reading the GitHub App secret and the configuration reads
a list makes on every object of its type (bucket configuration, role and
policy, project, log group tags, schedule, budget; never the bucket's objects
or policy): one unreadable object leaves the list incomplete (night of 12-15).
Since the security review of 12-17 it also keeps every bounded role off
test-infra (`HandsOffTestInfra`: its roles and policies under
`/buldoz-test/buldoz-nightly-*`, the nightly project, its log group, the deploy
schedule; reads and the nightly's log lines only, so no change, `PassRole` or
`AssumeRole` of them), gives the App key and those log lines to the runner
alone (`OnlyTheRunner`), never attaches test-infra's or the bootstrap's
policies elsewhere, and denies sharing with another account where IAM can
tell (`NoSharing`, `FunctionsForServicesOnly`; README § External access). The
runner's documents do not bind the roles the tests create (any inline policy),
so these limits must live in the ceiling; `deploy/tests/test_escalation.py`
evaluates the documents together and plays the attack paths.

**The deploy role** (inline policy in the template): reads (IAM, CodeBuild,
Logs, Scheduler listings, `sts:GetCallerIdentity`); `iam:CreateRole` /
`PutRolePermissionsBoundary` on `role/buldoz-test/buldoz-nightly-*` with
`iam:PermissionsBoundary` = the ceiling (and an explicit deny otherwise);
role and policy writes under `/buldoz-test/buldoz-nightly-*`, attachments of
those policies only (`iam:PolicyARN`); `iam:PassRole` of those roles to
CodeBuild/Scheduler; CodeBuild projects, log groups `/buldoz/buldoz-nightly*`
and schedules `buldoz-nightly-*`; the state bucket's objects; the secret's
value. Explicit denies: no boundary removal, no users or keys, nothing but
data-plane use of the bootstrap's resources (so not itself, the ceiling, the
deploy project, the bucket or its policy, the secret or its policy, the
budget). It is not bounded by the ceiling ◆: it needs the state bucket, which
the ceiling closes; its own document is root-reviewed in the template.

**The runner's policies** (`policies.py`, unit-tested; two
managed policies, `buldoz-nightly-runner` and `buldoz-nightly-runner-infra`:
one holds 6144 characters at most), inside the ceiling:

- the types under test only: EC2 VPC/subnet/security group/rules, KMS keys
  (no name to scope by; no key policy change, no use of the keys) and Cloud
  Control conditioned on `aws:RequestedRegion` = the test region; SQS, SNS
  and S3 on names containing `bdzt`; IAM roles under `/buldoz-test/` only;
- the M4 infrastructure types on names containing `bdzt`: log groups,
  secret containers (never a value: no `Get`/`PutSecretValue`), CodeBuild
  projects (no `StartBuild`), schedules, budgets; managed policies and
  role policies under `/buldoz-test/` only, attached only to roles there and
  only if they are under `/buldoz-test/` but not test-infra's own
  (`iam:PolicyARN`), `iam:PassRole` of those roles to CodeBuild and Scheduler
  only (`iam:PassedToService`);
- reads of every object of the listed types (roles, buckets' configuration,
  topics, keys): finding the owned objects (observe `by_owner`, `state
  rebuild`, the sweep) reads them all, and one denied read makes the list
  incomplete: `--strict` refuses the run, rebuild misses the type (first
  night, 12-15);
- **no escalation**: explicit denies on permissions-boundary changes,
  users/keys/logins and their policies, `sts:AssumeRole`; every IAM write
  and `iam:PassRole` outside `/buldoz-test/` (the ceiling denies them too);
  attaching a policy from outside `/buldoz-test/` (AWS managed ones such as
  `AdministratorAccess` included) or test-infra's own;
- **every role the tests create carries the ceiling**: `TestRolesBounded`
  denies `CreateRole` otherwise (repeating the ceiling's `EveryNewRoleBounded`),
  and in real-AWS mode the conformance fixtures set `PermissionsBoundary` from
  `BULDOZ_TEST_ROLE_BOUNDARY` (required there; the nightly project sets it to
  the ceiling; no boundary on Floci);
- no bucket exposure (bucket policies, ACLs, deleting public-access blocks
  denied; account-level S3 Block Public Access set by hand, README § 1);
- hands off the infrastructure: everything but `iam:Get*`/`iam:List*`
  denied on `/buldoz-test/buldoz-nightly-*` roles and policies (the runner
  shares the path with the roles the tests create; listing roles reads them);
- reads: the App secret (by ARN), its own log group, describes/lists.

◆ EC2 is bounded by region, not by ownership tag: tag conditions on EC2
(`aws:RequestTag` / `ec2:ResourceTag`) interact with untagged security-group
rules and are worth tightening once the first real nights show which calls
need what. The account is dedicated to these tests.

Trust policies are bound to the account (`aws:SourceAccount`) and, for the
deploy and runner roles, to their CodeBuild project (`aws:SourceArn`). The
GitHub tokens are narrowed per use (`contents:read` for the checkout;
`statuses`+`issues` on buldoz-aws and buldoz-testinfra only for the reports), never on a command
line or in a log. The checkout token leaves git's configuration and is revoked
(`DELETE /installation/token`) as soon as the four repositories are fetched,
before any of their code runs; the report token is minted in `post_build`
only. The account id is a pseudo parameter and the budget address
lives only in the console budget: neither is committed.

### ◆ Token vending: the runner without the App key

Today the runner holds `secretsmanager:GetSecretValue` on the App key for the
whole build, and the tests run as the runner: a test (or a dependency it
imports) could read the key and mint any token the App's installation allows.
Proposed:

- A Lambda function `buldoz-bootstrap-github-token` in the bootstrap (so the
  ceiling's `HandsOffTheBootstrap` covers it once `function:buldoz-bootstrap-*`
  joins its resources), with its own role, the only principal besides the
  deploy role allowed `GetSecretValue` on the key (the ceiling's
  `OnlyTheRunner` then names that role instead of the runner).
- Invoked by the runner alone: the function's resource policy names the
  runner role, and the ceiling denies `lambda:InvokeFunction` on it to any
  other bounded principal.
- Request `{"purpose": "checkout" | "report", "build": $CODEBUILD_BUILD_ID}`.
  The function checks that the build is IN_PROGRESS in project
  `buldoz-nightly-aws` (`codebuild:BatchGetBuilds`) and hands out a token
  narrowed by purpose, never by the caller's choice:
  - `checkout`: `contents:read` on the four repositories;
  - `report`: `statuses:write` and `issues:write` on buldoz-aws and buldoz-testinfra.

  One token per purpose and build: a conditional write in a small DynamoDB
  table, or the build's tags. Each call is logged (purpose, build, token
  expiry; never the token).
- The runner loses `GetSecretValue`. The buildspec and report.py call
  `aws lambda invoke` instead of signing a JWT, and the openssl code leaves
  the nightly buildspec. The deploy project keeps its own path (unbounded,
  root-reviewed).

What remains: during its build, a test can still obtain one report token,
which can write statuses and issues on buldoz-aws and buldoz-testinfra for at most an hour. It can
no longer obtain the key, nor any other repository or permission.

## Bootstrap and deploy

buldoz-testinfra's `aws/README.md`, for the owner (root, console only): root hygiene;
CloudFormation *Create stack* → *Upload a template file* with
`bootstrap.cfn.yaml` (region-pinned links; a `Rules` assertion refuses any
region rule: the account's region; termination protection); the GitHub App; its key put in
the secret through the console's key/value editor (the jobs rebuild the
PEM's line breaks); the first deploy started from the console.

The secret is `AWS::SecretsManager::Secret` with neither `SecretString` nor
`GenerateSecretString`: CloudFormation creates it empty and never holds,
writes or overwrites the value. The state bucket is `Retain` on delete and
replace.

`deploy/buildspec.yml` is embedded verbatim in the template ◆ (a test
compares them): token and checkout only (buldoz-testinfra and buldoz-aws
`main` side by side), so it changes rarely; the steps after the checkout are
`deploy/deploy.py` from buldoz-testinfra's `main`, run in buldoz-aws's
workspace. `deploy.py`:

- **store**: an empty `s3://<bucket>/test-infra` is initialised with the
  stack's fixed store id `m2gza2chktjdn7z6vmuvdztsad` (so a lost store is
  rebuilt from the ownership tags with the same id);
- **plan → guard → apply** ◆: `bdz --json plan --out`, the plan rendered in
  the log by `bdz show`, then refused if it deletes, replaces or releases
  anything (or has blocked actions) unless the build is started with
  `BULDOZ_DEPLOY_ALLOW_DESTRUCTIVE=1`; the runner role is `protect`-ed too,
  so the engine refuses to plan its deletion or replacement at all; then
  `bdz apply <plan file>`: exactly the plan in the log. Drift is reverted,
  not a failure (no `--strict`);
- **report**: status `deploy-test-infra` on the deployed buldoz-testinfra
  commit ("test-infra applied: 1 update"); a failure (stage, message, planned
  actions) opens or comments the same failure-streak issue as the nightly ◆
  (in buldoz-aws), and the nightly is
  not started ◆; a green deploy does not close the streak, the next green
  night does;
- **nightly**: `StartBuild` of `buldoz-nightly-aws` with `PROVIDER_REF` = the
  buldoz-aws commit and `TESTINFRA_REF` = the buldoz-testinfra commit just
  deployed ◆, so the night tests the code whose permissions were just
  applied.

Moving from the earlier single-stack layout: it was never applied on real
AWS; a rehearsal of it must be removed first (its role and policy names
collide with the new ones under another path): apply the old program
reduced to its state bucket, which deletes the rest.

## Checks

All in buldoz-testinfra (its CI runs ruff, these tests and cfn-lint):

- `uvx cfn-lint aws/bootstrap.cfn.yaml`: clean.
- `aws/deploy/tests/test_bootstrap.py` reads the template (a YAML
  loader with CloudFormation's tags) and asserts the ceiling's denies and
  conditions, the deploy role's boundary condition and denies, the names, the
  empty secret, the embedded buildspec, no account id or address.
- `aws/deploy/tests/test_deploy.py`: deploy.py against a fake bdz, S3
  and GitHub; the buildspecs' PEM rebuild run in bash with openssl.
- Floci 2.6.0 rehearsal (12-14): `CreateStack` of the template (named IAM
  capability, termination protection) completes; every resource is created
  with its properties (bucket encryption/versioning/public-access block and
  policy, ceiling, roles and trust, project with its environment and the
  buildspec byte for byte, log group retention, secret) except the
  budget, which Floci stubs; Floci ignores `Rules` (an eu-north-1 stack is
  not refused) and puts `{}` in the secret CloudFormation creates without a
  value (real AWS: no version). Then `deploy.py --no-report` with the
  outputs as config, on the bucket the stack created: first run `state init`
  + `applied: 4 create` (runner under `/buldoz-test/` with the ceiling as
  boundary and its project-bound trust, policy at
  `policy/buldoz-test/buldoz-nightly-runner`, project, log group); since the
  schedule moved into test-infra (12-15, ARM machines): `applied: 7 create`, the
  schedule `buldoz-nightly-deploy` targeting the deploy project through
  `role/buldoz-test/buldoz-nightly-scheduler` (ceiling as boundary, trust on
  `schedule-group/default`), second run
  `no changes`, `StartBuild` of the nightly with `PROVIDER_REF`; a renamed
  log group is refused by the guard (`replace.create logs; replace.delete
  logs`), a changed runner path by `plan.protected`. IAM policies are not
  evaluated by Floci: the ceiling and the deploy role's limits are only
  checked statically until the first real deploy.

## Cost (estimate)

To check against the price list before relying on it:

| Item | Estimate / month |
|---|---|
| CodeBuild general1.small (`BuildArch`; ARM listed for eu-north-1: $0.00365/min there vs $0.005 x86, public price list 12-15), ~20 min nightly + ~3 min deploy × 30 nights | ~700 min × ~$0.005 ≈ **$3.5** (ARM ≈ $2.4), partly free tier |
| Resources under test (VPC, SG, SQS, IAM: free; S3: cents), minutes each | < $0.10 |
| Secrets Manager, 1 secret | $0.40 |
| CloudWatch Logs (30-day retention, a few MB per night) | < $0.10 |
| Scheduler, Budgets (2 free), S3 state | ~$0 |
| **Total** | **~$3** |

◆ Budget cap: **20 USD**, made by hand in the console (README § 2b; CloudFormation refuses
`AWS::Budgets::Budget` in eu-north-1); the console template mails at 85 % and 100 % actual and
100 % forecast.

## Findings of the second night (12-16)

Ten failures, none a missing permission to grant; each behaviour the engine
must handle went into the engine's fake provider with an engine test
(buldoz branch `fix/fake-aws-lags`; `BULDOZ_REV` moves to it once merged):

| Failure | Cause | Fix |
|---|---|---|
| Kit: recover by tags `not_found`, `ListResource` `[]` right after `CreateQueue` | `ListQueues` + `ListQueueTags` (searches) miss a new queue for a while; `GetQueueAttributes` by URL sees it | registry `observe.lag: PT1M` on the queue: the executor and recover search again for that long before resending a create or abandoning it (engine EN-44, fake `list_lag`); the kit waits `AwsDriver.lag_s` (90 s on real AWS) before concluding (engine CF-02) |
| `test_drift_reverted_and_strict`: VisibilityTimeout 99 after the revert | `SetQueueAttributes` shows "up to 60 seconds" later (15 min for `MessageRetentionPeriod`); the engine's read-back had the fresh value (no perpetual-diff warning in the log), the test's own read right after did not | the test reads until 3 agreeing reads (`eventually`, 120 s); the engine reads a write back again when it differs on a type with `observe.lag`, keeping the fresh observation (EN-45, fake `lag results`) |
| Budget lifecycle/drift/rebuild: `NotificationsWithSubscribers` never matches, drift `replace.delete` | `DescribeNotificationsForBudget` leaves `ThresholdType` out when it is `PERCENTAGE` (Terraform's AWS provider fills it the same way) | the Budget read fills `PERCENTAGE`; registry nested default `/NotificationsWithSubscribers/*/Notification/ThresholdType` (engine RG-10: nested defaults on both sides of the diff and the post-apply check) |
| KMS `update_and_delete`, `lifecycle`: `kms:PutKeyPolicy` AccessDenied | not the policy: an update leaving the key policy out (provider-computed, no default) reset it to the mapping's default policy, a `PutKeyPolicy` nobody asked for | `_changes` skips an absent provider-computed property without a default; the runner keeps no `PutKeyPolicy` (a key policy can open a key to other accounts), the ceiling is unchanged |
| KMS `test_drift_reverted`: key still disabled after the revert | KMS is eventually consistent (seconds, sometimes minutes); the read-back saw `Enabled` true (no warning), the test's read did not | the test reads eventually; registry `observe.lag: PT1M` on the key (EN-45) |

What only a real night confirms: how long `ListQueues` lags (90 s assumed,
undocumented), that the SQS and KMS reads settle within the test's 120 s,
that a budget created with `PERCENTAGE` plans empty, and that no
`PutKeyPolicy` is sent any more (CloudTrail, or the absence of AccessDenied).

## Findings of the third night (12-17)

47 passed, 5 failed; the sweep deleted nothing and reported 37 objects left.

| Finding | Cause (proved) | Fix |
|---|---|---|
| Kit `identify_recover`: recover by `pid_expected` → `THROTTLED`; plain `lifecycle` (json, msgpack): `list: Throttled: RequestThrottled` | real SQS throttling (`RequestThrottled`) while the kit polled for the list lag; the engine retries `Throttled`, the kit, playing the engine, did not | engine (`fix/nightly-3-engine`): both kits ask a throttled answer again after `retry_after`, else a growing pause, up to 60 s; never a plain `ApplyResourceChange` (no client token); error-class checks see injected classes as they come (CF-02, fake test) |
| `test_rebuild_lists_only_the_types_the_index_names`, `test_rebuild_from_tags_after_losing_the_store`: every row but `jobs` | the queue was created seconds before the rebuild (CloudTrail `CreateQueue` 02:06:26 / 02:07:10, failures by 02:07:49); `ListQueues` lags `CreateQueue`, and both the owner listing and the natural-key lookup (by_natural_key listed every queue) went through it | mapping `lookup`: SQS `by_natural_key` through `GetQueueUrl` + read (checked read-only on the test account); rebuild with the IR then finds `jobs` by name |
| Sweep: 9 kit objects (3 SQS, 3 S3, 3 SNS) and 9 enabled KMS keys kept | conflicts: `kit-import`, `kit-plan` (fixed stacks) and each `identify_recover` stack hold several objects per address; rebuild never resolves a conflict, so no row and nothing to destroy (reproduced read-only: `bdz state rebuild` of `kit-import` → one conflict of 6 pids, 0 rows) | the sweep deletes the conflicts' pids through the provider |
| Sweep: 18 KMS keys reported left over | `PendingDeletion` keys keep their tags (7-day window) | `deleting`, not `left`; such stacks are not swept again |
| Sweep: VPC `vpc-02caac6d45d4a73c1` kept since 12-15 | the drift test of the first night (killed by the timeout) removed its `buldoz:address` tag; rebuild skipped every owned object without an address marker; no dependency (only its default SG and main route table), and CloudTrail shows no `DeleteVpc` ever tried | engine: such an object is rebuilt `owned, address unknown` (or placed by its natural key with the IR), RB-14; the sweep's destroy then deletes it (needs `BULDOZ_REV` past that engine change) |

The build timeout: every nightly build so far ran with `timeoutInMinutes`
45 although the project said 60, then 90. CloudTrail: the deploy job's
`StartBuild` carries only `environmentVariablesOverride` (no
`timeoutInMinutesOverride`), its response already says 45, the project's
`UpdateProject` (90) came 4 s before; the deploy project's own builds get its
30. Nothing in deploy.py, the buildspecs or the template sets 45, and the
account's CodeBuild quotas show nothing either (build timeout 2160, default):
CodeBuild applies a 45-minute cap to this project's builds for a reason not
visible to the reader role. `OBSERVED_TIMEOUT_MINUTES` stays 45.

Checked again after the fifth build (12-17 22:45, read-only): all five
nightly builds ran with `timeoutInMinutes` 45 (queued 480) while the project
said 60, then 90 (CloudTrail: no `UpdateProject` of the nightly ever named 45;
the StartBuild of 21:45:15Z carried no override and answered 45, the project
read back 90 at 21:45:09Z). No applied CodeBuild quota names a timeout (the
default `Build timeout in minutes` is 2160; `Concurrently running builds for
ARM/Small` is 15, so runs may overlap). Every build so far was started by the
deploy job; none from the console, so a cap on builds started by a role
session cannot be told apart from one on the project. The deploy job now asks
the timeout explicitly (`timeoutInMinutesOverride` = 90) and logs the build's
own value (`nightly started: <id> (timeout N min)`): if it still says 45, a
build started from the console (`buldoz-test-root`) tells which; until a build
shows 90, `OBSERVED_TIMEOUT_MINUTES` stays 45.

## Findings of the night of 12-18 (main ed0f843, before review 12-18)

123 passed, 31 failed, all in the per-type matrix (its first real night).

| Finding | Cause (proved) | Fix |
|---|---|---|
| Kit and plain checks of Lambda Function / EventSourceMapping / Permission, CodeBuild Project, Scheduler Schedule (26): "The role defined for the function cannot be assumed by Lambda", "CodeBuild is not authorized to perform: sts:AssumeRole on service role", "The execution role you provide must allow AWS EventBridge Scheduler to assume the role" | IAM propagation: the kit tests create the role need and the subject seconds apart, with no engine to play the registry's consistency pairs (the engine runs of the same types got past it: CodeBuild and Scheduler passed, Lambda's create was retried 7 times, then failed on KMS below); the sample's trust names the three services and the role carries the ceiling | the kit tests play the pairs themselves for what they create (test_matrix.py `Pairs`); plain mode outside the tests has no engine: ◆ the provider SDK's plain surface could retry a pair's classes within its window (buldoz-python) |
| Engine Lambda Function / EventSourceMapping: `kms:CreateGrant` explicit deny in the ceiling | Lambda creates a grant on `aws/lambda` with the caller's credentials when a function has environment variables; the ceiling's `NoSharing` (deployed 12-18 07:02) denies every `CreateGrant` | ◆ ceiling: deny `CreateGrant` only outside `kms:ViaService` of Lambda in the region (test-infra, proposal) |
| IAM Role update: `iam:UpdateAssumeRolePolicy` explicit deny (runner `NoEscalation`) | IAM answered the three trust principals in another order; before review 12-18 the update sent every property that differed as-is, so a description change re-sent the trust | already fixed by review 12-18 (`_changes` compares normalized: `iam_policy@1` sorts principals); pinned by a test |
| Plain IAM Role lifecycle: "read after create differs" | the same reordering between two `GetRole` | the plain surface keeps the known spelling of a value equal once normalized (provider.py `Plain._equivalent`) |
| Secrets Manager Secret update / plain lifecycle: `Description = 'app key'` | CloudTrail: `UpdateSecret` "app key v2", then `DescribeSecret` the same second answered the old description | an update's read-back reads again (≈10 s at most) while a value just sent does not show (cloud.py `_read_updated`) |
| Kit `create_and_observe` of SNS Topic and Secret: `by_ids: observations []` | the kit's missing identifier `kit-missing-…` is no ARN (`GetTopicAttributes`: `InvalidParameter`) and, for the secret, outside the runner's `*bdzt*` resources (`DescribeSecret`: `AccessDenied`, CloudTrail); one failed read fails the whole `by_ids` | ◆ contract kit (buldoz-python): derive the missing identifier from the created one |

The janitor's `AccessDenied` on the bootstrap roles' policy lists are its
known benign warnings (`BENIGN`): the night was red for the tests only.

## Findings of the run of 12-18 (b) (main 97427a6)

145 passed, 10 failed, all in the per-type matrix.

| Finding | Cause (proved) | Fix |
|---|---|---|
| Lambda EventSourceMapping, every kit, plain and engine test (6): "The function execution role does not have permissions to call ReceiveMessage on SQS" | not IAM propagation: the sample's role had no policy at all (the ceiling bounds, it grants nothing; the queue has no policy). CloudTrail: each create retried for the pair's two minutes, never accepted. Floci does not check | the sample's function shares its role with a managed policy granting `sqs:ReceiveMessage`, `DeleteMessage`, `GetQueueAttributes`, attached before the mapping (samples `share`, programs `depends_on` on every need) |
| Plain CodeBuild Project lifecycle: "no-op plan must equal the prior state" | `BatchGetProjects` answers `privilegedMode: false` for a project created without it (Floci leaves it out): the state's `Environment` differed from the configuration | read back unset; registry nested default `/Environment/PrivilegedMode: false`; the plain surface keeps a known spelling equal once nested defaults are filled |
| Plain Secret lifecycle: `Description = 'app key'` after the update | the fix of 12-18 covers the update's read-back; the provider SDK's plain update answers one more read, which lagged | the plain surface reads again while a value set does not show (cloud.py `read_after_update`) |
| Kit Secret `update_and_delete`: "deleted object must be Absent" | a forced `DeleteSecret` is asynchronous: `DescribeSecret` still answered the secret (no `DeletedDate`), and the cleanup's second `DeleteSecret` found it | the delete waits until the secret reads as gone or scheduled (≤ 60 s) |
| Plain IAM Role lifecycle: import `AssumeRolePolicyDocument` principals in another order | import knows no earlier spelling: it answers IAM's (`codebuild, scheduler, lambda`), the state keeps the configuration's (`lambda, codebuild, scheduler`); equal once normalized (`iam_policy@1`) | ◆ contract kit (buldoz-python): compare the import equivalently (a driver hook over the registry normalizers), or require a no-op plan of the configuration over the imported state |

## Findings of the run of 12-18 (c)

157 passed, 1 failed.

| Finding | Cause (proved) | Fix |
|---|---|---|
| Engine `test_lifecycle_create_noop_update_destroy`: the second `run(case="update")` planned `jobs` (SQS Queue) again | `SetQueueAttributes` propagates for up to 60 s, reads answering the old and the new value in turn meanwhile. CloudTrail: one `CreateQueue` (`VisibilityTimeout` 30), one `SetQueueAttributes` (60) and no second one: past the update's read-back waiting for 60 and the engine's lag wait (EN-45), the next plan read 30 and planned the update; its apply read 60 and sent nothing. Not a normalizer gap: the no-op plan after the create was empty and only `VisibilityTimeout` changed | mapping `settle: {reads: 6, every: 5}` (Terraform's SQS waiter): the update's read-back answers once 6 reads in a row, 5 s apart, show the values set, or one does past `observe.lag` (PT1M); at most 90 s, cut at the engine's deadline (cloud.py `_read_settled`). An SQS attribute update takes ≥ 25 s, on Floci too. `MessageRetentionPeriod` (up to 15 min) can still show stale past that: the next plan's update then reads the new value and sends nothing |

## Findings of the run of 12-18 (d) (PR #9, engine f30fcd1)

157 passed, 2 failed. Not the engine change (buldoz#10: registry-hash check,
provider `PYTHONPATH` + `BULDOZ_AWS_REGISTRY`): the plain test launches the
provider without the engine, the matrix engine test sets
`BULDOZ_AWS_REGISTRY` itself (an explicit value wins), both pass on Floci
with f30fcd1, and the AWS calls show reads trailing writes.

| Finding | Cause (proved) | Fix |
|---|---|---|
| Plain `SecretsManager.Secret` lifecycle: "import: Description = 'app key', want 'app key v2'" | CloudTrail: `UpdateSecret`, then three `DescribeSecret` within the second: the update's read-back and the SDK's read after it showed `app key v2`, the import's `app key` again (reads answer old and new in turn). Same lag as the update failures of runs 12-18 and (b) | mapping `settle: {reads: 5, every: 2}` and registry `observe.lag: PT30S` (Secret declared none: `settle` needs it) |
| Engine `test_engine[KMS.Key]`, stage `back`: the no-op plan (asked until empty) was empty, the apply right after planned an action on `subject` | CloudTrail on the key: `UpdateKeyDescription` + `DisableKeyRotation` (back), then no write until the teardown's `ScheduleKeyDeletion` 4 s later: the apply read an old value again and sent nothing. The read-back waited for one read of `Description` only; `EnableKeyRotation`, removed, was never waited for | mapping `settle: {reads: 5, every: 2}` (Terraform's KMS waiters: 5 in a row); the read-back waits for a removed property's registry default (cloud.py `_waited`, spec § 11) |

## Findings of the run of 12-19 (ESM `identify_recover`)

One failed test, a different one from the two runs before it the same day.

| Finding | Cause (inferred; to confirm in CloudTrail) | Fix |
|---|---|---|
| Kit `test_kit[Lambda.EventSourceMapping-identify_recover]`: the check's second create (`desired("b")`, its own queue) answered `ALREADY_EXISTS`, "An event source mapping with SQS arn (…-b-queue) and function (…) already exists … UUID …" | Not list lag: the recover by tags waits `lag_s` (30 s) and had found the first mapping. The kit sends a create twice only on `Throttled` (no lookup: 05 says a throttled create made nothing), on `Transient` after a lookup finding nothing (the lookup by the shared markers finds the first mapping, so never here), or on a consistency pair's `Invalid`. The create made the mapping, then its `wait` polled `GetEventSourceMapping`, which shares Lambda's 15 req/s control-plane quota with every Lambda test running in parallel: a `TooManyRequestsException` there was raised as the create's error, `Throttled` without an identifier; the kit sent the create again and Lambda refused the duplicate. The engine does the same (it would then adopt the mapping by its markers; a type without a natural key would get a second object). On Floci, a 429 injected on the first two polls made 3 `CreateEventSourceMapping` | the mapping interpreter's `wait` takes a poll answered `Throttled` or `Transient` as no answer: polled again (at least `retry_after` later), never raised; out of time, `WaitTimeout` (`OperationInProgress`: the engine looks before sending again). Mapping spec § 9.6, vectors `create-poll-throttled`, `delete-wait-throttled-timeout`, Floci fault test `test_a_mapping_whose_poll_is_throttled_is_created_once`. ◆ Left: a `Throttled` from a call after the object was made outside a wait (`after_create` entries: KMS Key, Lambda Function, IAM Role…) still says nothing was made; and the kit (buldoz-python) does not play the engine's `AlreadyExists` → `identify(recover)` → ours |

## Findings of the run of 12-28 (PR #59, 4 workers)

297 passed, 4 failed, all `--strict` runs refused with `aws.default
aws:AWS::IAM::Role by_owner: Throttled Throttling after 8 attempts`
(`test_owned_types` after its rebuild, `test_engine[Lambda.Function]`,
`[Lambda.EventSourceMapping]`, `[IAM.ManagedPolicy]` at their drift step).
Not #59 (a normalizer); main's nightly the same night was green.

| Finding | Cause | Fix |
|---|---|---|
| A Role by_owner refused by IAM's throttle 8 reads in a row, at every strict run the drift step asked for during 120 s | A Role by_owner is ListRoles, one ListRoleTags per role outside `/aws-service-role/` (10 of the account's 22 at rest, plus the workers' test roles), then GetRole, ListRoleTags, ListAttachedRolePolicies, ListRolePolicies (+ GetRolePolicy each) per owned role: ~15–25 IAM calls, 8 in flight. IAM's quotas are the account's (a global service): one throttled call makes the listing `Partial`, and the engine reads a listing again **whole** (05 § observe ◆). Its pauses were on the connect-timeout scale, uniform in `[0, min(2 s, 0.05 s · 2^n)]`: ≤ 7.1 s over the 8 reads, ~3.5 s expected, each re-read ~20 calls again. Three workers in their drift loops kept IAM throttled for minutes | engine (buldoz#70): a `Throttled` read pauses on the throttle scale, the plain kit's `[0, min(4 s, 0.25 s · 2^n)]` (≤ 19.5 s, ~10 s expected). Provider: an owned object's full read takes the `tag_reads` answers instead of asking again (one call less per owned object); a listing's reads stop at the first failure in time (`fanout.py`; `Executor.map` waited in item order) and run in copies of the request's context, so a native listing's reads are progress steps too (they were not) |

Not taken: the Tagging API does not index IAM roles (tagindex.py
`NOT_INDEXED`); `GetAccountAuthorizationDetails` answers every role's tags
in one call but needs a permission that reads every policy of the account;
retrying a throttled call inside the provider contradicts 05 (the extension
never retries inside: the engine does, and drives the rates).

## Flakes

**Decided (Antoine, 12-23): A, strict.** Any failed test turns the run red; no
rerun, no retry, no quarantine. A timing failure on real AWS is a missing wait
that a user's apply would meet too, so each one is fixed in the engine or the
provider (a settle, a retry on the documented error, a consistency rule in the
registry), never absorbed by the test harness. Context: three real-AWS runs on
12-19 each failed exactly one test, a different one each time, from AWS timing
(IAM propagation, an STS connect timeout, a throttled poll); each was such a gap
and each was fixed.

Options weighed:

| Option | What it does | Hidden real bug |
|---|---|---|
| **A. Strict (kept)** | any failed test: red, streak issue | nothing hidden; one throttled call blocks a day's work |
| B. One rerun of the failed tests, reported as flakes | failed tests run once more in the same build; passed on rerun = green with a flake note | the first failure stays on record, but the night is green |
| C. Retries inside the tests (`pytest-rerunfailures`) | each failed test retried at once on its worker | retry invisible in the junit totals |
| D. Quarantine (known flaky tests `xfail`) | the test runs, its failure ignored | hides exactly the bugs these runs found |

<details><summary>The rejected B design (kept for reference)</summary>

**Recommendation: B**, with what keeps a real bug visible:

- **Rerun pass.** `test-infra/nightly/buildspec.yml`: when the suite fails with
  at most 3 failed or errored tests (more is a systemic failure: no rerun, red),
  run those node ids (from `results.xml`) once more, serially (`-n 0`: less of
  the contention that caused them), before the sweep (which then covers both
  passes), into `rerun.xml`. Every test makes uniquely named objects and
  cleans up in `finally`, so a rerun is safe.
- **Verdict** (`report.py`): failed in both passes, or errored in the rerun:
  red, as today. Failed then passed: flaky. A night with flakes only is
  green; the commit status description says it (`158 passed, 1 flaky:
  test_kit[Lambda.EventSourceMapping-identify_recover]`). Sweep leftovers
  and janitor failures stay red whatever the tests did (an object a flaky
  test leaked is a provider bug).
- **Filed, never silent.** One issue per flaky test id (label
  `nightly-aws-flake`, found by title), a comment per flaky night with the
  first attempt's error and traceback head (redacted), the build link and
  the commits. A green night does not close it: a person does, with the
  finding written down here (cause, fix or accepted).
- **Escalation.** The same test flaky twice in 7 nights (counted from its
  issue's comments: no new state), or flaky the night after its issue was
  closed: red. A repeated timing failure is a missing wait, not noise.
- **Tests:** `report.py` unit tests against the fake GitHub API (both
  passes, flake only, flake + leftover, escalation, too many failures: no
  rerun); the node ids read from a junit file with failures and errors.

The change lives in test-infra (the owner reviews it); nothing in the suite
changes. Until it lands, A holds: a one-off failure is fixed, as today.

</details>

## Proposals (◆)

1. Budget cap 20 USD (console, README § 2b).
2. Sweep failures and leftovers make the night red.
3. Floci-only tests skipped on real AWS (list above; `test_role_boundary`
   joins it: the runner may not set a boundary other than the ceiling).
4. The ceiling propagates itself (`CreateRole` only with it as boundary);
   the tests' roles carry it through `BULDOZ_TEST_ROLE_BOUNDARY`.
5. EC2 bounded by region; tag conditions after the first real nights.
6. Failures before the checkout visible in CodeBuild only.
7. The deploy role is not bounded by the ceiling (it needs the state
   bucket); its document is in the template.
8. The deploy buildspec embedded in the template, the rest in `deploy.py`.
9. The deploy refuses deletes, replaces, releases and blocked actions unless
   `BULDOZ_DEPLOY_ALLOW_DESTRUCTIVE=1`; the runner role is `protect`-ed.
10. A failed deploy feeds the nightly's streak issue and skips the night.
11. The nightly tests the deployed commit (`PROVIDER_REF`).
12. Write access of the deploy role narrowed to the stack's names
    (`buldoz-nightly-*`), not all of `/buldoz-test/`.
13. The janitor's types are an explicit list matching the runner's write
    statements, filtered by scope and allowlist; a Python guard re-checks
    the dry run and caps a night at 300 removals.
14. What the janitor removes is listed, not red; its failures are red.
15. The janitor's time comes from the sweep's (10 min).
16. A test failing once then passing on a single rerun of the failed tests is
    a timing failure: red, fixed in the engine or provider (§ Flakes, strict).

## Remaining

- The first real deploy: expect Forbidden errors to tune the deploy role (the
  calls Buldoz makes while observing), then the first real night: Forbidden
  errors to tune the runner policy, and findings for the normalizer catalog.
- `aws.iam.Role` removed `PermissionsBoundary` from a program means "no
  longer managed" (a `record`, engine 08 § Diff), not "remove the boundary";
  removing one takes `DeleteRolePermissionsBoundary` by hand (denied to every
  automation role anyway).
