"""
Cosmos DB RU & Cost Advisor MCP Server
========================================

Personal portfolio project — independent, not affiliated with any employer.

Python + FastMCP server that turns Azure Cosmos DB (API for NoSQL)
capacity planning into tools an AI assistant can run:
RU estimation, partition-key advice, cost projection, scaling plans,
hot-partition checks, and a one-call summary.

Input-driven, no live Azure. You supply the numbers; the tools return
plans, checklists, and risk flags. It does not read, resize, provision,
migrate, or decommission any live Azure resource, and it needs no
subscription, credentials, or API keys.

Pricing and RU baselines
-------------------------
East US pay-as-you-go list prices, as published on the Azure Cosmos DB
pricing page and summarised in Dec 2026 (verify before quoting a bill):
- Manual provisioned throughput: $0.008 per 100 RU/s per hour
  (400 RU/s minimum = $23.36/month at 730 hours)
- Autoscale provisioned throughput: $0.012 per 100 RU/s per hour,
  scales 10%-100% of the maximum, billed per hour at the highest RU/s
  reached in that hour
- Serverless: $0.25 per 1,000,000 RUs consumed
- Transactional storage: $0.25 per GB per month, per region

RU baselines, from Microsoft Learn "Evaluate throughput and request
unit requirements" and "Request unit consumption":
- Point read of a 1 KB item (session / eventual / consistent prefix):
  about 1 RU. Strong and bounded staleness cost about 2x.
- Create of a 1 KB item with fewer than 5 indexed properties:
  about 5 RU. Update of the same item: about 10 RU.
- RU cost rises with item size and with indexed properties.
  The size tables in this file follow the Microsoft-published
  read/write RU-by-size table (1 KB to 1,024 KB).
- Estimates get you close; the reliable number comes from measurement
  (the RequestCharge / x-ms-request-charge on a real operation).
  Every tool says so in its output.

Run it
-------
    python -m venv .venv
    .venv\\Scripts\\Activate.ps1        # Windows PowerShell
    pip install -r requirements.txt
    python server.py

Test it with the MCP Inspector:
    npx @modelcontextprotocol/inspector python server.py

Or connect it to Claude Desktop — see claude_desktop_config.example.json.
"""

from __future__ import annotations

import math
from typing import Any

# ---------------------------------------------------------------------------
# FastMCP import, with a graceful fallback so the pure calculation
# functions can still be imported and unit-tested without FastMCP installed.
# ---------------------------------------------------------------------------
try:
    from fastmcp import FastMCP
except ImportError:  # pragma: no cover - only when FastMCP is not installed
    FastMCP = None  # type: ignore[assignment]

if FastMCP is not None:
    mcp = FastMCP("cosmos-ru-advisor")
else:
    class _DummyMCP:  # minimal stand-in so @mcp.tool() still works
        def tool(self):
            def decorator(fn):
                return fn

            return decorator

    mcp = _DummyMCP()  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants — East US list prices, Dec 2026. Verify on the Azure pricing
# page before quoting a bill; prices vary by region and agreement.
# ---------------------------------------------------------------------------
HOURS_PER_MONTH = 730
SECONDS_PER_MONTH = HOURS_PER_MONTH * 3600  # 2,628,000
MANUAL_PRICE_PER_100_RU_PER_HOUR = 0.008
AUTOSCALE_PRICE_PER_100_RU_PER_HOUR = 0.012
SERVERLESS_PRICE_PER_MILLION_RU = 0.25
STORAGE_PRICE_PER_GB_PER_MONTH = 0.25
MIN_MANUAL_RU_PER_SEC = 400
MIN_AUTOSCALE_MAX_RU_PER_SEC = 1000
MAX_RU_PER_SEC_PER_PHYSICAL_PARTITION = 10_000
PRICING_NOTE = (
    "East US pay-as-you-go list prices, Dec 2026: manual $0.008/100 RU/s/hr, "
    "autoscale $0.012/100 RU/s/hr, serverless $0.25/1M RU, "
    "storage $0.25/GB/month per region. Verify on the Azure Cosmos DB "
    "pricing page — prices vary by region and agreement."
)

