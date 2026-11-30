# File: patches the installed vLLM (0.31.0) so Qwen3.8-Flash-Next-FP8 runs on A100 (sm80). The model's n-gram (PLE)
# embedding table is FP8 in pinned host memory and its Triton lookup kernel only copies rows, but Triton has no FP8
# type on sm80 and refuses to compile it; passing the table and output as uint8 views copies the same bytes.
# Idempotent; exits 1 if the vLLM source no longer matches. Usage: python preparation/patch_vllm_a100.py
import pathlib
import sys

import vllm

MARK = "A100 patch (preparation/patch_vllm_a100.py)"
OLD = """            _lookup_ple_embedding_from_pinned_kernel[(flat_ids.numel(),)](
                self._uva_weight,
                flat_ids,
                output,
"""
NEW = f"""            # {MARK}: Triton has no fp8e4nv on sm80; the kernel only copies bytes.
            raw = self._uva_weight.dtype in (torch.float8_e4m3fn, torch.float8_e5m2)
            _lookup_ple_embedding_from_pinned_kernel[(flat_ids.numel(),)](
                self._uva_weight.view(torch.uint8) if raw else self._uva_weight,
                flat_ids,
                output.view(torch.uint8) if raw else output,
"""

path = pathlib.Path(vllm.__file__).parent / "models/qwen4_exp/common/ngram_embedding.py"
source = path.read_text()
if MARK in source:
    print(f"already patched: {path}")
elif OLD in source:
    path.write_text(source.replace(OLD, NEW))
    print(f"patched: {path}")
else:
    sys.exit(f"the PLE lookup in {path} changed; patch not applied")
