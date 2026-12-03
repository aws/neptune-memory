# Getting a graph

NeptuneMemory stores its memories in an
[Amazon Neptune Analytics](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/what-is-neptune-analytics.html)
graph in your own AWS account. Next to the graph it uses an S3 bucket (for
content over 4 KB) and an S3 Vectors index (for cold-tier vector search), and
it calls Amazon Bedrock models for embeddings and summaries.

This page creates those resources, says what they cost, pauses them without
losing your memories, and removes them. The commands use the AWS CLI v2 and
run in order in one shell: later steps use the `REGION`, `GRAPH_ID` and
`BUCKET` variables that earlier steps set.

Blocks marked `smoke` are the ones the project's `setup-smoke` job is meant
to run against a real account. That job is not running yet, so these steps
are not CI-tested.

## Cost

| Item | Price (us-east-1) |
|---|---|
| Graph, 16 m-NCU (the minimum), running | $0.48 per hour, about $350 a month if left running (730 hours) |
| Graph, 16 m-NCU, stopped | $0.048 per hour (10% of the running rate) |
| Graph snapshot storage | $0.021 per GB-month |
| S3, S3 Vectors, Bedrock, CloudWatch Logs | per request and per GB stored |

Source: the AWS Price List offer file for Amazon Neptune in us-east-1
(publication date 2026-09-11), read on 2026-11-09. Prices change and differ
by region: check <https://aws.amazon.com/neptune/pricing/> before you create
a graph.

