# Examples — prompts to try in Claude Desktop

All outputs below were verified by running the server's core functions
and by calling the tools through a FastMCP client (FastMCP 4.2.8).
Do not quote the dollar figures as a bill — see the pricing note in
the README.

## 1. Estimate RU, then cost it

**Ask:**

> Estimate RU for 2 KB documents, 500 point reads per second and
> 100 creates per second, session consistency. Then tell me the
> monthly cost with 10 GB storage in 1 region.

**Verified output:**

- Point read 1.04 RU, create 6.29 RU
- Estimated 1,149 RU/s, recommended provisioned **1,400 RU/s**
- Manual: **$84.26/month**, autoscale: **$90.10/month**,
  serverless: **$922.30/month**
- Cheapest on throughput alone: manual provisioned

## 2. Is this partition key any good?

**Ask:**

> Is user_id a good partition key for 1,000,000 documents with
> 100,000 distinct values, top value 0.5%, point lookups?

**Verified output:** good, 5/5 — high cardinality, no hot value,
point lookups are the cheapest pattern.

**Ask:**

> What about status, with 3 distinct values, top value 60%,
> cross-partition queries?

**Verified output:** avoid, 0/5 — low cardinality, hot value,
cross-partition queries fan out and can cost 10-100x a point read.

## 3. Hot partition check

**Ask:**

> Check partitions with RU shares 70, 10, 10, 10 at 1,000 RU/s total.

**Verified output:** hot_partition — top partition is 70% (700 RU/s),
2.8x the mean share. Effective usable throughput before the hot
partition caps at 10,000 RU/s is 14,285.71 RU/s. Actions: check the
partition key, enable dynamic autoscale, split the hot logical
partition.

## 4. Scaling plan

**Ask:**

> Plan scaling from 1,000 to 8,000 RU/s, manual mode.

**Verified output:** 3 batches — 2,000, then 4,000, then 8,000 RU/s —
each with a 15-30 minute pause gate: proceed only if 429 rate is
under 1%, p99 latency is flat, and no partition is above 80% of
10,000 RU/s. Roll back if 429s stay above 1% for 5 minutes.

## 5. One-call summary

**Ask:**

> Give me a cost summary for 1 KB documents, 100 reads per second,
> 10 creates per second, 5 updates per second, 10 GB storage.

**Verified output:** 1 KB baselines apply (read 1 RU, create 4.95 RU,
update 9.9 RU), estimated 199 RU/s, recommended 400 RU/s (the manual
minimum), manual cost $25.86/month with 10 GB storage.
