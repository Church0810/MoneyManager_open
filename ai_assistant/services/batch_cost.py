"""Reserve a conservative token cost before each billable SDK attempt."""
import json
from decimal import Decimal
from threading import Lock
from urllib.parse import urlparse

from django.conf import settings


class BatchCost:
    # CNY per million tokens. Plus retains the conservative project rates.
    # Flash: https://help.aliyun.com/zh/model-studio/model-pricing (China mainland, 128K).
    INPUT_RATE = Decimal('10')
    OUTPUT_RATE = Decimal('30')
    RATES = {
        'qwen-plus': (INPUT_RATE, OUTPUT_RATE),
        'qwen-flash': (Decimal('0.15'), Decimal('1.5')),
        # D-38: Beijing, up to 32K input tokens; estimate only, not a bill.
        # https://help.aliyun.com/zh/model-studio/model-pricing
        'qwen3-vl-plus': (Decimal('1'), Decimal('10')),
    }
    LIMIT = Decimal('1')

    def __init__(self):
        self.lock = Lock()
        self.model = settings.LLM_MODEL
        self.rates = self.RATES.get(self.model)
        self.calls = self.input_tokens = self.output_tokens = 0
        self.refused = False

    @property
    def estimate(self):
        if self.rates is None:
            return Decimal('0')
        return self.token_cost(self.input_tokens, self.output_tokens)

    def token_cost(self, prompt, completion):
        input_rate, output_rate = self.rates
        return (prompt * input_rate + completion * output_rate) / 1_000_000

    def reserve(self, request):
        with self.lock:
            host = urlparse(settings.LLM_BASE_URL).hostname
            if (self.refused or self.rates is None or request['model'] != self.model
                    or host != 'dashscope.aliyuncs.com'):
                self.refused = True
                return None
            # Use UTF-8 bytes as a conservative input-token allowance, with room
            # for message framing; cap output on the provider request itself.
            prompt = len(json.dumps(request['messages'], ensure_ascii=False).encode()) + 256
            completion = request['max_tokens']
            if self.estimate + self.token_cost(prompt, completion) > self.LIMIT:
                self.refused = True
                return None
            self.calls += 1
            self.input_tokens += prompt
            self.output_tokens += completion
            return prompt, completion

    def observe(self, reserved, usage):
        if usage is None or type(usage.prompt_tokens) is not int or type(usage.completion_tokens) is not int:
            return
        with self.lock:
            self.input_tokens += usage.prompt_tokens - reserved[0]
            self.output_tokens += usage.completion_tokens - reserved[1]
            self.refused |= self.estimate > self.LIMIT

    def snapshot(self, *, include_pricing=False):
        with self.lock:
            result = dict(sdk_calls=self.calls, input_tokens=self.input_tokens,
                          output_tokens=self.output_tokens, estimated_cost=self.estimate)
            if include_pricing:
                input_rate, output_rate = self.rates or (None, None)
                result.update(model=self.model,
                              input_cny_per_million=str(input_rate) if input_rate is not None else None,
                              output_cny_per_million=str(output_rate) if output_rate is not None else None)
            return result
