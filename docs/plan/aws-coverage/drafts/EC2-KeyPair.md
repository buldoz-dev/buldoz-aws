# Draft report: AWS::EC2::KeyPair

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ec2-keypair.json` and botocore 1.44.23 `ec2` (ec2 protocol). Served: 7 of 7 properties (full Cloud Control parity).

## Inferred

- service: botocore `ec2` 2016-11-15 for the IAM prefix `ec2`
- create: `CreateKeyPair` (the create handler's Create call naming the type)
- read: `DescribeKeyPairs` (the read handler's Describe call naming the type)
- delete: `DeleteKeyPair` (the delete handler's Delete call naming the type)
- list: `DescribeKeyPairs` (the list handler)
- tags: tag `CreateTags`, untag `None`, read `None` (tagging.permissions)
- tags on create: `CreateKeyPair.TagSpecifications` (TagSpecifications)
- identifier: derived from the inputs (the primary identifier is a writable property): known at plan
- read: `DescribeKeyPairs` answers a list (`KeyPairs`): items + match on the identifier
- list: the read call itself, each item bound as the read's result (`as`)
- list: server-side filters on `DescribeKeyPairs` (by_ids, by_owner)

## Left to an agent or a human (6 x-draft notes)

- `create.call.wait`: waiter KeyPairExists: the poll's parameters are not derivable from the answer
- `tags.untag`: no untag operation in tagging.permissions
- `served`: 1 properties not (fully) mapped: PublicKeyMaterial (report § Unmapped)
- `x-permissions.arn`: ARN variable `KeyPairName` of ec2:key-pair: from which property?
- `x-permissions.dismissed`: CloudFormation handler permissions the mapping does not produce: say why (or serve what needs them)
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Unmapped properties

| Property | Why |
|---|---|
| `PublicKeyMaterial` | not sent (neither the create call nor an update entry); not read back |

## Curated overlay facts

```yaml
identity: {primary: [[KeyName]], location: regional, assigned: derived, natural_key: [[KeyName]]}
observe:
  bulk: true
  list_operation: ec2:DescribeKeyPairs
  read_operation: ec2:DescribeKeyPairs
  selectors: [by_ids, by_owner, by_natural_key, unowned_since]
  tag_filter: server
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
api_calls:
  create: ['ec2:CreateKeyPair']
  read: ['ec2:DescribeKeyPairs']
  delete: ['ec2:DeleteKeyPair']
  update:tags: ['ec2:CreateTags']
  observe: ['ec2:DescribeKeyPairs']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ec2:CreateKeyPair
      - ec2:CreateTags
      - ec2:DeleteKeyPair
      - ec2:DescribeKeyPairs
      - ec2:ImportKeyPair
    resource: arn:${aws:partition}:ec2:*:${aws:account}:key-pair/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
  - actions: ['ssm:DeleteParameter', 'ssm:PutParameter']
    resource: '*'
    note: 'other services: scope by hand'
```
