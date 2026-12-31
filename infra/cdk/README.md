# AWS deployment definition

**This stack has never been deployed.** It synthesizes without AWS credentials and its template
is checked by tests. Nothing here has run against real AWS: no resource was created.

```bash
make cdk-check      # synth, mypy, template tests (needs Node.js and uv; no AWS account)
```

## What it creates

| Part | Choice |
|---|---|
| Public entry | ALB, TLS 1.3/1.2 with your ACM certificate, port 80 redirects. `/mcp` goes to MCP, the API's own paths to the API, everything else (`/readyz` included, however it is encoded) answers 404 |
| API, MCP, ingest worker, ACL worker, OpenFGA | ECS Fargate (ARM64), one task each, private subnets |
| Qdrant | ECS service on one `t4g.medium` EC2 host with its own encrypted gp3 volume, daily AWS Backup (7 days) |
| Database | RDS PostgreSQL 16, `db.t4g.small`, single AZ, isolated subnets, 7 days of backups |
| Ingestion | SQS standard queue and dead-letter queue, S3 bucket for document bodies (expire after 30 days) |
| Secrets | Secrets Manager: database, OpenFGA key, Qdrant key, OpenAI key |

**Qdrant is not on Fargate, on purpose.** Its
[installation guide](https://qdrant.tech/documentation/guides/installation/) requires block
storage and rules out network file systems, which excludes EFS. Fargate offers no block volume
that survives its task. One host means Qdrant is a single point of failure.

## Deploy

You need: an AWS account and credentials, Docker (images are built on your machine and pushed;
the build downloads about 1.2 GB of public models), a DNS name, an ACM certificate for it in the
same region, and an identity provider that signs RS256 tokens with a JWKS URL. Tokens need `sub`,
`tenant_id`, `aud` (`rbac-api` for the API, the MCP URL for MCP), `iss`, `iat` and `exp`, and may
live 24 hours at most. Most providers need configuration to add `tenant_id`.

```bash
cd infra/cdk && npm ci
npx cdk bootstrap
AMI=$(aws ssm get-parameter --query Parameter.Value --output text \
  --name /aws/service/ecs/optimized-ami/amazon-linux-2023/arm64/recommended/image_id)
npx cdk deploy --parameters CertificateArn=arn:aws:acm:... \
  --parameters JwksUrl=https://id.example.com/.well-known/jwks.json \
  --parameters JwtIssuer=https://id.example.com \
  --parameters McpResourceUrl=https://kb.example.com/mcp \
  --parameters QdrantAmiId=$AMI
```

The first deploy starts OpenFGA and Qdrant and leaves the four application services at zero
tasks, because the OpenFGA store does not exist yet. Then:

1. Point your DNS name at the `LoadBalancerDns` output.
2. Store the model provider's key:
   `aws secretsmanager put-secret-value --secret-id <OpenAiSecretArn> --secret-string <key>`
3. Create the store with a one-off task. **It also writes the sample corpus's permissions**
   (the synthetic tenants); there is no command yet that creates an empty store.

   ```bash
   aws ecs run-task --cluster <ClusterName> --launch-type FARGATE \
     --task-definition <ApiTaskDefinitionArn> \
     --network-configuration 'awsvpcConfiguration={subnets=[<PrivateSubnetId>],securityGroups=[<ApiSecurityGroupId>]}' \
     --overrides '{"containerOverrides":[{"name":"api","command":["python","-m","rbac_api","seed"]}]}'
   ```

   The two ids are printed to the API's CloudWatch log group.
4. Put them in `cdk.json` as `"context": {"openfga_store_id": "...", "openfga_model_id": "..."}`
   and `npx cdk deploy` again. **A later deploy without them scales the services back to zero.**
5. Optionally load the sample documents: the same `run-task` with the ingest task definition,
   ingest security group, container `ingest`, command `["python","-m","rbac_ingest","corpus"]`.

Removing it: the database and load balancer have deletion protection; the volume, bucket,
queues' data, database snapshot and backup vault are kept or must be emptied by hand, and kept
resources keep costing money.

## What is still needed before real use

- **Latency.** The reranker runs on CPU. On an M2 laptop, 30 passages of about 500 tokens took
  22 s; real chunks are much shorter, but 2 Fargate vCPUs are unmeasured. Expect to need a
  smaller reranker (`SMALL_RERANKER`), fewer candidates or a GPU. `RBAC_RERANK=false` turns it off
  (and with it the score floor).
- **Sizing.** Task sizes are unmeasured. Peak memory with both models was 1.1 GiB on the laptop.
- **Availability.** One task per service, one NAT gateway, single-AZ database, one Qdrant host.
  No autoscaling. The API's rate limits are per process.
- **Alerting.** One alarm on the dead-letter queue, with no notification target. Nothing watches
  stuck revocations, errors or latency. No redrive procedure has been tried.
- **Security hardening.** No WAF or access logs on the ALB, no VPC flow logs. Traffic to OpenFGA
  and Qdrant is plain HTTP inside the VPC (keys plus security groups). RDS is reached with
  `sslmode=require`, which does not verify the server certificate. OpenFGA and the application
  share the database master user. No secret rotation. The Qdrant image runs as root.
  Uploaded document bodies stay in S3 for 30 days, even if the document is deleted meanwhile.
- **Operations.** Changing the Qdrant host's AMI or user data replaces or does not update the
  host: a replacement can fail while the volume is still attached to the old one. Stop and
  detach first. Nothing prunes one-off task output. CI does not run `make cdk-check`.

## How ingestion behaves on SQS

Same rules as the Redis queue: delete only after commit, retry after the visibility timeout,
dead-letter after 5 deliveries (SQS moves it itself after 8 as a backstop). Standard queues
deliver at least once and in any order, so each upload is numbered in PostgreSQL when it is
accepted, together with its folder change, and the highest (revision, number) wins. A redrive
from the dead-letter queue has to happen before the body expires, 30 days after upload.

If an upload is accepted but storing or sending it then fails, it returns 503, and earlier
still-queued uploads of that document are dropped too: upload again, with a revision no lower
than the failed one. The same holds for a lower revision after a dead-lettered higher one.

## Estimated monthly cost

An **estimate**, not a quote: list prices in us-east-1, read on 2026-12-31, 730 hours, light
traffic, no discounts. Free tiers are left out too, with two exceptions that the table relies
on: SQS's first million requests a month and CloudWatch Logs' first 5 GB.

| Item | Assumption | USD/month |
|---|---|---|
| Fargate ARM: API and MCP | 2 vCPU, 4 GB each | 115.34 |
| Fargate ARM: ingest worker | 1 vCPU, 4 GB | 34.03 |
| Fargate ARM: OpenFGA | 0.5 vCPU, 1 GB | 14.42 |
| Fargate ARM: ACL worker | 0.25 vCPU, 0.5 GB | 7.21 |
| Qdrant host | t4g.medium at $0.0336/h | 24.53 |
| RDS | db.t4g.small at $0.032/h, 20 GB gp3 at $0.115 | 25.66 |
| NAT gateway | $0.045/h, 20 GB at $0.045 | 33.75 |
| ALB | $0.0225/h, up to 1 LCU at $0.008/h | 22.27 |
| Public IPv4 | 3 addresses at $0.005/h | 10.95 |
| EBS and snapshots | 80 GB gp3 at $0.08, 10 GB of snapshots at $0.05 | 6.90 |
| Secrets, private DNS zone, logs, alarm, ECR | 4 secrets at $0.40; the rest assumed | 3.50 |
| SQS, S3 | about 260,000 polls a month, inside the 1M free requests | 0.10 |
| **Total** | | **about 300** |

Not included: OpenAI usage, data transfer to users, CPU credit surcharges on the burstable
instances under sustained load, domain registration and tax. The application tasks are over half
of it; scaling them to zero when idle is the largest saving.

Sources: [Fargate](https://aws.amazon.com/fargate/pricing/),
[VPC](https://aws.amazon.com/vpc/pricing/) (the NAT rate shown is its US East (Ohio) example),
[ELB](https://aws.amazon.com/elasticloadbalancing/pricing/),
[EC2](https://aws.amazon.com/ec2/pricing/on-demand/),
[RDS](https://aws.amazon.com/rds/postgresql/pricing/),
[EBS](https://aws.amazon.com/ebs/pricing/) (rates from its examples),
[Secrets Manager](https://aws.amazon.com/secrets-manager/pricing/),
[SQS](https://aws.amazon.com/sqs/pricing/),
[CloudWatch](https://aws.amazon.com/cloudwatch/pricing/). Where a page did not show a table in
text form, the figure comes from the AWS price list files at
`pricing.us-east-1.amazonaws.com`.