# RU per operation by document size (KB), from Microsoft's published
# read/write RU-by-size table. Values between table points are linearly
# interpolated; above 1,024 KB the last segment is extrapolated and the
# result is flagged as an extrapolation.
_READ_RU_BY_SIZE_KB = [
    (1, 1.00), (2, 1.04), (4, 1.14), (8, 1.33), (16, 1.67),
    (32, 2.19), (64, 4.76), (128, 9.95), (256, 20.28),
    (512, 40.95), (1024, 145.90),
]
_WRITE_RU_BY_SIZE_KB = [
    (1, 4.95), (2, 6.29), (4, 6.67), (8, 7.04), (16, 9.52),
    (32, 11.23), (64, 22.67), (128, 48.19), (256, 98.29),
    (512, 184.57), (1024, 625.00),
]

CONSISTENCY_READ_MULTIPLIER = {
    "session": 1.0,
    "eventual": 1.0,
    "consistent_prefix": 1.0,
    "strong": 2.0,
    "bounded_staleness": 2.0,
}


def _interpolate(table: list[tuple[float, float]], size_kb: float) -> tuple[float, bool]:
    """Linear interpolation on a RU-by-size table. Returns (ru, extrapolated)."""
    if size_kb <= table[0][0]:
        return table[0][1], False
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x0 <= size_kb <= x1:
            if x1 == x0:
                return y0, False
            return y0 + (y1 - y0) * (size_kb - x0) / (x1 - x0), False
    # Above the largest table point: extrapolate the last segment.
    (x0, y0), (x1, y1) = table[-2], table[-1]
    slope = (y1 - y0) / (x1 - x0)
    return y1 + slope * (size_kb - x1), True


def _round_up_to_100(value: float) -> int:
    return int(math.ceil(value / 100.0) * 100)


def _validate_positive(name: str, value: float) -> None:
    if value < 0:
        raise ValueError(f"{name} must be 0 or more, got {value}")


# ---------------------------------------------------------------------------
# Core calculations — plain functions, so they can be unit-tested directly.
# ---------------------------------------------------------------------------

def estimate_ru_core(
    doc_size_kb: float,
    point_reads_per_sec: float = 0,
    point_writes_per_sec: float = 0,
    updates_per_sec: float = 0,
    queries_per_sec: float = 0,
    avg_query_ru: float = 50,
    consistency: str = "session",
    indexed_properties: int = 4,
) -> dict[str, Any]:
    for name, value in [
        ("doc_size_kb", doc_size_kb),
        ("point_reads_per_sec", point_reads_per_sec),
        ("point_writes_per_sec", point_writes_per_sec),
        ("updates_per_sec", updates_per_sec),
        ("queries_per_sec", queries_per_sec),
        ("avg_query_ru", avg_query_ru),
    ]:
        _validate_positive(name, value)
    if doc_size_kb == 0:
        raise ValueError("doc_size_kb must be greater than 0")
    if indexed_properties < 0:
        raise ValueError("indexed_properties must be 0 or more")

    consistency_key = consistency.strip().lower().replace(" ", "_")
    if consistency_key not in CONSISTENCY_READ_MULTIPLIER:
        raise ValueError(
            f"Unknown consistency '{consistency}'. Use one of: "
            + ", ".join(sorted(CONSISTENCY_READ_MULTIPLIER))
        )
    read_multiplier = CONSISTENCY_READ_MULTIPLIER[consistency_key]

    read_ru, read_extrapolated = _interpolate(_READ_RU_BY_SIZE_KB, doc_size_kb)
    write_ru, write_extrapolated = _interpolate(_WRITE_RU_BY_SIZE_KB, doc_size_kb)

    # Indexing: Microsoft's worked example adds about 0.2 RU per indexed
    # term on a write. The 5 RU / 10 RU baselines already assume
    # fewer than 5 indexed properties, so only charge above 5.
    index_surcharge = 0.2 * max(0, indexed_properties - 5)
    read_ru_adj = round(read_ru * read_multiplier, 2)
    create_ru = round(write_ru + index_surcharge, 2)
    # An update is roughly a delete + an insert: about 2x a create.
    update_ru = round(2 * create_ru, 2)

    reads_ru_per_sec = round(point_reads_per_sec * read_ru_adj, 2)
    creates_ru_per_sec = round(point_writes_per_sec * create_ru, 2)
    updates_ru_per_sec = round(updates_per_sec * update_ru, 2)
    queries_ru_per_sec = round(queries_per_sec * avg_query_ru, 2)
    total = reads_ru_per_sec + creates_ru_per_sec + updates_ru_per_sec + queries_ru_per_sec

    headroom_ru_per_sec = round(total * 1.20, 2)
    recommended = max(MIN_MANUAL_RU_PER_SEC, _round_up_to_100(headroom_ru_per_sec))

    notes = [
        "Estimate only — measure RequestCharge on real operations against "
        "representative data before provisioning.",
        f"Point read baseline: 1 KB item is about 1 RU at session/eventual "
        f"consistency; {consistency_key} reads cost {read_multiplier}x.",
        "Create baseline: 1 KB item with fewer than 5 indexed properties "
        "is about 5 RU; update is about 10 RU.",
    ]
    if read_extrapolated or write_extrapolated:
        notes.append(
            "Document size is above the 1,024 KB published table point, "
            "so the RU figure is extrapolated — treat it as rough."
        )
    if indexed_properties > 5:
        notes.append(
            f"{indexed_properties} indexed properties adds about "
            f"{index_surcharge:.1f} RU per write. Index only properties "
            "you actually query to cut write cost."
        )
    if queries_per_sec > 0:
        notes.append(
            "Query RU is the value you supplied. Cross-partition queries "
            "can cost 10-100x a point read — use the measured query charge "
            "when you have it, not the 50 RU default."
        )

    return {
        "doc_size_kb": doc_size_kb,
        "consistency": consistency_key,
        "ru_per_operation": {
            "point_read_ru": read_ru_adj,
            "create_ru": create_ru,
            "update_ru": update_ru,
            "avg_query_ru": avg_query_ru,
        },
        "breakdown_ru_per_sec": {
            "point_reads": reads_ru_per_sec,
            "creates": creates_ru_per_sec,
            "updates": updates_ru_per_sec,
            "queries": queries_ru_per_sec,
        },
        "estimated_ru_per_sec": round(total, 2),
        "with_20_percent_headroom_ru_per_sec": headroom_ru_per_sec,
        "recommended_provisioned_ru_per_sec": recommended,
        "minimum_manual_ru_per_sec": MIN_MANUAL_RU_PER_SEC,
        "assumptions": notes,
    }


