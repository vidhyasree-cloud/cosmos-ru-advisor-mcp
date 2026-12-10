"""Unit tests for the Cosmos DB RU & Cost Advisor core calculations.

Run with the standard library only — no pytest, no FastMCP needed:

    python -m unittest test_server -v

The tests import the core functions from server.py directly, so they
run even if FastMCP is not installed.
"""

import unittest

from server import (
    cost_projection_core,
    estimate_ru_core,
    hot_partition_check_core,
    partition_key_advisor_core,
    throughput_scaling_plan_core,
)


class TestEstimateRu(unittest.TestCase):
    def test_1kb_baseline_matches_microsoft_learn(self):
        # 1 KB item: point read ~1 RU, create ~5 RU, update ~10 RU.
        result = estimate_ru_core(
            doc_size_kb=1,
            point_reads_per_sec=100,
            point_writes_per_sec=10,
            updates_per_sec=5,
        )
        self.assertAlmostEqual(result["ru_per_operation"]["point_read_ru"], 1.0)
        self.assertAlmostEqual(result["ru_per_operation"]["create_ru"], 4.95, places=1)
        self.assertAlmostEqual(result["ru_per_operation"]["update_ru"], 9.9, places=1)
        # 100*1 + 10*4.95 + 5*9.9 = 199.0 RU/s
        self.assertAlmostEqual(result["estimated_ru_per_sec"], 199.0, places=1)
        # With 20% headroom: 238.8 -> rounded up to 400 (the manual minimum)
        self.assertEqual(result["recommended_provisioned_ru_per_sec"], 400)

    def test_strong_consistency_doubles_reads(self):
        session = estimate_ru_core(1, point_reads_per_sec=100)
        strong = estimate_ru_core(1, point_reads_per_sec=100, consistency="strong")
        self.assertAlmostEqual(
            strong["ru_per_operation"]["point_read_ru"],
            2 * session["ru_per_operation"]["point_read_ru"],
        )

    def test_worked_example_1000_gb_style(self):
        # The example from the README: 2 KB docs, 500 reads/s, 100 writes/s.
        result = estimate_ru_core(
            doc_size_kb=2, point_reads_per_sec=500, point_writes_per_sec=100
        )
        # Read 1.04 RU x 500 = 520; create 6.29 RU x 100 = 629; total 1,149
        self.assertAlmostEqual(result["estimated_ru_per_sec"], 1149.0, places=1)
        # 1,149 x 1.2 = 1,378.8 -> rounded up to 1,400
        self.assertEqual(result["recommended_provisioned_ru_per_sec"], 1400)

    def test_invalid_inputs_raise(self):
        with self.assertRaises(ValueError):
            estimate_ru_core(0, point_reads_per_sec=10)
        with self.assertRaises(ValueError):
            estimate_ru_core(1, point_reads_per_sec=-1)
        with self.assertRaises(ValueError):
            estimate_ru_core(1, consistency="not-a-level")


class TestCostProjection(unittest.TestCase):
    def test_manual_400_ru_minimum(self):
        result = cost_projection_core(400, storage_gb=10, regions=1)
        # Throughput: 4 x $0.008 x 730 = $23.36; storage: 10 x $0.25 = $2.50
        self.assertAlmostEqual(
            result["modes"]["manual_provisioned"]["total_per_month_usd"], 25.86
        )

    def test_manual_1000_ru(self):
        result = cost_projection_core(1000, storage_gb=0, regions=1)
        # 10 x $0.008 x 730 = $58.40
        self.assertAlmostEqual(
            result["modes"]["manual_provisioned"]["total_per_month_usd"], 58.40
        )

    def test_serverless_20m_ru(self):
        result = cost_projection_core(
            100, storage_gb=0, regions=1, monthly_ru_consumed=20_000_000
        )
        # 20 x $0.25 = $5.00
        self.assertAlmostEqual(
            result["modes"]["serverless"]["total_per_month_usd"], 5.00
        )


class TestPartitionKeyAdvisor(unittest.TestCase):
    def test_good_high_cardinality_key(self):
        result = partition_key_advisor_core(
            "user_id", distinct_values=100_000, total_documents=1_000_000,
            top_value_share_percent=0.5, access_pattern="point_lookup",
        )
        self.assertEqual(result["verdict"], "good")

    def test_avoid_low_cardinality_hot_key(self):
        result = partition_key_advisor_core(
            "status", distinct_values=3, total_documents=1_000_000,
            top_value_share_percent=60, access_pattern="cross_partition_query",
        )
        self.assertEqual(result["verdict"], "avoid")
        self.assertTrue(result["risks"])


class TestHotPartitionCheck(unittest.TestCase):
    def test_balanced_partitions(self):
        result = hot_partition_check_core([25, 25, 25, 25], total_ru_per_sec=1000)
        self.assertEqual(result["verdict"], "balanced")

    def test_hot_partition_flagged(self):
        result = hot_partition_check_core([70, 10, 10, 10], total_ru_per_sec=1000)
        self.assertEqual(result["verdict"], "hot_partition")
        self.assertAlmostEqual(result["top_partition_ru_per_sec"], 700.0)


class TestThroughputScalingPlan(unittest.TestCase):
    def test_big_jump_uses_three_batches(self):
        result = throughput_scaling_plan_core(1000, 8000, mode="manual")
        self.assertEqual(len(result["phases"][2]["steps"]), 3)
        self.assertIn("8,000", result["phases"][2]["steps"][-1])

    def test_small_jump_uses_one_batch(self):
        result = throughput_scaling_plan_core(1000, 1500, mode="manual")
        self.assertEqual(len(result["phases"][2]["steps"]), 1)


if __name__ == "__main__":
    unittest.main()
