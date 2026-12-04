"""仅汇总当前运行。异步子任务共享计数，互不混入其他运行。"""
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class RunUsage:
    hits: int = 0
    requests: int = 0
    timeouts: int = 0
    unmatched: int = 0
    tokens: int = 0
    reported: int = 0

    def add_tokens(self, count):
        if isinstance(count, int) and count >= 0:
            self.tokens += count
            self.reported += 1

    def summary(self):
        tokens = f"{self.tokens}（{self.reported} 次返回用量）" if self.reported else "未报告"
        return (f"本次运行：题库命中 {self.hits} 次，AI 调用 {self.requests} 次，"
                f"超时 {self.timeouts} 次，选项匹配失败 {self.unmatched} 次，Token {tokens}。")


current_usage = ContextVar("answer_run_usage", default=None)