def cost_projection_core(
    ru_per_sec: float,
    storage_gb: float = 0,
    regions: int = 1,
    monthly_ru_consumed: float | None = None,
    autoscale_utilization: float = 0.5,
) -> dict[str, Any]:
    _validate_positive("ru_per_sec", ru_per_sec)
    _validate_positive("storage_gb", storage_gb)
    if regions < 1:
        raise ValueError("regions must be 1 or more")
    if not 0.1 <= autoscale_utilization <= 1.0:
        raise ValueError("autoscale_utilization must be between 0.1 and 1.0")

    # Manual: billed for the full provisioned amount, every hour.
    manual_ru = max(MIN_MANUAL_RU_PER_SEC, _round_up_to_100(ru_per_sec))
    manual_throughput = (manual_ru / 100) * MANUAL_PRICE_PER_100_RU_PER_HOUR * HOURS_PER_MONTH
    # Autoscale: max is rounded up to the next 1,000 RU/s, billed at the
    # highest RU/s reached each hour — modelled here as
    # max * utilization, floored at 10% of max.
    autoscale_max = max(MIN_AUTOSCALE_MAX_RU_PER_SEC, _round_up_to_100(ru_per_sec))
    autoscale_max = int(math.ceil(autoscale_max / 1000.0) * 1000)
    billed_autoscale_ru = max(0.1 * autoscale_max, autoscale_max * autoscale_utilization)
    autoscale_throughput = (
        (billed_autoscale_ru / 100) * AUTOSCALE_PRICE_PER_100_RU_PER_HOUR * HOURS_PER_MONTH
    )
    # Serverless: billed only for RUs actually consumed.
    if monthly_ru_consumed is None:
        monthly_ru_consumed = ru_per_sec * SECONDS_PER_MONTH
    serverless_throughput = (monthly_ru_consumed / 1_000_000) * SERVERLESS_PRICE_PER_MILLION_RU

    storage_monthly = storage_gb * STORAGE_PRICE_PER_GB_PER_MONTH * regions

    def _total(throughput: float) -> float:
        return round(throughput * regions + storage_monthly, 2)

    modes = {
        "manual_provisioned": {
            "provisioned_ru_per_sec": manual_ru,
            "throughput_per_month_usd": round(manual_throughput * regions, 2),
            "total_per_month_usd": _total(manual_throughput),
        },
        "autoscale": {
            "autoscale_max_ru_per_sec": autoscale_max,
            "modelled_billed_ru_per_sec": round(billed_autoscale_ru, 2),
            "autoscale_utilization_assumed": autoscale_utilization,
            "throughput_per_month_usd": round(autoscale_throughput * regions, 2),
            "total_per_month_usd": _total(autoscale_throughput),
        },
        "serverless": {
            "monthly_ru_consumed": round(monthly_ru_consumed, 2),
            "throughput_per_month_usd": round(serverless_throughput * regions, 2),
            "total_per_month_usd": _total(serverless_throughput),
        },
    }
    cheapest = min(modes, key=lambda k: modes[k]["total_per_month_usd"])

    return {
        "ru_per_sec": ru_per_sec,
        "storage_gb": storage_gb,
        "regions": regions,
        "storage_per_month_usd": round(storage_monthly, 2),
        "modes": modes,
        "cheapest_mode_on_throughput_alone": cheapest,
        "pricing_note": PRICING_NOTE,
        "caveats": [
            "Serverless is single-region and caps at 5,000 RU/s per physical "
            "partition — it is not the cheapest choice for steady, high traffic.",
            "Autoscale costs 1.5x the manual rate per RU/s, so it only wins "
            "when traffic is spiky and the average is well below the peak.",
            "Multi-region writes, reserved capacity, and Enterprise Agreement "
            "pricing change these numbers. Storage is charged per region.",
        ],
    }


