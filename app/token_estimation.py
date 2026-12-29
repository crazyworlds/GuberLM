from . import settings


def __getattr__(name):
    # Backwards-compatible dynamic attributes (values may change at runtime).
    if name == "DEFAULT_NUM_PREDICT":
        return settings.get("DEFAULT_NUM_PREDICT")
    if name == "DEFAULT_NUM_CTX":
        return settings.get("DEFAULT_NUM_CTX")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def estimate_tokens(messages, tools=None):
    cpt = max(0.1, float(settings.get("TOKEN_CHARS_PER_TOKEN")))
    image_tokens = int(settings.get("IMAGE_TOKEN_ESTIMATE"))
    total = 0
    for m in messages or []:
        content = m.get("content", "") if isinstance(m, dict) else ""
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    total += int(len(part.get("text", "")) / cpt)
                elif isinstance(part, dict) and part.get("type") in ("image_url", "image"):
                    total += image_tokens
        elif isinstance(content, str):
            total += int(len(content) / cpt)
        total += 4
    if tools:
        import json
        total += int(len(json.dumps(tools)) / cpt)
    return total

def scale_num_ctx(estimate, explicit=None):
    if explicit is not None:
        return explicit
    if estimate > settings.get("NUM_CTX_SCALE_THRESHOLD_2"):
        return settings.get("NUM_CTX_SCALE_VALUE_2")
    if estimate > settings.get("NUM_CTX_SCALE_THRESHOLD_1"):
        return settings.get("NUM_CTX_SCALE_VALUE_1")
    return settings.get("DEFAULT_NUM_CTX")


class ThinkStripper:
    """Stateful filter removing think blocks across streamed chunks."""

    OPEN = chr(60) + "think" + chr(62)
    CLOSE = chr(60) + "/think" + chr(62)

    def __init__(self):
        self.in_think = False
        self.pending = ""

    @staticmethod
    def _partial_suffix(data, tag):
        for k in range(1, len(tag)):
            if data.endswith(tag[:k]):
                return k
        return 0

    def feed(self, text):
        if not text:
            return ""
        data = self.pending + text
        self.pending = ""
        out = []
        i = 0
        n = len(data)
        while i < n:
            if not self.in_think:
                idx = data.find(self.OPEN, i)
                if idx == -1:
                    keep = self._partial_suffix(data, self.OPEN)
                    if keep:
                        out.append(data[i:n - keep])
                        self.pending = data[n - keep:]
                    else:
                        out.append(data[i:])
                    break
                out.append(data[i:idx])
                self.in_think = True
                i = idx + len(self.OPEN)
            else:
                idx = data.find(self.CLOSE, i)
                if idx == -1:
                    keep = self._partial_suffix(data, self.CLOSE)
                    if keep:
                        self.pending = data[n - keep:]
                    break
                self.in_think = False
                i = idx + len(self.CLOSE)
        return "".join(out)

    def flush(self):
        if self.in_think:
            self.pending = ""
            return ""
        p = self.pending
        self.pending = ""
        return p


def strip_think_text(text):
    if not isinstance(text, str):
        return text
    s = ThinkStripper()
    return s.feed(text) + s.flush()


def compute_tps(prompt_tokens, completion_tokens, eval_duration_ns, elapsed_s):
    """Tokens/sec from Ollama eval_duration (ns) or elapsed wall time."""
    if not completion_tokens:
        return None
    try:
        if eval_duration_ns and eval_duration_ns > 0:
            return float(completion_tokens) / (float(eval_duration_ns) / 1e9)
    except Exception:
        pass
    if elapsed_s and elapsed_s > 0:
        return float(completion_tokens) / float(elapsed_s)
    return None