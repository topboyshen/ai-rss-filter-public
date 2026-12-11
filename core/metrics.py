"""Scoring counters local to this process. The HTTP /metrics endpoint lives in admin_routes."""

from collections import defaultdict
from threading import Lock


class MetricsCollector:
    """线程安全的 LLM 调用和快速放行计数器"""

    def __init__(self):
        self.lock = Lock()

        # LLM API metrics
        self.llm_calls_total = defaultdict(int)  # {backend_name: count}
        self.llm_calls_success = defaultdict(int)
        self.llm_calls_failed = defaultdict(int)
        self.llm_latency_sum = defaultdict(float)  # {backend_name: total_ms}
        self.llm_latency_count = defaultdict(int)
        self.llm_tokens_input = defaultdict(int)
        self.llm_tokens_output = defaultdict(int)

        self.fast_pass_hits = defaultdict(int)  # {tier_name: count}

    def record_llm_call(self, backend_name: str, success: bool, latency_ms: float,
                       input_tokens: int = 0, output_tokens: int = 0):
        """记录 LLM API 调用"""
        with self.lock:
            self.llm_calls_total[backend_name] += 1
            if success:
                self.llm_calls_success[backend_name] += 1
                self.llm_latency_sum[backend_name] += latency_ms
                self.llm_latency_count[backend_name] += 1
                self.llm_tokens_input[backend_name] += input_tokens
                self.llm_tokens_output[backend_name] += output_tokens
            else:
                self.llm_calls_failed[backend_name] += 1

    def record_fast_pass(self, tier_name: str):
        """记录 fast pass 命中"""
        with self.lock:
            self.fast_pass_hits[tier_name] += 1


# 全局实例
_metrics = MetricsCollector()


def get_metrics() -> MetricsCollector:
    """获取全局 metrics 收集器"""
    return _metrics
