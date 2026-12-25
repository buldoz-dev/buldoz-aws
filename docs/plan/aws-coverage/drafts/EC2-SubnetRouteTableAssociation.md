# Draft report: AWS::EC2::SubnetRouteTableAssociation

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-subnetroutetableassociation.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 3 of 3 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `AssociateRouteTable` (the create handler's Associate call naming the type)
- read: `DescribeRouteTables` (the read handler's Describe call naming the type)
- delete: `DisassociateRouteTable` (the delete handler's Disassociate call naming the type)
- list: `DescribeRouteTables` (the list handler)
- identifier: from the create answer (Id: $out.AssociationId)
- read: `DescribeRouteTables` answers a list (`RouteTables`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeRouteTables` (by_ids, by_owner)

## Left to an agent or a human (3 x-draft notes)

- `served`: 1 properties not (fully) mapped: SubnetId (report § Unmapped)
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `SubnetId` | not read back |

## Curated overlay facts

```yaml
identity: {primary: [[Id]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeRouteTables
  read_operation: ec2:DescribeRouteTables
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
api_calls:
  create: ['ec2:AssociateRouteTable']
  read: ['ec2:DescribeRouteTables']
  delete: ['ec2:DisassociateRouteTable']
  observe: ['ec2:DescribeRouteTables']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:AssociateRouteTable
      - ec2:DescribeRouteTables
      - ec2:DescribeSubnets
      - ec2:DisassociateRouteTable
      - ec2:ReplaceRouteTableAssociation
    resource: '*'
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
