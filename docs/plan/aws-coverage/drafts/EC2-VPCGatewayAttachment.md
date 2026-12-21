# Draft report: AWS::EC2::VPCGatewayAttachment

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-vpcgatewayattachment.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 4 of 4 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `AttachInternetGateway` (the create handler's Attach call naming the type)
- read: `DescribeInternetGateways` (the read handler's Describe call naming the type)
- delete: `DetachInternetGateway` (the delete handler's Detach call naming the type)
- list: `DescribeInternetGateways` (the list handler)
- identifier: from the create answer (AttachmentType: TODO: identifier AttachmentType, VpcId: TODO: identifier VpcId)
- read: `DescribeInternetGateways` answers a list (`InternetGateways`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeInternetGateways` (by_owner)

## Left to an agent or a human (9 x-draft notes)

- `create.identifier`: `AttachmentType` is not in the AttachInternetGateway answer: build it (template) or read it
- `create.identifier`: `VpcId` is not in the AttachInternetGateway answer: build it (template) or read it
- `read.calls[0]`: `DescribeInternetGateways` takes no member naming the object: write its parameters
- `delete`: `DetachInternetGateway` takes no member naming the object: write its parameters
- `delete`: `DetachInternetGateway` requires `InternetGatewayId`
- `delete`: `DetachInternetGateway` requires `VpcId`
- `served`: 2 properties not (fully) mapped: InternetGatewayId, VpnGatewayId (report § Unmapped)
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `InternetGatewayId` | no update entry (create-only in practice) |
| `VpnGatewayId` | not sent (neither the create call nor an update entry); no update entry (create-only in practice); not read back |

## Curated overlay facts

```yaml
identity: {primary: [[AttachmentType], [VpcId]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeInternetGateways
  read_operation: ec2:DescribeInternetGateways
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
api_calls:
  create: ['ec2:AttachInternetGateway']
  read: ['ec2:DescribeInternetGateways']
  delete: ['ec2:DetachInternetGateway']
  observe: ['ec2:DescribeInternetGateways']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:AttachInternetGateway
      - ec2:AttachVpnGateway
      - ec2:DescribeInternetGateways
      - ec2:DescribeVpnGateways
      - ec2:DetachInternetGateway
      - ec2:DetachVpnGateway
    resource: '*'
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
