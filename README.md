# Cosmos DB RU & Cost Advisor MCP Server

Personal portfolio project — independent, not affiliated with any employer.

Python + FastMCP server that turns Azure Cosmos DB (API for NoSQL)
capacity planning into tools an AI assistant can run: RU estimation,
partition-key advice, cost projection, scaling plans, hot-partition
checks, and a one-call summary. Tested live with FastMCP 4.2.8.

**Input-driven, no live Azure.** You supply the numbers; the tools
return plans, checklists, and risk flags. It does not read, resize,
provision, migrate, or decommission any live Azure resource, and it
needs no subscription, credentials, or API keys.

## Tools

| Tool | What it does |
|---|---|
| `estimate_capacity` | RU/s for a workload from doc size and requests/sec, with 20% headroom and a recommended provisioned RU/s |
| `partition_key_advisor` | Judge a partition-key candidate: verdict good / caution / avoid, with reasons and risks |
| `cost_projection` | Monthly cost for manual, autoscale, and serverless, with storage and regions |
| `throughput_scaling_plan` | Five-phase scaling checklist: baseline, pilot, rollout in batches, validation, rollback trigger |
| `hot_partition_check` | Hot-partition verdict from per-partition RU shares |
| `cost_summary` | RU estimate + all three cost modes in one call, assumptions first |

## Verified live example

In a FastMCP client, `estimate_capacity` for 2 KB documents,
500 point reads/sec and 100 creates/sec returned:

- Point read: 1.04 RU, create: 6.29 RU
- Estimated: **1,149 RU/s**, with 20% headroom: 1,378.8 RU/s
- Recommended provisioned: **1,400 RU/s**

`cost_projection` for that 1,400 RU/s with 10 GB storage, 1 region, returned:

- Manual provisioned: **$84.26/month** ($81.76 throughput + $2.50 storage)
- Autoscale (max 2,000 RU/s, 50% utilisation assumed): **$90.10/month**
- Serverless: **$922.30/month** — the tool's output, showing serverless
  is the wrong choice for steady, high traffic like this

`partition_key_advisor` for `user_id` (100,000 distinct values,
1,000,000 documents, top value 0.5%, point lookups) returned
**good, 5/5**. For `status` (3 distinct values, top value 60%,
cross-partition queries) it returned **avoid, 0/5**.

All 13 unit tests pass: `python -m unittest test_server -v`

## Quickstart — Windows PowerShell

```powershell
cd $HOME\Downloads\cosmos-ru-advisor-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m unittest test_server -v
python server.py
```

Test it with the MCP Inspector:

```powershell
npx @modelcontextprotocol/inspector python server.py
```

## Claude Desktop

1. Copy `claude_desktop_config.example.json` into your Claude Desktop
   config file at `%APPDATA%\Claude\claude_desktop_config.json`.
2. Replace `REPLACE_WITH_YOUR_WINDOWS_USERNAME` with your Windows
   username in both paths.
3. Restart Claude Desktop.
4. Try the prompts in `examples.md`, for example:

> Estimate RU for 2 KB documents, 500 reads per second and
> 100 writes per second, then tell me the monthly cost with 10 GB storage.

## Pricing and RU baselines — read this before quoting a bill

East US pay-as-you-go list prices, Dec 2026, from the Azure Cosmos DB
pricing page:

- Manual provisioned: **$0.008 per 100 RU/s per hour**
  (400 RU/s minimum = $23.36/month at 730 hours)
- Autoscale: **$0.012 per 100 RU/s per hour**, scales 10%-100% of max,
  billed per hour at the highest RU/s reached in that hour
- Serverless: **$0.25 per 1,000,000 RUs consumed**
- Transactional storage: **$0.25 per GB per month, per region**

RU baselines, from Microsoft Learn:

- Point read of a 1 KB item (session / eventual / consistent prefix):
  about **1 RU**. Strong and bounded staleness cost about **2x**.
- Create of a 1 KB item with fewer than 5 indexed properties:
  about **5 RU**. Update: about **10 RU**.
- RU cost rises with item size and indexed properties. The size tables
  in `server.py` follow Microsoft's published RU-by-size table.

**Honest limits, by design:** these are estimates. The reliable number
comes from measurement — the `RequestCharge` on a real operation against
representative data. Every tool says so in its output. Prices vary by
region and agreement, so verify on the Azure pricing page.

## Project structure

```
cosmos-ru-advisor-mcp/
├── server.py                            # FastMCP server + all 6 tools
├── test_server.py                       # 13 unit tests, stdlib unittest only
├── requirements.txt                     # fastmcp>=2.0
├── claude_desktop_config.example.json   # Claude Desktop config template
├── examples.md                          # Prompts to try + verified outputs
└── README.md
```

## Resume line

> Built a Cosmos DB RU & Cost Advisor MCP server (Python, FastMCP)
> exposing RU estimation, partition-key advice, and cost projection
> as 6 tools, with verified examples and unit tests; input-driven,
> no live Azure access required.
