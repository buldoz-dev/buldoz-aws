# Draft report: AWS::EC2::EIP

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-eip.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 10 of 10 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateApplicationStatusCheck` (the create handler's Create call naming the type)
- read: `DescribeAddresses` (the read handler's Describe call naming the type)
- delete: `ReleaseAddress` (the delete handler's Release call naming the type)
- list: `DescribeAddresses` (the list handler)
- tags: tag `CreateTags`, untag `DeleteTags`, read `DescribeTags` (tagging.permissions)
- tags on create: `CreateApplicationStatusCheck.TagSpecifications` (TagSpecifications)
- identifier: from the create answer (PublicIp: TODO: identifier PublicIp, AllocationId: TODO: identifier AllocationId)
- read: `DescribeAddresses` answers a list (`Addresses`): items + match on the identifier
- update: `AssociateAddress` for InstanceId
- update: `AssociateAddress` runs after create (the create handler calls it; InstanceId not in the create call)
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeAddresses` (by_ids, by_owner)

## Left to an agent or a human (9 x-draft notes)

- `create.call.params.Protocol`: required member `Protocol` matches no property
- `create.call.params.Port`: required member `Port` matches no property
- `create.identifier`: `PublicIp` is not in the CreateApplicationStatusCheck answer: build it (template) or read it
- `create.identifier`: `AllocationId` is not in the CreateApplicationStatusCheck answer: build it (template) or read it
- `update[0]`: `AssociateAddress`: what does removing InstanceId send? (registry default, `cleared`, or an `unset` call)
- `served`: 6 properties not (fully) mapped: Address, Domain, IpamPoolId, NetworkBorderGroup, PublicIpv4Pool, TransferAddress (report § Unmapped)
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `x-permissions.beyond_cfn`: actions the mapping needs that the CloudFormation handlers do not list
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `Address` | not sent (neither the create call nor an update entry) |
| `Domain` | not sent (neither the create call nor an update entry); no update entry (create-only in practice) |
| `IpamPoolId` | not sent (neither the create call nor an update entry) |
| `NetworkBorderGroup` | not sent (neither the create call nor an update entry) |
| `PublicIpv4Pool` | not sent (neither the create call nor an update entry); no update entry (create-only in practice) |
| `TransferAddress` | not sent (neither the create call nor an update entry) |

## Curated overlay facts

```yaml
identity: {primary: [[PublicIp], [AllocationId]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeAddresses
  read_operation: ec2:DescribeAddresses
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
api_calls:
  create: ['ec2:CreateApplicationStatusCheck', 'ec2:AssociateAddress']
  read: ['ec2:DescribeAddresses']
  delete: ['ec2:ReleaseAddress']
  update:tags: ['ec2:CreateTags', 'ec2:DeleteTags']
  update:attributes: ['ec2:AssociateAddress']
  observe: ['ec2:DescribeAddresses']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:AcceptAddressTransfer
      - ec2:AllocateAddress
      - ec2:AssociateAddress
      - ec2:CreateApplicationStatusCheck
      - ec2:CreateTags
      - ec2:DeleteTags
      - ec2:DescribeAddresses
      - ec2:DescribeTags
      - ec2:DisassociateAddress
      - ec2:ReleaseAddress
    resource: '*'
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