def partition_key_advisor_core(
    candidate_key: str,
    distinct_values: int,
    total_documents: int,
    top_value_share_percent: float,
    access_pattern: str = "point_lookup",
) -> dict[str, Any]:
    if total_documents <= 0:
        raise ValueError("total_documents must be greater than 0")
    if distinct_values <= 0:
        raise ValueError("distinct_values must be greater than 0")
    if not 0 <= top_value_share_percent <= 100:
        raise ValueError("top_value_share_percent must be between 0 and 100")
    pattern = access_pattern.strip().lower().replace(" ", "_")
    if pattern not in {"point_lookup", "range_query", "cross_partition_query"}:
        raise ValueError(
            "access_pattern must be point_lookup, range_query, or cross_partition_query"
        )

    cardinality_ratio = distinct_values / total_documents
    reasons: list[str] = []
    risks: list[str] = []
    score = 0

    if cardinality_ratio >= 0.1:
        score += 2
        reasons.append(f"High cardinality: {distinct_values:,} distinct values "
                       f"for {total_documents:,} documents.")
    elif cardinality_ratio >= 0.01:
        score += 1
        reasons.append(f"Moderate cardinality: {distinct_values:,} distinct values "
                       f"for {total_documents:,} documents.")
    else:
        risks.append(f"Low cardinality: only {distinct_values:,} distinct values "
                     f"for {total_documents:,} documents — few physical partitions "
                     "will carry the load.")

    if top_value_share_percent <= 5:
        score += 2
        reasons.append(f"No hot value: the largest value is "
                       f"{top_value_share_percent}% of documents.")
    elif top_value_share_percent <= 20:
        score += 1
        reasons.append(f"Largest value is {top_value_share_percent}% of documents — "
                       "watch it, but not a hot partition yet.")
    else:
        risks.append(f"Hot value: the largest value is {top_value_share_percent}% "
                     "of documents. That partition will hit the 10,000 RU/s "
                     "per-physical-partition limit first and throttle first.")

    if pattern == "point_lookup":
        score += 1
        reasons.append("Point lookups by id + partition key are the cheapest "
                       "access pattern (about 1 RU for a 1 KB item).")
    elif pattern == "range_query":
        reasons.append("Range queries on the partition key stay inside one "
                       "partition when the range is narrow; wide ranges fan out.")
    else:
        score -= 1
        risks.append("Cross-partition queries fan out to every physical partition "
                     "and can cost 10-100x a point read.")

    verdict = "good" if score >= 4 else "caution" if score >= 2 else "avoid"
    return {
        "candidate_key": candidate_key,
        "distinct_values": distinct_values,
        "total_documents": total_documents,
        "cardinality_ratio": round(cardinality_ratio, 4),
        "top_value_share_percent": top_value_share_percent,
        "access_pattern": pattern,
        "verdict": verdict,
        "score_out_of_5": max(0, min(5, score)),
        "reasons": reasons,
        "risks": risks,
        "alternatives_if_avoid": [
            "Use a synthetic partition key, e.g. tenant_id + month, to spread a hot value.",
            "Use a high-cardinality field you actually filter on, not a low-cardinality status or category.",
            "If the hot value is unavoidable, split it with a suffix (e.g. order_id + shard 0-9) and query all shards.",
        ],
    }


