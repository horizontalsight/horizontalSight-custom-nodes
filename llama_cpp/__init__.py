import importlib.util
import os

# llama-cpp-python 0.4.x 把 CUDA 后端拆成独立的 ggml-cuda.dll，
# 只有 GGML_BACKEND_PATH 指向该 dll 时才会被加载；否则会静默退回 CPU。
if not os.environ.get("GGML_BACKEND_PATH"):
    _spec = importlib.util.find_spec("llama_cpp")
    if _spec and _spec.origin:
        _cuda_dll = os.path.join(os.path.dirname(_spec.origin), "lib", "ggml-cuda.dll")
        if os.path.isfile(_cuda_dll):
            os.environ["GGML_BACKEND_PATH"] = _cuda_dll

from .nodes import NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
