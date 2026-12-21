# Draft report: AWS::EC2::SecurityGroupEgress

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-securitygroupegress.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 10 of 10 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `AuthorizeSecurityGroupEgress` (the create handler's Authorize call naming the type)
- read: `DescribeSecurityGroupRules` (the read handler's Describe call naming the type)
- delete: `RevokeSecurityGroupEgress` (the delete handler's Revoke call naming the type)
- list: `DescribeSecurityGroupRules` (the list handler)
- identifier: from the create answer (Id: TODO: identifier Id)
- read: `DescribeSecurityGroupRules` answers a list (`SecurityGroupRules`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeSecurityGroupRules` (by_ids, by_owner)

## Left to an agent or a human (6 x-draft notes)

- `create.identifier`: `Id` is not in the AuthorizeSecurityGroupEgress answer: build it (template) or read it
- `read.calls[0]`: `DescribeSecurityGroupRules` takes no member naming the object: write its parameters
- `served`: 5 properties not (fully) mapped: CidrIp, CidrIpv6, Description, DestinationPrefixListId, DestinationSecurityGroupId (report § Unmapped)
- `x-permissions.calls.AuthorizeSecurityGroupEgress`: AuthorizeSecurityGroupEgress also authorizes `ec2:CreateTags`: classify it
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `CidrIp` | not read back |
| `CidrIpv6` | not sent (neither the create call nor an update entry) |
| `Description` | not sent (neither the create call nor an update entry); no update entry (create-only in practice) |
| `DestinationPrefixListId` | not sent (neither the create call nor an update entry); not read back |
| `DestinationSecurityGroupId` | not sent (neither the create call nor an update entry); not read back |

## Curated overlay facts

```yaml
identity: {primary: [[Id]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeSecurityGroupRules
  read_operation: ec2:DescribeSecurityGroupRules
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
api_calls:
  create: ['ec2:AuthorizeSecurityGroupEgress']
  read: ['ec2:DescribeSecurityGroupRules']
  delete: ['ec2:RevokeSecurityGroupEgress']
  observe: ['ec2:DescribeSecurityGroupRules']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:AuthorizeSecurityGroupEgress
      - ec2:DescribeSecurityGroupRules
      - ec2:RevokeSecurityGroupEgress
      - ec2:UpdateSecurityGroupRuleDescriptionsEgress
    resource: arn:${aws:partition}:ec2:*:${aws:account}:security-group/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