def hot_partition_check_core(
    partition_shares_percent: list[float],
    total_ru_per_sec: float,
) -> dict[str, Any]:
    if not partition_shares_percent:
        raise ValueError("partition_shares_percent must not be empty")
    if any(s < 0 for s in partition_shares_percent):
        raise ValueError("partition shares must be 0 or more")
    _validate_positive("total_ru_per_sec", total_ru_per_sec)

    total_share = sum(partition_shares_percent)
    shares = [s / total_share * 100 if total_share else 0 for s in partition_shares_percent]
    top_share = max(shares)
    mean_share = 100 / len(shares)
    # Coefficient of variation across partitions, as a skew measure.
    mean = sum(shares) / len(shares)
    variance = sum((s - mean) ** 2 for s in shares) / len(shares)
    cv = (variance ** 0.5 / mean) if mean else 0

    top_ru_per_sec = total_ru_per_sec * top_share / 100
    # Effective usable throughput if the hottest partition caps at 10,000 RU/s.
    if top_share > 0:
        effective_ru_per_sec = MAX_RU_PER_SEC_PER_PHYSICAL_PARTITION / (top_share / 100)
    else:
        effective_ru_per_sec = float("inf")

    # Verdict by how far the hottest partition sits above the mean share.
    # A perfectly even spread has top == mean, whatever the partition count.
    top_to_mean = top_share / mean_share if mean_share else 0
    if top_to_mean <= 1.25:
        verdict = "balanced"
    elif top_to_mean <= 2.0:
        verdict = "skewed"
    else:
        verdict = "hot_partition"

    actions = []
    if verdict == "balanced":
        actions.append("No action needed — traffic is spread well enough.")
    if verdict in {"skewed", "hot_partition"}:
        actions.append("Check the partition key for the hottest value; see partition_key_advisor.")
        actions.append("Enable dynamic autoscale so one hot partition does not lift the whole container.")
        actions.append("Split the hot logical partition, e.g. with a synthetic suffix, before it hits 10,000 RU/s.")
    if top_ru_per_sec >= MAX_RU_PER_SEC_PER_PHYSICAL_PARTITION:
        actions.append("URGENT: the hottest partition is already at or above the "
                       "10,000 RU/s per-physical-partition limit — expect 429s.")

    return {
        "num_partitions": len(shares),
        "partition_shares_percent": [round(s, 2) for s in shares],
        "top_partition_share_percent": round(top_share, 2),
        "mean_partition_share_percent": round(mean_share, 2),
        "top_partition_share_vs_mean": round(top_to_mean, 2),
        "coefficient_of_variation": round(cv, 2),
        "top_partition_ru_per_sec": round(top_ru_per_sec, 2),
        "max_ru_per_sec_per_physical_partition": MAX_RU_PER_SEC_PER_PHYSICAL_PARTITION,
        "effective_usable_ru_per_sec_before_hot_partition_caps": (
            round(effective_ru_per_sec, 2) if effective_ru_per_sec != float("inf") else None
        ),
        "verdict": verdict,
        "actions": actions,
    }


