# Draft report: AWS::SSM::Parameter

Drafted by `scripts/draft_type.py` from `registry/upstream/cloudformation-archive/CloudformationSchema.zip!aws-ssm-parameter.json` and botocore 1.44.23 `ssm` (json protocol). Served: 10 of 10 properties (full Cloud Control parity).

## Inferred

- service: botocore `ssm` 2014-11-06 for the IAM prefix `ssm`
- create: `PutParameter` (the create handler's Put call naming the type)
- read: `GetParameters` (the read handler's Get call naming the type)
- delete: `DeleteParameter` (the delete handler's Delete call naming the type)
- list: `DescribeParameters` (the list handler)
- tags: tag `AddTagsToResource`, untag `RemoveTagsFromResource`, read `ListTagsForResource` (tagging.permissions)
- tags on create: `PutParameter.Tags` (kv)
- identifier: derived from the inputs (the primary identifier is a writable property): known at plan
- read: `GetParameters` answers a list (`Parameters`): items + match on the identifier
- update: `PutParameter` again (the update handler's Put), the create's parameters + Overwrite

## Left to an agent or a human (3 x-draft notes)

- `update[0]`: `PutParameter` as the update: it sends every covered property (unset ones reset?) and may refuse members on overwrite (tags); check
- `x-permissions.arn`: ARN variable `ParameterNameWithoutLeadingSlash` of ssm:parameter: from which property?
- `review`: drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove every x-draft entry once checked

Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, whole-block updates), read assembly and "not configured" vs gone, defaults and normalizers, eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.

## Curated overlay facts

```yaml
identity: {primary: [[Name]], location: regional, assigned: derived, natural_key: [[Name]]}
observe:
  bulk: true
  list_operation: ssm:DescribeParameters
  read_operation: ssm:GetParameters
  selectors: [by_ids, by_owner, by_natural_key, unowned_since]
  tag_filter: client
ownership: {strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, tag_api: separate}
timeouts: {create: PT5M, update: PT5M}
api_calls:
  create: ['ssm:PutParameter']
  read: ['ssm:GetParameters', 'ssm:ListTagsForResource']
  delete: ['ssm:DeleteParameter']
  update:tags: ['ssm:AddTagsToResource', 'ssm:RemoveTagsFromResource']
  update:attributes: ['ssm:PutParameter']
  observe: ['ssm:DescribeParameters']
```

## Runner policy snippet (test-infra)

```yaml
statements:
  - actions:
      - ssm:AddTagsToResource
      - ssm:DeleteParameter
      - ssm:DescribeParameters
      - ssm:GetParameters
      - ssm:ListTagsForResource
      - ssm:PutParameter
      - ssm:RemoveTagsFromResource
    resource: arn:${aws:partition}:ssm:*:${aws:account}:parameter/bdzt*
    note: name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)
```
