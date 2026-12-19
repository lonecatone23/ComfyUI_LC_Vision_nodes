"""
LC Vision Generate
-------------------
The self-healing chat-completion call shared by every LC Vision Run node
(Caption, Prompt Enhancer, and whatever else needs one later). Owns the
fix for the reused-model decode bug documented in README.md: reset() and
clearing _hybrid_cache_mgr don't fully cover every stale-state path this
installed llama-cpp-python build can hit, so on the specific
"llama_decode failed" error this node rebuilds the model from the
Loader's recorded parameters and retries exactly once, rather than
chasing every private cache by hand.
"""

from __future__ import annotations

from typing import Any

from .lc_vision_loader import LCVisionModel, build_llama, strip_thinking


def reset_model_state(llm: Any) -> None:
    if hasattr(llm, "reset"):
        try:
            llm.reset()
        except Exception as exc:
            print(f"[LC Vision] context reset skipped: {exc}")

    # older llama-cpp-python builds only rewind n_tokens in reset() and leave the KV cache full: the next prompt at
    # position 0 then fails with "llama_decode failed (code -1)" on every reused instance. Clear it here too.
    ctx = getattr(llm, "_ctx", None)
    for name, args in (("memory_clear", (True,)), ("kv_cache_clear", ())):
        fn = getattr(ctx, name, None)
        if fn is not None:
            try:
                fn(*args)
            except Exception as exc:
                print(f"[LC Vision] {name} skipped: {exc}")
            break

    cache_mgr = getattr(llm, "_hybrid_cache_mgr", None)
    if cache_mgr is not None and hasattr(cache_mgr, "clear"):
        try:
            cache_mgr.clear()
        except Exception as exc:
            print(f"[LC Vision] hybrid cache clear skipped: {exc}")


def ensure_loaded(model: LCVisionModel) -> None:
    """A model unloaded after an earlier run (keep_model_loaded off) is loaded again from the Loader's own settings."""
    if getattr(model, "llm", None) is None and getattr(model, "build_params", None) is not None:
        print(f"[LC Vision] Loading '{model.model_name}' again (it was unloaded after the last run).")
        model.llm, model.chat_handler = build_llama(model.build_params)


def _unload_now(model: LCVisionModel) -> None:
    llm = getattr(model, "llm", None)
    if llm is None:
        return
    model.llm = None
    model.chat_handler = None
    if hasattr(llm, "close"):
        try:
            llm.close()
        except Exception as exc:
            print(f"[LC Vision] unload: close() failed (non-fatal): {exc}")
    del llm
    import gc

    gc.collect()
    print(f"[LC Vision] Unloaded '{model.model_name}' (keep_model_loaded is off).")


# keep_model_loaded off: a node marks the model, and it unloads when the next node that needs the GPU starts (a sampler,
# text encode, VAE encode, ...) or when the run ends. So analyze -> enhance in one run uses one load, and the image model
# still gets the whole card.
VISION_NODES = {"LCVisionLoader", "LCVisionCaption", "LCVisionPromptEnhancer", "LCVisionMoviemaker", "LCVisionDanbooruCaption"}
GPU_INPUTS = {"MODEL", "CLIP", "VAE", "LATENT", "CONDITIONING", "CONTROL_NET", "UPSCALE_MODEL", "SAM_MODEL"}
_pending: dict[int, LCVisionModel] = {}
_hooked = False
_gpu_class: dict[str, bool] = {}


def _uses_gpu(class_type: str) -> bool:
    if class_type in _gpu_class:
        return _gpu_class[class_type]
    hit = False
    try:
        import nodes

        cls = nodes.NODE_CLASS_MAPPINGS.get(class_type)
        spec = cls.INPUT_TYPES() if cls is not None else {}
        for group in ("required", "optional"):
            for v in (spec.get(group) or {}).values():
                if isinstance(v, (tuple, list)) and v and isinstance(v[0], str) and v[0] in GPU_INPUTS:
                    hit = True
    except Exception:
        hit = False
    _gpu_class[class_type] = hit
    return hit


def _unload_pending() -> None:
    for model in list(_pending.values()):
        _unload_now(model)
    _pending.clear()


def _install_hook() -> None:
    """Follows the run without a browser attached: ComfyUI starts progress for every node before it runs (we check its
    class there) and calls task_done when the run is over."""
    global _hooked
    if _hooked:
        return
    try:
        from comfy_execution.progress import ProgressRegistry
        from execution import PromptQueue
    except Exception:
        return
    start = ProgressRegistry.start_progress
    done = PromptQueue.task_done

    def start_progress(self, node_id, *a, **kw):
        try:
            if _pending:
                node = self.dynprompt.get_node(node_id) if self.dynprompt is not None else None
                cls = node.get("class_type") if node else None
                if cls and cls not in VISION_NODES and _uses_gpu(cls):
                    _unload_pending()  # before the next GPU node loads its model
        except Exception as exc:
            print(f"[LC Vision] keep_model_loaded hook: {exc}")
        return start(self, node_id, *a, **kw)

    def task_done(self, *a, **kw):
        try:
            _unload_pending()  # the run is over (finished, failed or stopped)
        except Exception as exc:
            print(f"[LC Vision] keep_model_loaded hook: {exc}")
        return done(self, *a, **kw)

    ProgressRegistry.start_progress = start_progress
    PromptQueue.task_done = task_done
    _hooked = True