def throughput_scaling_plan_core(
    current_ru_per_sec: int,
    target_ru_per_sec: int,
    mode: str = "manual",
) -> dict[str, Any]:
    if current_ru_per_sec <= 0 or target_ru_per_sec <= 0:
        raise ValueError("RU/s values must be greater than 0")
    mode_key = mode.strip().lower()
    if mode_key not in {"manual", "autoscale", "serverless"}:
        raise ValueError("mode must be manual, autoscale, or serverless")

    scale_factor = target_ru_per_sec / current_ru_per_sec
    # Batches: no single jump larger than 2x, at least 2 batches for a big jump.
    batches = 1 if scale_factor <= 2 else 2 if scale_factor <= 4 else 3
    steps = []
    for i in range(1, batches + 1):
        step_ru = int(round(current_ru_per_sec * (scale_factor ** (i / batches))))
        step_ru = _round_up_to_100(step_ru)
        steps.append({
            "batch": i,
            "target_ru_per_sec": step_ru,
            "pause_gate": "Wait 15-30 minutes. Proceed only if 429 rate < 1%, "
                          "p99 latency is flat, and no partition is above 80% "
                          "of 10,000 RU/s.",
        })

    return {
        "current_ru_per_sec": current_ru_per_sec,
        "target_ru_per_sec": target_ru_per_sec,
        "scale_factor": round(scale_factor, 2),
        "mode": mode_key,
        "physical_partition_check": (
            f"At {target_ru_per_sec:,} RU/s you need at least "
            f"{math.ceil(target_ru_per_sec / MAX_RU_PER_SEC_PER_PHYSICAL_PARTITION)} "
            "physical partition(s) at 10,000 RU/s each. Cosmos DB splits "
            "partitions automatically as storage grows, but a hot logical "
            "partition cannot be split by adding RU/s."
        ),
        "phases": [
            {
                "phase": 1,
                "name": "Baseline",
                "steps": [
                    "Record current RU/s, 429 rate, p99 latency, and RU use per partition for 1 hour.",
                    "Confirm the partition key is not hot — run hot_partition_check first.",
                    "Pick a low-traffic window and tell on-call what is changing.",
                ],
            },
            {
                "phase": 2,
                "name": "Pilot",
                "steps": [
                    "Apply the first batch only, in one region first if multi-region.",
                    "Watch for 15-30 minutes before the next batch.",
                ],
            },
            {
                "phase": 3,
                "name": "Rollout in batches",
                "steps": [f"Batch {s['batch']}: raise to {s['target_ru_per_sec']:,} RU/s. {s['pause_gate']}" for s in steps],
            },
            {
                "phase": 4,
                "name": "Validation",
                "steps": [
                    "Run the peak workload for 30 minutes and confirm 429 rate < 1%.",
                    "Confirm p99 latency is back to baseline.",
                    "Confirm cost matches cost_projection for the new RU/s.",
                ],
            },
            {
                "phase": 5,
                "name": "Rollback trigger",
                "steps": [
                    "Roll back to the previous RU/s if 429 rate stays above 1% for 5 minutes, "
                    "p99 latency doubles, or a single partition hits 10,000 RU/s.",
                    "Never retry a destructive step without re-validation — "
                    "re-check the partition key before scaling again.",
                ],
            },
        ],
        "mode_note": (
            "Manual: you set each batch. Autoscale: set the max to the target "
            "and let it scale 10%-100%, but still validate in batches. "
            "Serverless: no RU/s to set — this plan does not apply; check the "
            "5,000 RU/s per-partition cap instead."
            if mode_key != "serverless" else
            "Serverless has no RU/s to scale. Check the 5,000 RU/s per-partition "
            "cap and the single-region limit instead of this RU/s plan."
        ),
    }


# ---------------------------------------------------------------------------
# MCP tools — thin wrappers over the core functions above.
# ---------------------------------------------------------------------------

@mcp.tool()
def estimate_capacity(
    doc_size_kb: float,
    point_reads_per_sec: float = 0,
    point_writes_per_sec: float = 0,
    updates_per_sec: float = 0,
    queries_per_sec: float = 0,
    avg_query_ru: float = 50,
    consistency: str = "session",
    indexed_properties: int = 4,
) -> dict[str, Any]:
    """Estimate Cosmos DB RU/s for a workload.

    Give document size in KB and requests per second for point reads,
    creates, updates, and queries. Returns RU per operation, a breakdown
    in RU/s, and a recommended provisioned RU/s with 20% headroom.
    """
    return estimate_ru_core(
        doc_size_kb, point_reads_per_sec, point_writes_per_sec,
        updates_per_sec, queries_per_sec, avg_query_ru,
        consistency, indexed_properties,
    )