The graph is almost all of the cost. Stop or delete it when you are not using
it (see [Stop paying but keep my memories](#stop-paying-but-keep-my-memories)
and [Delete everything](#delete-everything)).

## Region

The commands below use us-east-1. Any region works if it offers Neptune
Analytics, S3 Vectors and the Bedrock models NeptuneMemory calls. Check each
service's region list in its user guide before you pick another one, and use
the same region for every step.

```bash smoke
REGION=us-east-1
```

## Permissions (IAM)

The identity that runs NeptuneMemory (the MCP server, its hooks and workers)
needs:

- `neptune-graph:*` on the graph, or at least the query and graph-read
  actions;
- `bedrock:InvokeModel` on the embedding model, `amazon.nova-micro-v1:0`
  (summaries of content over 4 KB) and, for PDF resources only, the model
  `NEPTUNE_MEMORY_PDF_MODEL` names;
- `s3:CreateBucket`, `s3:PutObject` and `s3:GetObject` on the bucket;
- `s3vectors:*` on the vector bucket and its index;
- optional: `logs:CreateLogGroup`, `logs:CreateLogStream`,
  `logs:PutLogEvents` and `logs:DescribeLogGroups` for telemetry delivery to
  CloudWatch Logs. Without them telemetry stays in local files.

The identity that creates and deletes the resources on this page also needs
`neptune-graph:CreateGraph`, `neptune-graph:DeleteGraph`,
`neptune-graph:UpdateGraph`, `neptune-graph:StopGraph`,
`neptune-graph:StartGraph`, `neptune-graph:CreateGraphSnapshot`,
`neptune-graph:RestoreGraphFromSnapshot`, `neptune-graph:DeleteGraphSnapshot`,
`neptune-graph:TagResource`, `s3:DeleteBucket`, `s3:DeleteObject`,
`s3:ListBucket`, `s3:PutBucketTagging` and `logs:DeleteLogGroup`. Use an
administrator for these steps and a narrower role for daily use if you can.

## Bedrock model access

Amazon's own models, including Titan Text Embeddings V2 and Nova Micro, are
available by default in the regions that offer them; see
[Request access to models](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html).
Check them before you set up:

```bash
aws bedrock get-foundation-model-availability \
  --model-id amazon.titan-embed-text-v2:0 --region "$REGION"
aws bedrock get-foundation-model-availability \
  --model-id amazon.nova-micro-v1:0 --region "$REGION"
```

The PDF model is an Anthropic model. Anthropic models need a one-time
first-use form in the Bedrock console before the first call. You only need it
if you add PDF resources.

Model access is an account setting and has nothing to delete. It costs
nothing until a model is called. To revoke it, deny `bedrock:InvokeModel` to
the NeptuneMemory identity in IAM; or ignore it, since an unused model is
never billed. To remove the model-access agreement of an Anthropic model you
enabled:

```bash
aws bedrock delete-foundation-model-agreement \
  --model-id anthropic.claude-sonnet-4-20250514 --region "$REGION"
```

## Create the graph

```bash smoke
GRAPH_ID=$(aws neptune-graph create-graph \
  --graph-name neptune-memory \
  --provisioned-memory 16 \
  --public-connectivity \
  --replica-count 0 \
  --vector-search-configuration dimension=1024 \
  --tags project=neptune-memory \
  --region "$REGION" --query id --output text)
aws neptune-graph wait graph-available --graph-identifier "$GRAPH_ID" --region "$REGION"
echo "$GRAPH_ID"
```

The graph takes a few minutes to become available. 16 m-NCU is the service
minimum, and the vector dimension must be 1024. `--public-connectivity` makes
the endpoint reachable without a VPC; every request is still authenticated
with IAM (SigV4).

## Create the bucket and the index

`bin/setup` creates the S3 bucket and the S3 Vectors bucket and index when
they are missing, named `neptune-memory-<graph id>`. Create them yourself
first if you want them tagged, or if the identity that runs `bin/setup` may
not create buckets. The names and the index settings must be these:

```bash smoke
BUCKET="neptune-memory-$GRAPH_ID"
aws s3api create-bucket --bucket "$BUCKET" --region "$REGION"
aws s3api put-bucket-tagging --bucket "$BUCKET" \
  --tagging 'TagSet=[{Key=project,Value=neptune-memory}]'
aws s3vectors create-vector-bucket --vector-bucket-name "$BUCKET" \
  --tags project=neptune-memory --region "$REGION"
aws s3vectors create-index --vector-bucket-name "$BUCKET" --index-name overflow \
  --data-type float32 --dimension 1024 --distance-metric cosine --region "$REGION"
```

Outside us-east-1, `create-bucket` also needs
`--create-bucket-configuration LocationConstraint="$REGION"`.

## Set up NeptuneMemory

From the clone, install with the control center (README, "Install"). It
registers the graph, checks that it answers with your credentials,
bootstraps it, and binds every kiro-cli and Claude Code installation it finds:

```bash
bin/neptune-memory setup --graph-id "$GRAPH_ID" --region "$REGION"
```

Legacy per-folder install, from the clone with its virtual environment active:

```bash smoke
NEPTUNE_GRAPH_ID="$GRAPH_ID" AWS_DEFAULT_REGION="$REGION" python3 bin/setup --check-only
NEPTUNE_GRAPH_ID="$GRAPH_ID" AWS_DEFAULT_REGION="$REGION" python3 bin/setup
```

`--check-only` checks that the graph answers with your credentials and writes
nothing. The README lists what `bin/setup` then changes on your machine.

## Stop paying but keep my memories

There are two ways to pause.

**Stop the graph.** A stopped graph keeps its data, id and endpoint, and bills
at 10% of the running rate (about $35 a month for 16 m-NCU). Nothing else
changes, so the install keeps working once you start it again:

```bash
aws neptune-graph stop-graph --graph-identifier "$GRAPH_ID" --region "$REGION"
aws neptune-graph wait graph-stopped --graph-identifier "$GRAPH_ID" --region "$REGION"
# later
aws neptune-graph start-graph --graph-identifier "$GRAPH_ID" --region "$REGION"
aws neptune-graph wait graph-available --graph-identifier "$GRAPH_ID" --region "$REGION"
```

The user guide's
[stopping](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/managing-stopping.html)
page (read on 2026-11-09) does not say that a stopped graph restarts on its
own. Check that page before you rely on a long stop.

**Snapshot and delete the graph.** You then pay only for snapshot storage.
Keep the S3 bucket and the S3 Vectors index while the graph is gone: the
bucket holds the large content the graph points to, and the index the
cold-tier vectors. The teardown in [Delete everything](#delete-everything) is
only for leaving for good.

Known limit: after a restore NeptuneMemory reaches the old S3 bucket (with
the setting below), but not the old S3 Vectors index. The server names the
vector bucket from `NEPTUNE_GRAPH_ID` only and ignores
`NEPTUNE_MEMORY_S3_BUCKET`, so on the restored graph it writes cold-tier
vectors to a new `neptune-memory-<new graph id>` vector bucket and cold-tier
search no longer finds the vectors written before the pause. Your episodes,
decisions and other graph data are restored in full; only that cold-tier
search over older large content is lost. If you need it, stop the graph
instead of deleting it.

```bash smoke
SNAPSHOT_ID=$(aws neptune-graph create-graph-snapshot \
  --graph-identifier "$GRAPH_ID" --snapshot-name neptune-memory-pause \
  --tags project=neptune-memory --region "$REGION" --query id --output text)
aws neptune-graph wait graph-snapshot-available \
  --snapshot-identifier "$SNAPSHOT_ID" --region "$REGION"
aws neptune-graph update-graph --graph-identifier "$GRAPH_ID" \
  --no-deletion-protection --region "$REGION"
aws neptune-graph delete-graph --graph-identifier "$GRAPH_ID" --skip-snapshot \
  --region "$REGION"
aws neptune-graph wait graph-deleted --graph-identifier "$GRAPH_ID" --region "$REGION"
```

To come back, restore the snapshot. The restore creates a new graph with a
new id:

```bash smoke
GRAPH_ID=$(aws neptune-graph restore-graph-from-snapshot \
  --snapshot-identifier "$SNAPSHOT_ID" --graph-name neptune-memory \
  --provisioned-memory 16 --public-connectivity --replica-count 0 \
  --tags project=neptune-memory --region "$REGION" --query id --output text)
aws neptune-graph wait graph-available --graph-identifier "$GRAPH_ID" --region "$REGION"
```

Pass `--provisioned-memory 16`: without it the restore chooses a size, and
the user guide gives 64 m-NCU as the default minimum.

Then point the install at the restored graph. The bucket keeps its old name,
so pass it explicitly; without it setup would create a new, empty bucket
named after the new graph id. With the control center, re-register the graph
alias (`default` unless you chose another) with the bucket; every agent picks
it up at its next launch:

```bash
bin/neptune-memory graph add default --graph-id "$GRAPH_ID" --region "$REGION" \
  --bucket "$BUCKET" --replace
```

With the legacy per-folder install:

```bash smoke
NEPTUNE_GRAPH_ID="$GRAPH_ID" NEPTUNE_MEMORY_S3_BUCKET="$BUCKET" \
  AWS_DEFAULT_REGION="$REGION" python3 bin/setup
```

`bin/setup` does not write `NEPTUNE_MEMORY_S3_BUCKET` into the agent
configuration, and kiro-cli does not pass your shell's environment to the MCP
server. Add `"NEPTUNE_MEMORY_S3_BUCKET": "<old bucket name>"` to the `env`
block of the `neptune-memory` server in `.kiro/agents/NeptuneMemory.json` (and
in each `NeptuneMemory*.json` there), or the server reads and writes content
in a bucket named after the new graph id. That setting covers the S3 bucket
only; the vector bucket follows the new graph id (see the known limit above).
Delete the snapshot once you no longer need it:

```bash
aws neptune-graph delete-graph-snapshot --snapshot-identifier "$SNAPSHOT_ID" \
  --region "$REGION"
```

## Delete everything

This removes the graph, its snapshots, the bucket with everything in it, the
S3 Vectors bucket and index, and the log groups. Your memories are gone after
it. Remove the local install first (README, "Uninstall").

```bash smoke
aws neptune-graph update-graph --graph-identifier "$GRAPH_ID" \
  --no-deletion-protection --region "$REGION"
aws neptune-graph delete-graph --graph-identifier "$GRAPH_ID" --skip-snapshot \
  --region "$REGION"
aws neptune-graph wait graph-deleted --graph-identifier "$GRAPH_ID" --region "$REGION"
aws s3vectors delete-index --vector-bucket-name "$BUCKET" --index-name overflow \
  --region "$REGION"
aws s3vectors delete-vector-bucket --vector-bucket-name "$BUCKET" --region "$REGION"
aws s3 rb "s3://$BUCKET" --force --region "$REGION"
```

After a snapshot restore there may be a second S3 Vectors bucket,
`neptune-memory-<restored graph id>` (see the known limit above). Delete its
index and bucket the same way, with that name in place of `$BUCKET`; the
`list-vector-buckets --prefix neptune-memory` check below shows it.

Delete each snapshot you made (the list below shows them), and the log groups
if `bin/setup` created them:

```bash
aws neptune-graph delete-graph-snapshot --snapshot-identifier "$SNAPSHOT_ID" \
  --region "$REGION"
aws logs delete-log-group --log-group-name /neptune-memory/mcp-server --region "$REGION"
aws logs delete-log-group --log-group-name /neptune-memory/worker --region "$REGION"
```

## Check that nothing is left billing

Run this after a teardown, and in each region you used. Every list should be
empty of NeptuneMemory resources:

```bash smoke
aws neptune-graph list-graphs --region "$REGION"
aws neptune-graph list-graph-snapshots --region "$REGION"
aws s3vectors list-vector-buckets --prefix neptune-memory --region "$REGION"
aws s3api list-buckets --prefix neptune-memory --region "$REGION"
aws logs describe-log-groups --log-group-name-prefix /neptune-memory --region "$REGION"
aws resourcegroupstaggingapi get-resources \
  --tag-filters Key=project,Values=neptune-memory --region "$REGION"
```

The tag query finds only resources created with the `project=neptune-memory`
tag, so the explicit lists above are the real check.
