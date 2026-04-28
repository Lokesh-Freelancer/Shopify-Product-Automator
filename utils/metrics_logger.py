"""
Shopify Automator Pro V1.0 - Performance & Metrics Logger
==========================================================
Provides high-precision timing and diagnostic reporting for Shopify API calls.
Helps optimize "Chunk Sizes" for Bulk Mutations based on real-world latency.
"""

import time
import logging
from utils.helpers import setup_logger

# Initialize a dedicated Performance Logger
perf_logger = setup_logger("performance", "performance.log")

class MetricsLogger:
    def __init__(self, operation_name="Operation"):
        self.operation_name = operation_name
        self.start_time = None
        self.end_time = None
        self.duration = None

    def start(self):
        """Starts the stopwatch."""
        self.start_time = time.time()
        return self

    def stop(self):
        """Stops the stopwatch and calculates duration."""
        self.end_time = time.time()
        if self.start_time:
            self.duration = self.end_time - self.start_time
        return self

    def log_diagnostic(self, item_count=1, level="INFO"):
        """
        Analyzes the duration and provides a Performance Tip.
        Thresholds are based on Shopify API's "Sweet Spot" (3s - 10s per batch).
        """
        if self.duration is None:
            return

        perf_tip = ""
        avg_time = self.duration / item_count if item_count > 0 else self.duration

        # Diagnostic Logic for Bulk Operations
        if self.duration < 3.0:
            perf_tip = "🚀 [FAST] Shopify is responsive. Consider increasing Chunk Size (e.g. to 100) to maximize throughput."
        elif self.duration > 15.0:
            perf_tip = "⚠️ [SLOW] High latency detected. Recommended: Decrease Chunk Size (e.g. to 25) to prevent timeouts."
        else:
            perf_tip = "🤴 [OPTIMAL] System is in the Sweet Spot. Current settings are efficient."

        log_msg = (
            f"⚡ [PERF] {self.operation_name} took {self.duration:.2f}s | "
            f"Items: {item_count} | Avg: {avg_time:.4f}s/item. "
            f"TIP: {perf_tip}"
        )
        
        if str(level).upper() == "DEBUG":
            perf_logger.debug(log_msg)
        else:
            perf_logger.info(log_msg)
            
        return log_msg

# Singleton instance for easy access
metrics = MetricsLogger()