def release(model: LCVisionModel) -> None:
    """keep_model_loaded off: mark the model to unload before the next GPU node, or at the end of the run."""
    if model is None or getattr(model, "keep_loaded", True) or getattr(model, "llm", None) is None:
        return
    _install_hook()
    if not _hooked:  # outside ComfyUI: no run to follow, unload now
        _unload_now(model)
        return
    _pending[id(model)] = model


def generate_with_recovery(model: LCVisionModel, **chat_kwargs: Any) -> dict:
    """Reset, generate, and self-heal on the one specific known-bad decode
    failure. chat_kwargs are passed straight through to
    create_chat_completion (messages, max_tokens, temperature, ...)."""
    ensure_loaded(model)
    reset_model_state(model.llm)

    def _call():
        try:
            return model.llm.create_chat_completion(**chat_kwargs)
        except RuntimeError as exc:
            if "Context Shift" in str(exc) or "increase n_ctx" in str(exc):
                n = getattr(model, "n_ctx", "?")
                raise RuntimeError(
                    f"[LC Vision] The pictures, prompt and answer don't fit in n_ctx {n}. On LC Vision Loader, raise "
                    "n_ctx (16384), or lower image_max_tokens (2048) or this node's max_tokens. Smaller pictures "
                    "also help.") from exc
            raise

    try:
        return _call()
    except RuntimeError as exc:
        if "llama_decode failed" not in str(exc):
            raise
        print(f"[LC Vision] Decode failed on a reused model instance ({exc}); rebuilding and retrying once.")
        if model.build_params is None:
            raise
        old_llm = model.llm
        new_llm, new_chat_handler = build_llama(model.build_params)
        model.llm = new_llm
        model.chat_handler = new_chat_handler
        if hasattr(old_llm, "close"):
            try:
                old_llm.close()
            except Exception as close_exc:
                print(f"[LC Vision] old instance close() failed (non-fatal): {close_exc}")
        return model.llm.create_chat_completion(**chat_kwargs)


THINK_ROOM = 1024  # extra tokens for the second try: a model that reasons first can spend the whole cap on it


def answer(model: LCVisionModel, what: str, required: bool = True, usable=None, **chat_kwargs: Any) -> tuple[str, dict]:
    """(the answer without any reasoning, the response). Nothing left (a reasoning model used up max_tokens before it
    answered) = one more try with room to finish. Still nothing = a clear error when required, so a blank prompt is never
    handed on. usable: what counts as an answer, when any text isn't enough."""
    usable = usable or (lambda t: bool(t))

    def ask(kw):
        r = generate_with_recovery(model, **kw)
        if not r or not r.get("choices"):
            return "", r or {}
        return strip_thinking(r["choices"][0].get("message", {}).get("content") or "").strip(), r

    text, response = ask(chat_kwargs)
    if usable(text):
        return text, response
    print(f"[LC Vision] {what}: no usable answer from {getattr(model, 'model_name', 'the model')}, asking once more.")
    kw = dict(chat_kwargs)
    ctx = int(getattr(model, "n_ctx", 0) or 0)
    cap = int(kw.get("max_tokens") or 512)
    used = int((response.get("usage") or {}).get("prompt_tokens") or 0)
    room = ctx - used - 8 if ctx and used else cap + THINK_ROOM  # the prompt and the answer share n_ctx
    kw["max_tokens"] = max(cap, min(cap + THINK_ROOM, room))
    if kw.get("seed") is not None:
        kw["seed"] = int(kw["seed"]) + 1
    second, response_2 = ask(kw)
    if usable(second) or (second and not text):
        text, response = second, response_2
    if not text and required:
        raise RuntimeError(f"[LC Vision] {what} got no answer from {getattr(model, 'model_name', 'the model')} in two tries. "
                           "Raise max_tokens, or pick another model on LC Vision Loader (Qwen3-VL answers without reasoning first).")
    return text, response


# ---- token budget: a capped answer should end on a whole sentence, not mid-word ----
import re as _re

_SENT_END = _re.compile(r"[.!?…](?:[\"')\]]*)(?=\s|$)")


def budget_line(max_tokens: int) -> str:
    """One line for the system prompt so the model plans its answer to fit under max_tokens.
    English runs about 0.75 words per token; 0.55 leaves room for punctuation and formatting."""
    words = max(8, int(max_tokens * 0.55))
    return f" Keep the whole answer under {words} words and finish on a complete sentence."


def trim_to_sentence(text: str, response: dict) -> str:
    """If generation stopped at the token cap, cut back to the last complete sentence."""
    try:
        hit_cap = response["choices"][0].get("finish_reason") == "length"
    except (KeyError, IndexError, TypeError, AttributeError):
        hit_cap = False
    text = (text or "").rstrip()
    if not hit_cap or not text or _re.search(r"[.!?…][\"')\]]*$", text):
        return text
    ends = list(_SENT_END.finditer(text))
    if ends:  # a shorter answer beats one that stops mid-thought
        return text[: ends[-1].end()].rstrip()
    # no usable sentence end: drop the cut-off word and close the sentence
    cut = text.rsplit(" ", 1)[0].rstrip(",;:-–— ")
    return cut + "."
