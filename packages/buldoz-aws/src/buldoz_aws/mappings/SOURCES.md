# Sources of the drafted mappings

Mappings ported from this provider's own Python drivers (SQS Queue, Logs
LogGroup, IAM ManagedPolicy, SecretsManager Secret, S3 Bucket) have no outside
source. The mappings below were drafted by reading the open-source CloudFormation
resource handlers (Java, read as data: downloaded into an empty temp directory,
never built or run). Nothing was copied: the handlers were read for the calls, their
order, the values that reset an attribute, and the error codes; the mapping
expresses that in this format (`docs/plan/m2-native-mapping.md`, "Drafting a new
type"). The CloudFormation schemas of the types are in
`registry/upstream/cloudformation/` (verbatim, `SOURCES.json`).

## AWS::SNS::Topic — `AWS/SNS/Topic.yaml`

- Repository: https://github.com/aws-cloudformation/aws-cloudformation-resource-providers-sns
  (archived; default branch `archive`, read at `master`)
- Commit: `73bd30ef6e825a18c8e6b8539242dff00dd535be` (2023-11-17)
- Licence: Apache-2.0 (`LICENSE` at that commit)
- Files, under `aws-sns-topic/src/main/java/software/amazon/sns/topic/`:
  `BaseHandlerStd.java`, `CallbackContext.java`, `ClientBuilder.java`,
  `Configuration.java`, `CreateHandler.java`, `DeleteHandler.java`,
  `ListHandler.java`, `ReadHandler.java`, `TopicAttributeName.java`,
  `TracingMode.java`, `Translator.java`, `UpdateHandler.java`
- Taken from them: `CreateTopic` with the attributes and tags in one call (and
  idempotent on an existing name); one `SetTopicAttributes` per changed
  attribute; the reset values on removal (`DisplayName`/`KmsMasterKeyId` "",
  `SignatureVersion` "1", `TracingConfig` `PassThrough`); FIFO attributes sent
  only for FIFO topics; `NotFound` codes.
- Not served (not in the subset): subscriptions, data protection and delivery
  status policies, archive policy (the handler's extra calls).

## AWS::KMS::Key — `AWS/KMS/Key.yaml`

- Repository: https://github.com/aws-cloudformation/aws-cloudformation-resource-providers-kms
- Commit: `074efa5e6127d5d384e40618c31e557942e2a248` (`master`)
- Licence: Apache-2.0 (`LICENSE` at that commit)
- Files, under `key/src/main/java/software/amazon/kms/key/`:
  `BaseHandlerStd.java`, `CallbackContext.java`, `Configuration.java`,
  `CreateHandler.java`, `DeleteHandler.java`, `ListHandler.java`,
  `ModelAdapter.java`, `ReadHandler.java`, `Translator.java`, `UpdateHandler.java`;
  under `common/src/main/java/software/amazon/kms/common/`:
  `AbstractKmsApiHelper.java`, `ClientBuilder.java`, `CreatableKeyHandlerHelper.java`,
  `CreatableKeyTranslator.java`, `EventualConsistencyCallbackContext.java`,
  `EventualConsistencyHandlerHelper.java`, `KeyApiHelper.java`,
  `KeyCallbackContext.java`, `KeyHandlerHelper.java`, `KeyTranslator.java`,
  `TagHelper.java`
- Taken from them: defaults (`Enabled` true, rotation off); the update order
  enable → rotation → disable → description → policy (rotation cannot change on a
  disabled key); a key `PendingDeletion` reads as gone; `KMSInvalidStateException`
  on `ScheduleKeyDeletion` means already gone; `KeyUsage`/`KeySpec` changes are
  refused (create-only here); `ScheduleKeyDeletion` with a pending window (the
  7-day minimum here).
- Not served: multi-region keys, external origin, rotation period, policy lockout
  bypass, the handler's eventual-consistency wait after create (Floci is
  consistent; see the plan doc, "Waits").

## Not drafted

- AWS::DynamoDB::Table: no `aws-cloudformation-resource-providers-dynamodb`
  repository exists (the handler is not open source).
- AWS::Lambda::Function, AWS::Lambda::Permission, AWS::Lambda::EventSourceMapping:
  no open-source Lambda handler repository under `aws-cloudformation` (checked
  2026-12-17). Written from the botocore service model, the Lambda API
  reference and Floci probes (`docs/plan/m2-lambda.md`); only the CloudFormation
  schemas are taken, verbatim, as for every type.