@mcp.tool()
def partition_key_advisor(
    candidate_key: str,
    distinct_values: int,
    total_documents: int,
    top_value_share_percent: float,
    access_pattern: str = "point_lookup",
) -> dict[str, Any]:
    """Judge a Cosmos DB partition-key candidate.

    Give the key name, how many distinct values it has, total documents,
    the largest value's share in percent, and the access pattern
    (point_lookup, range_query, or cross_partition_query).
    Returns a verdict (good / caution / avoid) with reasons and risks.
    """
    return partition_key_advisor_core(
        candidate_key, distinct_values, total_documents,
        top_value_share_percent, access_pattern,
    )


@mcp.tool()
def cost_projection(
    ru_per_sec: float,
    storage_gb: float = 0,
    regions: int = 1,
    monthly_ru_consumed: float | None = None,
    autoscale_utilization: float = 0.5,
) -> dict[str, Any]:
    """Project monthly Cosmos DB cost for manual, autoscale, and serverless.

    Give RU/s, storage in GB, and number of regions. For serverless,
    monthly_ru_consumed is optional — it defaults to RU/s x 2,628,000
    seconds in a month. Prices are East US list prices, Dec 2026.
    """
    return cost_projection_core(
        ru_per_sec, storage_gb, regions, monthly_ru_consumed, autoscale_utilization,
    )


@mcp.tool()
def throughput_scaling_plan(
    current_ru_per_sec: int,
    target_ru_per_sec: int,
    mode: str = "manual",
) -> dict[str, Any]:
    """Plan a Cosmos DB throughput increase in batches with pause gates.

    Give current and target RU/s and the mode (manual, autoscale, or
    serverless). Returns a five-phase checklist: baseline, pilot,
    rollout, validation, and rollback trigger.
    """
    return throughput_scaling_plan_core(current_ru_per_sec, target_ru_per_sec, mode)


@mcp.tool()
def hot_partition_check(
    partition_shares_percent: list[float],
    total_ru_per_sec: float,
) -> dict[str, Any]:
    """Check for a hot partition from per-partition RU shares.

    Give the RU share of each partition in percent (they do not need to
    sum to 100 — they are normalised) and total RU/s. Returns the top
    partition's share and RU/s, a skew verdict, and actions.
    """
    return hot_partition_check_core(partition_shares_percent, total_ru_per_sec)


@mcp.tool()
def cost_summary(
    doc_size_kb: float,
    point_reads_per_sec: float = 0,
    point_writes_per_sec: float = 0,
    updates_per_sec: float = 0,
    queries_per_sec: float = 0,
    avg_query_ru: float = 50,
    consistency: str = "session",
    indexed_properties: int = 4,
    storage_gb: float = 0,
    regions: int = 1,
) -> dict[str, Any]:
    """One-call Cosmos DB summary: RU estimate + cost for all three modes.

    Combines estimate_capacity and cost_projection, with assumptions
    listed first. Use this when you want the brief, not the detail.
    """
    estimate = estimate_ru_core(
        doc_size_kb, point_reads_per_sec, point_writes_per_sec,
        updates_per_sec, queries_per_sec, avg_query_ru,
        consistency, indexed_properties,
    )
    cost = cost_projection_core(
        estimate["recommended_provisioned_ru_per_sec"], storage_gb, regions,
    )
    return {
        "assumptions": estimate["assumptions"],
        "pricing_note": cost["pricing_note"],
        "estimated_ru_per_sec": estimate["estimated_ru_per_sec"],
        "recommended_provisioned_ru_per_sec": estimate["recommended_provisioned_ru_per_sec"],
        "breakdown_ru_per_sec": estimate["breakdown_ru_per_sec"],
        "monthly_cost_usd": {
            mode: details["total_per_month_usd"]
            for mode, details in cost["modes"].items()
        },
        "cheapest_mode_on_throughput_alone": cost["cheapest_mode_on_throughput_alone"],
        "caveats": cost["caveats"],
    }


if __name__ == "__main__":
    if FastMCP is None:
        raise SystemExit(
            "FastMCP is not installed. Run: pip install -r requirements.txt"
        )
    mcp.run()
