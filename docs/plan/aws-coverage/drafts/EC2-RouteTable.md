# Draft report: AWS::EC2::RouteTable

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-routetable.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 3 of 3 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateRouteTable` (the create handler's Create call naming the type)
- read: `DescribeRouteTables` (the read handler's Describe call naming the type)
- delete: `DeleteRouteTable` (the delete handler's Delete call naming the type)
- list: `DescribeRouteTables` (the list handler)
- tags: tag `CreateTags`, untag `DeleteTags`, read `None` (tagging.permissions)
- tags on create: `CreateRouteTable.TagSpecifications` (TagSpecifications)
- identifier: from the create answer (RouteTableId: $out.RouteTable.RouteTableId)
- read: `DescribeRouteTables` answers a list (`RouteTables`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeRouteTables` (by_ids, by_owner)

## Left to an agent or a human (1 x-draft notes)

- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Curated overlay facts

```yaml
identity: {primary: [[RouteTableId]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeRouteTables
  read_operation: ec2:DescribeRouteTables
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
api_calls:
  create: ['ec2:CreateRouteTable']
  read: ['ec2:DescribeRouteTables']
  delete: ['ec2:DeleteRouteTable']
  update:tags: ['ec2:CreateTags', 'ec2:DeleteTags']
  observe: ['ec2:DescribeRouteTables']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateRouteTable
      - ec2:CreateTags
      - ec2:DeleteRouteTable
      - ec2:DeleteTags
      - ec2:DescribeRouteTables
    resource: arn:${aws:partition}:ec2:*:${aws:account}:route-table/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
