# Draft report: AWS::EC2::VPCEndpoint

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-vpcendpoint.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 18 of 18 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateVpcEndpoint` (the create handler's Create call naming the type)
- read: `DescribeVpcEndpoints` (the read handler's Describe call naming the type)
- delete: `DeleteVpcEndpoints` (the delete handler's Delete call naming the type)
- list: `DescribeVpcEndpoints` (the list handler)
- tags: tag `CreateTags`, untag `DeleteTags`, read `None` (tagging.permissions)
- tags on create: `CreateVpcEndpoint.TagSpecifications` (TagSpecifications)
- identifier: from the create answer (Id: $out.VpcEndpoint.VpcEndpointId)
- read: `DescribeVpcEndpoints` answers a list (`VpcEndpoints`): items + match on the identifier
- update: `ModifyVpcEndpoint` for PolicyDocument, IpAddressType, DnsOptions, PrivateDnsEnabled
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeVpcEndpoints` (by_ids, by_owner)
- codecs: PolicyDocument: json (schema type vs API type)

## Left to an agent or a human (5 x-draft notes)

- `read.calls[0].absent_if`: `State` values ['Deleting', 'Deleted']: an object being deleted reads as gone; check (and whether delete must read first)
- `update[0]`: `ModifyVpcEndpoint`: what does removing PolicyDocument, IpAddressType, DnsOptions, PrivateDnsEnabled send? (registry default, `cleared`, or an `unset` call)
- `served`: 3 properties not (fully) mapped: RouteTableIds, SecurityGroupIds, SubnetIds (report § Unmapped)
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `RouteTableIds` | no update entry (create-only in practice) |
| `SecurityGroupIds` | no update entry (create-only in practice); not read back |
| `SubnetIds` | no update entry (create-only in practice) |

## Curated overlay facts

```yaml
identity: {primary: [[Id]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeVpcEndpoints
  read_operation: ec2:DescribeVpcEndpoints
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
timeouts: {create: PT210M, update: PT210M, delete: PT210M}
api_calls:
  create: ['ec2:CreateVpcEndpoint']
  read: ['ec2:DescribeVpcEndpoints']
  delete: ['ec2:DeleteVpcEndpoints']
  update:tags: ['ec2:CreateTags', 'ec2:DeleteTags']
  update:attributes: ['ec2:ModifyVpcEndpoint']
  observe: ['ec2:DescribeVpcEndpoints']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateTags
      - ec2:CreateVpcEndpoint
      - ec2:DeleteTags
      - ec2:DeleteVpcEndpoints
      - ec2:DescribeSecurityGroups
      - ec2:DescribeSubnets
      - ec2:DescribeVpcEndpoints
      - ec2:DescribeVpcs
      - ec2:ModifyVpcEndpoint
    resource: arn:${aws:partition}:ec2:*:${aws:account}:vpc-endpoint/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
  - actions:
      - vpc-lattice:CreateServiceNetworkVpcEndpointAssociation
      - vpc-lattice:DescribeServiceNetworkVpcEndpointAssociation
      - vpce:AllowMultiRegion
    resource: '*'
    note: 'other services: scope by hand'
```
