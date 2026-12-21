# Draft report: AWS::EC2::Route

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-route.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 17 of 17 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateRoute` (the create handler's Create call naming the type)
- read: `DescribeRouteTables` (the read handler's Describe call naming the type)
- delete: `DeleteRoute` (the delete handler's Delete call naming the type)
- list: `DescribeRouteTables` (the list handler)
- identifier: from the create answer (RouteTableId: TODO: identifier RouteTableId, CidrBlock: TODO: identifier CidrBlock)
- read: `DescribeRouteTables` answers a list (`RouteTables`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeRouteTables` (by_ids, by_owner)

## Left to an agent or a human (8 x-draft notes)

- `create.identifier`: `RouteTableId` is not in the CreateRoute answer: build it (template) or read it
- `create.identifier`: `CidrBlock` is not in the CreateRoute answer: build it (template) or read it
- `read.calls[0]`: `DescribeRouteTables` takes no member naming the object: write its parameters
- `delete`: `DeleteRoute` takes no member naming the object: write its parameters
- `list`: the list handler needs ['RouteTableId']: a `children_of` selector
- `served`: 15 properties not (fully) mapped: CarrierGatewayId, CoreNetworkArn, DestinationCidrBlock, DestinationIpv6CidrBlock, DestinationPrefixListId, EgressOnlyInternetGatewayId, GatewayId, InstanceId, LocalGatewayId, NatGatewayId, NetworkInterfaceId, OdbNetworkArn, TransitGatewayId, VpcEndpointId, VpcPeeringConnectionId (report § Unmapped)
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `CarrierGatewayId` | no update entry (create-only in practice); not read back |
| `CoreNetworkArn` | no update entry (create-only in practice); not read back |
| `DestinationCidrBlock` | not read back |
| `DestinationIpv6CidrBlock` | not read back |
| `DestinationPrefixListId` | not read back |
| `EgressOnlyInternetGatewayId` | no update entry (create-only in practice); not read back |
| `GatewayId` | no update entry (create-only in practice); not read back |
| `InstanceId` | no update entry (create-only in practice); not read back |
| `LocalGatewayId` | no update entry (create-only in practice); not read back |
| `NatGatewayId` | no update entry (create-only in practice); not read back |
| `NetworkInterfaceId` | no update entry (create-only in practice); not read back |
| `OdbNetworkArn` | no update entry (create-only in practice); not read back |
| `TransitGatewayId` | no update entry (create-only in practice); not read back |
| `VpcEndpointId` | no update entry (create-only in practice); not read back |
| `VpcPeeringConnectionId` | no update entry (create-only in practice); not read back |

## Curated overlay facts

```yaml
identity: {primary: [[RouteTableId], [CidrBlock]], location: regional, assigned: provider}
observe:
  bulk: false
  list_operation: ec2:DescribeRouteTables
  read_operation: ec2:DescribeRouteTables
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
api_calls:
  create: ['ec2:CreateRoute']
  read: ['ec2:DescribeRouteTables']
  delete: ['ec2:DeleteRoute']
  observe: ['ec2:DescribeRouteTables']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateRoute
      - ec2:DeleteRoute
      - ec2:DescribeNetworkInterfaces
      - ec2:DescribeRouteTables
      - ec2:ReplaceRoute
    resource: '*'
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
