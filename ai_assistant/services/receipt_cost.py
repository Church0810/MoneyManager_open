"""Fail-closed budget for the synthetic vision round (including JSON retries)."""
from decimal import Decimal
from threading import Lock
from urllib.parse import urlparse

from django.conf import settings

from ai_assistant.services.batch_cost import BatchCost


class ReceiptCost:
    # Restrict vision to the model whose rate D-38 approved.
    LIMIT = BatchCost.LIMIT
    MAX_CALLS = 20

    def __init__(self):
        self.lock = Lock()
        self.model = settings.LLM_VISION_MODEL
        self.rates = BatchCost.RATES.get(self.model) if self.model == 'qwen3-vl-plus' else None
        self.calls = self.input_tokens = self.output_tokens = self.observed_calls = 0
        self.refused = False

    def token_cost(self, prompt, completion):
        if self.rates is None:
            return Decimal('0')
        return (prompt * self.rates[0] + completion * self.rates[1]) / 1_000_000

    def reserve(self, request, *, image_size):
        width, height = image_size
        with self.lock:
            if (self.refused or self.rates is None or request['model'] != self.model
                    or urlparse(settings.LLM_BASE_URL).hostname != 'dashscope.aliyuncs.com'
                    or self.calls >= self.MAX_CALLS):
                self.refused = True
                return None
            # Never estimate tokens from the size of base64 image transport.
            text, images = [], 0
            for message in request['messages']:
                content = message['content']
                if isinstance(content, str):
                    text.append(content)
                else:
                    for part in content:
                        if part.get('type') == 'image_url':
                            images += 1
                        elif part.get('type') == 'text':
                            text.append(part['text'])
                        else:
                            self.refused = True
                            return None
            completion = request.get('max_tokens')
            if (images != 1 or type(completion) is not int or not 0 < completion <= 350
                    or any(type(side) is not int or side <= 0 for side in (width, height))):
                self.refused = True
                return None
            image_tokens = min(4096, (width * height + 783) // 784)
            text_bytes = sum(len(part.encode('utf-8')) for part in text)
            prompt = image_tokens + (text_bytes + 3) // 4 + 256
            if self.token_cost(self.input_tokens + prompt, self.output_tokens + completion) > self.LIMIT:
                self.refused = True
                return None
            self.calls += 1
            self.input_tokens += prompt
            self.output_tokens += completion
            return prompt, completion

    def observe(self, reserved, usage):
        prompt = getattr(usage, 'prompt_tokens', None)
        completion = getattr(usage, 'completion_tokens', None)
        if type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0:
            return  # Keep the conservative reservation when usage is absent/invalid.
        with self.lock:
            self.observed_calls += 1
            self.input_tokens += prompt - reserved[0]
            self.output_tokens += completion - reserved[1]
            self.refused |= self.token_cost(self.input_tokens, self.output_tokens) > self.LIMIT

    def snapshot(self):
        with self.lock:
            return dict(model=self.model, sdk_calls=self.calls, observed_calls=self.observed_calls,
                        input_tokens=self.input_tokens, output_tokens=self.output_tokens,
                        estimated_cost=str(self.token_cost(self.input_tokens, self.output_tokens)),
                        input_cny_per_million=str(self.rates[0]) if self.rates else None,
                        output_cny_per_million=str(self.rates[1]) if self.rates else None,
                        unobserved_reservations=self.calls-self.observed_calls,
                        refused=self.refused, label='保守估算非账单、实际扣费未核实')
