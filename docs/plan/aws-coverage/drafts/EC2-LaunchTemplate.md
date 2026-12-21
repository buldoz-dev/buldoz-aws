# Draft report: AWS::EC2::LaunchTemplate

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-launchtemplate.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 7 of 7 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateLaunchTemplate` (the create handler's Create call naming the type)
- read: `DescribeLaunchTemplates` (the read handler's Describe call naming the type)
- delete: `DeleteLaunchTemplate` (the delete handler's Delete call naming the type)
- list: `DescribeLaunchTemplates` (the list handler)
- identifier: from the create answer (LaunchTemplateId: $out.LaunchTemplate.LaunchTemplateId)
- read: `DescribeLaunchTemplates` answers a list (`LaunchTemplates`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeLaunchTemplates` (by_owner)

## Left to an agent or a human (4 x-draft notes)

- `served`: 3 properties not (fully) mapped: LaunchTemplateData, TagSpecifications, VersionDescription (report § Unmapped)
- `x-permissions.calls.CreateLaunchTemplate`: CreateLaunchTemplate also authorizes `ec2:CreateTags`: classify it
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `LaunchTemplateData` | no update entry (create-only in practice) |
| `TagSpecifications` | no update entry (create-only in practice) |
| `VersionDescription` | no update entry (create-only in practice) |

## Curated overlay facts

```yaml
identity:
  primary: [[LaunchTemplateId]]
  location: regional
  assigned: provider
  natural_key: [[LaunchTemplateName]]
observe:
  bulk: true
  list_operation: ec2:DescribeLaunchTemplates
  read_operation: ec2:DescribeLaunchTemplates
  selectors: [by_ids, by_owner, by_natural_key, unowned_since]
  tag_filter: server
api_calls:
  create: ['ec2:CreateLaunchTemplate']
  read: ['ec2:DescribeLaunchTemplates']
  delete: ['ec2:DeleteLaunchTemplate']
  observe: ['ec2:DescribeLaunchTemplates']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateLaunchTemplate
      - ec2:CreateLaunchTemplateVersion
      - ec2:CreateTags
      - ec2:DeleteLaunchTemplate
      - ec2:DeleteTags
      - ec2:DescribeLaunchTemplates
    resource: arn:${aws:partition}:ec2:*:${aws:account}:launch-template/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
