# Draft report: AWS::EC2::InternetGateway

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-internetgateway.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 2 of 2 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateInternetGateway` (the create handler's Create call naming the type)
- read: `DescribeInternetGateways` (the read handler's Describe call naming the type)
- delete: `DeleteInternetGateway` (the delete handler's Delete call naming the type)
- list: `DescribeInternetGateways` (the list handler)
- tags: tag `CreateTags`, untag `DeleteTags`, read `None` (tagging.permissions)
- tags on create: `CreateInternetGateway.TagSpecifications` (TagSpecifications)
- identifier: from the create answer (InternetGatewayId: $out.InternetGateway.InternetGatewayId)
- create wait: botocore waiter `InternetGatewayExists` on `DescribeInternetGateways`
- read: `DescribeInternetGateways` answers a list (`InternetGateways`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeInternetGateways` (by_ids, by_owner)

## Left to an agent or a human (1 x-draft notes)

- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Curated overlay facts

```yaml
identity: {primary: [[InternetGatewayId]], location: regional, assigned: provider}
observe:
  bulk: true
  list_operation: ec2:DescribeInternetGateways
  read_operation: ec2:DescribeInternetGateways
  selectors: [by_ids, by_owner, unowned_since]
  tag_filter: server
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
api_calls:
  create: ['ec2:CreateInternetGateway', 'ec2:DescribeInternetGateways']
  read: ['ec2:DescribeInternetGateways']
  delete: ['ec2:DeleteInternetGateway']
  update:tags: ['ec2:CreateTags', 'ec2:DeleteTags']
  observe: ['ec2:DescribeInternetGateways']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateInternetGateway
      - ec2:CreateTags
      - ec2:DeleteInternetGateway
      - ec2:DeleteTags
      - ec2:DescribeInternetGateways
    resource: arn:${aws:partition}:ec2:*:${aws:account}:internet-gateway/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
