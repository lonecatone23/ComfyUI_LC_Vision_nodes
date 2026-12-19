"""
LC Vision Loader
----------------
Loads a Qwen-VL GGUF model + its mmproj vision projector once and hands a
persistent handle downstream to LC Vision Caption. Kept separate from the
Run/Caption node on purpose: ComfyUI's own node-caching skips re-running a
node at all when its inputs haven't changed (the same reason a checkpoint
loader doesn't reload on every queue), so the model stays resident across
repeated captions without this node needing any of its own signature-cache
bookkeeping.

The GGUF header parser below is an original implementation against the
public GGUF format spec (https://github.com/ggml-org/ggml/blob/master/docs/gguf.md),
not ported from any GPL-licensed node -- see README.md for why that matters
here.
"""

from __future__ import annotations

import os
import re
import struct
import sys
from dataclasses import dataclass, field
from typing import Any, Optional

import folder_paths

LLM_FOLDER_KEY = "LLM"
# module name -> pip name, for llama-cpp-python's own dependencies (install.py adds these with the wheel)
_PIP_NAMES = {"typing_extensions": "typing-extensions", "jinja2": "jinja2", "diskcache": "diskcache", "numpy": "numpy"}


def llama_missing_hint(exc: BaseException) -> str:
    """When llama_cpp fails because one of ITS dependencies is missing, the exact command that fixes it
    (for ComfyUI's own Python). Empty for any other failure. Never installs anything."""
    name = getattr(exc, "name", None) if isinstance(exc, ModuleNotFoundError) else None
    if not name or name.split(".")[0] == "llama_cpp":
        return ""
    top = name.split(".")[0]
    pkg = _PIP_NAMES.get(top, top)
    return f"Missing '{pkg}'. Run: \"{sys.executable}\" -m pip install {pkg}  then restart ComfyUI."


_CUDA12_LIBS = ("libcudart.so.12", "libcublasLt.so.12", "libcublas.so.12", "libnccl.so.2")
_cuda_plugin_state: Optional[str] = None


def linux_cuda_plugin() -> str:
    """Linux only, before llama_cpp is imported. The fork's Linux wheels keep CUDA in a plugin
    (lib/libggml-cuda.so) that needs CUDA 12 libraries; when the system can't find them llama.cpp skips
    the plugin without a word and runs on CPU. Load them from the venv's nvidia pip packages (the ones
    a cu12 torch ships) so the plugin finds them. Returns '' when the plugin loads (or there's nothing to
    do), else the reason. Runs once."""
    global _cuda_plugin_state
    if _cuda_plugin_state is not None:
        return _cuda_plugin_state
    _cuda_plugin_state = ""
    if not sys.platform.startswith("linux"):
        return ""
    import ctypes
    import glob
    import importlib.util
    import site

    try:
        spec = importlib.util.find_spec("llama_cpp")
    except Exception:
        return ""
    if not spec or not spec.origin:
        return ""
    lib = os.path.join(os.path.dirname(spec.origin), "lib")
    plugin = os.path.join(lib, "libggml-cuda.so")
    if not os.path.exists(plugin):
        return ""  # CUDA linked in (a source build) or no CUDA at all: nothing to load

    def _try() -> str:
        try:
            # the plain name first: it is the file llama-cpp-python opens. pip installs .so and .so.0 as two
            # separate files, and loading both maps two ggml copies, so the plugin registers with the wrong one (#6)
            for base in ("libggml-base.so", "libggml-base.so.0"):
                if os.path.exists(os.path.join(lib, base)):
                    ctypes.CDLL(os.path.join(lib, base), mode=ctypes.RTLD_GLOBAL)
                    break
            ctypes.CDLL(plugin, mode=ctypes.RTLD_GLOBAL)
            return ""
        except OSError as exc:
            return str(exc)

    err = _try()
    if err:
        dirs = [p for p in sys.path if p.endswith(("site-packages", "dist-packages"))]
        try:
            dirs += site.getsitepackages()
        except Exception:
            pass
        for name in _CUDA12_LIBS:
            for d in dict.fromkeys(dirs):
                hits = glob.glob(os.path.join(d, "nvidia", "*", "lib", name))
                if hits:
                    try:
                        ctypes.CDLL(hits[0], mode=ctypes.RTLD_GLOBAL)
                    except OSError:
                        pass
                    break
        err = _try()
    if err:
        _cuda_plugin_state = (
            f"llama-cpp's CUDA plugin cannot load ({err}), so LC Vision runs on CPU. Install the CUDA 12 runtime "
            "libraries, or build llama-cpp-python against your own CUDA:  "
            f"CMAKE_ARGS=\"-DGGML_CUDA=on\" \"{sys.executable}\" -m pip install "
            "\"llama-cpp-python @ git+https://github.com/JamePeng/llama-cpp-python.git\""
        )
        print(f"[LC Vision] {_cuda_plugin_state}")
    return _cuda_plugin_state


def _llama_lib_dir() -> Optional[str]:
    """llama_cpp's own lib folder (its ggml / llama libraries and backend plugins), found without importing it."""
    import importlib.util

    try:
        spec = importlib.util.find_spec("llama_cpp")
    except Exception:
        return None
    if not spec or not spec.origin:
        return None
    return os.path.join(os.path.dirname(spec.origin), "lib")


_ggml_preloaded: list = []


def preload_own_ggml() -> None:
    """At ComfyUI startup: load llama_cpp's own ggml-base and ggml libraries by full path before anything else can
    bring its own copy. Windows hands an already-loaded DLL to anything that asks for that name, and Linux matches
    by soname (libggml.so.0), so when another pack's ggml, or a system package's (/usr/lib/libggml.so.0 from
    pacman / apt), gets in first, the fork's backend plugins bind to it, all fail, and every model load ends with
    "backend registry count: 0". Set LC_VISION_NO_GGML_PRELOAD=1 to skip this."""
    if sys.platform not in ("win32", "linux") or os.environ.get("LC_VISION_NO_GGML_PRELOAD") or "llama_cpp" in sys.modules:
        return
    lib = _llama_lib_dir()
    if not lib or not os.path.isdir(lib):
        return
    import ctypes

    if sys.platform == "win32":
        for name in ("ggml-base.dll", "ggml.dll"):
            path = os.path.join(lib, name)
            if not os.path.exists(path):
                return
            try:
                ctypes.CDLL(path)
                _ggml_preloaded.append(name)
            except OSError:
                return
        return
    import glob

    for stem in ("libggml-base.so", "libggml.so"):
        # the plain name first: it is the exact file llama-cpp-python opens. pip can't install symlinks, so .so, .so.0
        # and .so.0.x.y are separate files; preloading .so.0 mapped a second ggml with its own empty backend registry
        # (#6). The plain file's soname is still libggml-base.so.0, so the plugins' NEEDED entry finds this copy.
        hits = sorted(glob.glob(os.path.join(lib, stem + "*")), key=lambda p: (not p.endswith(stem), len(p)))
        if not hits:
            return
        try:
            ctypes.CDLL(hits[0], mode=ctypes.RTLD_GLOBAL)
            _ggml_preloaded.append(os.path.basename(hits[0]))
        except OSError:
            return


def _loaded_ggml_libs() -> list:
    """Full paths of every ggml / llama library loaded in this process."""
    names = ("ggml", "llama", "libggml", "libllama")
    paths = []
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
            psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD)]
            mods, need = (wintypes.HMODULE * 4096)(), wintypes.DWORD()
            if psapi.EnumProcessModules(k32.GetCurrentProcess(), mods, ctypes.sizeof(mods), ctypes.byref(need)):
                for h in mods[:min(need.value // ctypes.sizeof(wintypes.HMODULE), 4096)]:
                    buf = ctypes.create_unicode_buffer(1024)
                    if k32.GetModuleFileNameW(h, buf, 1024):
                        paths.append(buf.value)
        elif os.path.exists("/proc/self/maps"):
            with open("/proc/self/maps", encoding="utf-8", errors="replace") as f:
                paths = list(dict.fromkeys(line.split(None, 5)[-1].strip() for line in f if "/" in line))
    except Exception:
        return []
    return [p for p in paths if os.path.basename(p).lower().startswith(names)]


def llama_load_hint(exc: BaseException) -> str:
    """When a model fails because llama.cpp has no backends at all (count 0), why, and which other pack's ggml is in
    the way. Empty for any other failure. (The count is 0 until the first Llama() loads the plugins, so it only means
    something together with llama's own "Failed to load model".)"""
    if "Failed to load model" not in str(exc) and "no backends" not in str(exc):
        return ""
    try:
        from llama_cpp._ggml import ggml_backend_reg_count

        if int(ggml_backend_reg_count()) != 0:
            return ""
    except Exception:
        if "no backends" not in str(exc):
            return ""
    lib = _llama_lib_dir() or "llama_cpp/lib"
    own = os.path.normcase(os.path.abspath(lib))
    foreign = [p for p in _loaded_ggml_libs() if os.path.normcase(os.path.dirname(os.path.abspath(p))) != own]
    msg = (f"[LC Vision] llama.cpp has no backends loaded (registry count 0), so no model can load: its CPU and CUDA "
           f"plugins in {lib} all failed to load.")
    if foreign:
        msg += ("\nAnother copy of ggml / llama.cpp is already loaded in this ComfyUI (another custom node pack, or a "
                "system package), and the plugins bound to it instead:\n  " + "\n  ".join(foreign))
        if sys.platform == "win32":
            msg += ("\nDisable the pack that owns that folder (or ask its author to use the shared llama-cpp-python), "
                    "then restart ComfyUI.")
        else:
            msg += (f"\nIf it is a system package (/usr/lib), start ComfyUI with LD_LIBRARY_PATH=\"{lib}\" in front, or "
                    "remove the system ggml / llama.cpp package. If it is another pack, disable it. Then restart ComfyUI.")
    else:
        fix = ("install the latest Microsoft Visual C++ Redistributable (x64), or run this pack's install.py again"
               if sys.platform == "win32" else "run this pack's install.py again")
        msg += f"\nNo other copy of ggml is loaded, so the plugins themselves would not load: {fix}, then restart ComfyUI."
    return msg


def new_llama(**kwargs):
    """Llama(**kwargs) with a clear error when llama.cpp has no backends."""
    from llama_cpp import Llama

    try:
        return Llama(**kwargs)
    except Exception as exc:
        hint = llama_load_hint(exc)
        if hint:
            print(hint)
            raise RuntimeError(hint) from exc
        raise


preload_own_ggml()


NODE_ID = "LCVisionLoader"
NODE_DISPLAY_NAME = "LC Vision Loader 🔬"
MODEL_TYPE = "LC_VISION_MODEL"


def _register_llm_folder() -> None:
    """Defensively register the 'LLM' folder_paths key pointing at
    models/LLM. Other packs (ComfyUI-QwenVL-Mod among them) may already
    have registered it -- don't assume load order, and don't overwrite an
    existing registration (respects the user's extra_model_paths.yaml)."""
    if LLM_FOLDER_KEY in folder_paths.folder_names_and_paths:
        return
    base = os.path.join(folder_paths.models_dir, "LLM")
    # ComfyUI wants (list of paths, set of extensions). The paths must be a LIST: get_folder_paths() slices it, so a
    # set there made ComfyUI's model list answer 500 for "LLM" and the frontend show a JSON parse error.
    folder_paths.folder_names_and_paths[LLM_FOLDER_KEY] = ([base], {".gguf"})


_register_llm_folder()


# ---------------------------------------------------------------------------
# GGUF header reading -- just enough to pull general.architecture without
# loading the model. See the GGUF spec for the value-type table this mirrors.
# ---------------------------------------------------------------------------

_GGUF_FIXED_SIZE_BY_TYPE = {
    0: 1,   # UINT8
    1: 1,   # INT8
    2: 2,   # UINT16
    3: 2,   # INT16
    4: 4,   # UINT32
    5: 4,   # INT32
    6: 4,   # FLOAT32
    7: 1,   # BOOL
    10: 8,  # UINT64
    11: 8,  # INT64
    12: 8,  # FLOAT64
}
_GGUF_TYPE_STRING = 8
_GGUF_TYPE_ARRAY = 9


def _gguf_read_string(f) -> str:
    (length,) = struct.unpack("<Q", f.read(8))
    return f.read(length).decode("utf-8", errors="replace")


def _gguf_skip_value(f, value_type: int) -> None:
    if value_type == _GGUF_TYPE_STRING:
        _gguf_read_string(f)
    elif value_type == _GGUF_TYPE_ARRAY:
        (elem_type,) = struct.unpack("<I", f.read(4))
        (count,) = struct.unpack("<Q", f.read(8))
        for _ in range(count):
            _gguf_skip_value(f, elem_type)
    elif value_type in _GGUF_FIXED_SIZE_BY_TYPE:
        f.seek(_GGUF_FIXED_SIZE_BY_TYPE[value_type], os.SEEK_CUR)
    else:
        raise ValueError(f"unrecognized GGUF value type {value_type}")


def gguf_architecture(path: str) -> Optional[str]:
    """Return the general.architecture metadata string (e.g. 'qwen3vl'),
    or None if the file isn't a readable GGUF / the key is missing."""
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            (version,) = struct.unpack("<I", f.read(4))
            if version not in (2, 3):
                return None
            f.read(8)  # tensor_count, unused here
            (kv_count,) = struct.unpack("<Q", f.read(8))
            for _ in range(kv_count):
                key = _gguf_read_string(f)
                (value_type,) = struct.unpack("<I", f.read(4))
                if key == "general.architecture" and value_type == _GGUF_TYPE_STRING:
                    return _gguf_read_string(f)
                _gguf_skip_value(f, value_type)
    except Exception:
        return None
    return None


def gguf_width(path: str) -> Optional[int]:
    """The size a vision projector must match: the model's <arch>.embedding_length, or an mmproj's
    clip.vision.projection_dim (Qwen3-VL 4B = 2560, 8B = 4096). None if unreadable."""
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            (version,) = struct.unpack("<I", f.read(4))
            if version not in (2, 3):
                return None
            f.read(8)
            (kv_count,) = struct.unpack("<Q", f.read(8))
            arch = None
            for _ in range(kv_count):
                key = _gguf_read_string(f)
                (value_type,) = struct.unpack("<I", f.read(4))
                if key == "general.architecture" and value_type == _GGUF_TYPE_STRING:
                    arch = _gguf_read_string(f)
                    continue
                if (key == "clip.vision.projection_dim" or (arch and key == f"{arch}.embedding_length")) and value_type in (4, 5):
                    return struct.unpack("<I" if value_type == 4 else "<i", f.read(4))[0]
                _gguf_skip_value(f, value_type)
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Model discovery -- pairs each non-mmproj .gguf with an mmproj sibling in
# the same directory. Only vision-capable pairs are listed: this loader's
# whole purpose is vision inference, and a bare text-only GGUF here would
# just be a dead end.
# ---------------------------------------------------------------------------

def _matching_mmproj(root: str, model_file: str, mmproj_files: list[str]) -> str:
    """The mmproj that fits the model's size, and of those the one sharing the longest filename start with it."""
    m = model_file.lower()
    if len(mmproj_files) > 1:
        want = gguf_width(os.path.join(root, model_file))
        fits = [f for f in mmproj_files if want and gguf_width(os.path.join(root, f)) == want]
        mmproj_files = fits or mmproj_files

    def shared(f: str) -> int:
        n = 0
        for a, b in zip(m, f.lower()):
            if a != b:
                break
            n += 1
        return n

    return max(sorted(mmproj_files), key=shared)


def _discover_vision_models() -> dict[str, tuple[str, str]]:
    """Return {display_name: (model_path, mmproj_path)}."""
    found: dict[str, tuple[str, str]] = {}
    try:
        base_dirs = list(folder_paths.get_folder_paths(LLM_FOLDER_KEY))
    except Exception:
        base_dirs = [os.path.join(folder_paths.models_dir, "LLM")]

    for base_dir in base_dirs:
        if not os.path.isdir(base_dir):
            continue
        for root, _dirs, files in os.walk(base_dir):
            gguf_files = [f for f in files if f.lower().endswith(".gguf")]
            mmproj_files = [f for f in gguf_files if "mmproj" in f.lower()]
            model_files = [f for f in gguf_files if "mmproj" not in f.lower()]
            if not mmproj_files or not model_files:
                continue
            # Several models can share a folder (every auto-download lands in the LLM root), and a projector
            # only fits its own model size (4B and 8B differ), so each model gets the mmproj whose filename
            # matches its own the furthest.
            for model_file in model_files:
                mmproj_path = os.path.join(root, _matching_mmproj(root, model_file, mmproj_files))
                display = model_file[:-5] if model_file.lower().endswith(".gguf") else model_file
                # first LLM folder wins (ComfyUI / extra_model_paths.yaml order), like _models_without_mmproj()
                found.setdefault(display, (os.path.join(root, model_file), mmproj_path))

    return found


# ---------------------------------------------------------------------------
# Curated auto-download list -- deliberately small and hand-picked, unlike
# upstream's long catalog of options that don't all actually work with this
# vision backend. Both sizes matter here (4B for video/Moviemaker workloads
# where memory headroom for multi-frame batches counts most, 8B for
# image/Caption fidelity), and both a quantized and full-precision (f16)
# option per size so this serves low-VRAM/new users and well-equipped/cloud
# users alike without forcing anyone into a multi-GB download they didn't
# ask for. mmproj always downloads at f16 -- it's small relative to the main
# model either way, and vision quality benefits more from mmproj precision
# than the LLM weights do. Real repos/filenames confirmed directly against
# HuggingFace, including the exact repo the pack's own test model came from.
# ---------------------------------------------------------------------------

DOWNLOAD_LABEL_PREFIX = "⬇ Download: "

CURATED_DOWNLOADS: dict[str, dict[str, str]] = {
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3-VL-4B-abliterated (Q4_K_M, ~3.3GB total)": {
        "repo_id": "mradermacher/Qwen3-VL-4B-Instruct-c_abliterated-v2-GGUF",
        "model_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.Q4_K_M.gguf",
        "mmproj_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3-VL-4B-abliterated (Q8_0, ~5.1GB total)": {
        "repo_id": "mradermacher/Qwen3-VL-4B-Instruct-c_abliterated-v2-GGUF",
        "model_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.Q8_0.gguf",
        "mmproj_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3-VL-4B-abliterated (f16, ~8.9GB total)": {
        "repo_id": "mradermacher/Qwen3-VL-4B-Instruct-c_abliterated-v2-GGUF",
        "model_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.f16.gguf",
        "mmproj_file": "Qwen3-VL-4B-Instruct-c_abliterated-v2.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3-VL-8B-abliterated (Q8_0, ~9.9GB total)": {
        "repo_id": "prithivMLmods/Qwen3-VL-8B-Instruct-abliterated-v2-GGUF",
        "model_file": "Qwen3-VL-8B-Instruct-abliterated-v2.Q8_0.gguf",
        "mmproj_file": "Qwen3-VL-8B-Instruct-abliterated-v2.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3-VL-8B-abliterated (f16, ~17.6GB total)": {
        "repo_id": "prithivMLmods/Qwen3-VL-8B-Instruct-abliterated-v2-GGUF",
        "model_file": "Qwen3-VL-8B-Instruct-abliterated-v2.f16.gguf",
        "mmproj_file": "Qwen3-VL-8B-Instruct-abliterated-v2.mmproj-f16.gguf",
    },
    # Qwen3.5: newer, sees images natively (same projector type as Qwen3-VL), 4B and 9B
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3.5-4B-abliterated (Q8_0, ~5.2GB total)": {
        "repo_id": "mradermacher/Huihui-Qwen3.5-4B-abliterated-GGUF",
        "model_file": "Huihui-Qwen3.5-4B-abliterated.Q8_0.gguf",
        "mmproj_file": "Huihui-Qwen3.5-4B-abliterated.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3.5-9B-abliterated (Q4_K_M, ~6.6GB total)": {
        "repo_id": "mradermacher/Huihui-Qwen3.5-9B-abliterated-GGUF",
        "model_file": "Huihui-Qwen3.5-9B-abliterated.Q4_K_M.gguf",
        "mmproj_file": "Huihui-Qwen3.5-9B-abliterated.mmproj-f16.gguf",
    },
    f"{DOWNLOAD_LABEL_PREFIX}Qwen3.5-9B-abliterated (Q8_0, ~10.5GB total)": {
        "repo_id": "mradermacher/Huihui-Qwen3.5-9B-abliterated-GGUF",
        "model_file": "Huihui-Qwen3.5-9B-abliterated.Q8_0.gguf",
        "mmproj_file": "Huihui-Qwen3.5-9B-abliterated.mmproj-f16.gguf",
    },
}


def _curated_for_name(model_name: str):
    """The curated (label, entry) whose model file is this plain name ('...Q4_K_M' or '...Q4_K_M.gguf'), else None.
    A workflow saved with the file name of a model on the download list then downloads what is missing."""
    name = model_name if model_name.lower().endswith(".gguf") else model_name + ".gguf"
    for label, entry in CURATED_DOWNLOADS.items():
        if entry["model_file"] == name:
            return label, entry
    return None


def _models_without_mmproj() -> dict[str, str]:
    """{display_name: model_path} for model .gguf files whose folder has no mmproj .gguf (the Loader can't list
    them: a vision model needs its projector next to it)."""
    out: dict[str, str] = {}
    try:
        base_dirs = list(folder_paths.get_folder_paths(LLM_FOLDER_KEY))
    except Exception:
        base_dirs = [os.path.join(folder_paths.models_dir, "LLM")]
    for base_dir in base_dirs:
        if not os.path.isdir(base_dir):
            continue
        for root, _dirs, files in os.walk(base_dir):
            ggufs = [f for f in files if f.lower().endswith(".gguf")]
            if any("mmproj" in f.lower() for f in ggufs):
                continue
            for f in ggufs:
                out.setdefault(f[:-5], os.path.join(root, f))
    return out


def _missing_mmproj_message(model_name: str, model_path: str) -> str:
    return (f"LC Vision found '{os.path.basename(model_path)}' but no mmproj (its vision projector) next to it, in "
            f"{os.path.dirname(model_path)}. A vision model needs both files in the same folder: get the mmproj .gguf "
            "from the same download page (its name has 'mmproj' in it) and put it there, or pick a ⬇ Download entry.")


def _download_label(key: str) -> tuple[str, str]:
    """'Qwen3-VL-8B-abliterated (Q8_0, ~9.9GB total)' -> ('Qwen3-VL-8B-abliterated (Q8_0)', '~9.9GB total')."""
    name = key[len(DOWNLOAD_LABEL_PREFIX):] if key.startswith(DOWNLOAD_LABEL_PREFIX) else key
    m = re.match(r"^(.*) \((.*), (~[^)]*)\)$", name)
    if m:
        return f"{m.group(1)} ({m.group(2)})", m.group(3)
    return name, ""


_THINK_BLOCK = re.compile(r"(?is)<think>.*?</think>")


def strip_thinking(text: str) -> str:
    """The answer without the model's reasoning. Qwen3 writes <think>...</think>; Qwen3.5's template opens the
    block inside the prompt, so its reply can be 'reasoning </think> answer' with no opening tag. An unclosed
    <think> means the answer never came (cut off mid-thought): nothing usable is left."""
    text = _THINK_BLOCK.sub("", text or "")
    if "<channel|>" in text:  # Gemma 4: reasoning, then <channel|>, then the answer
        text = text.rsplit("<channel|>", 1)[1]
    text = re.sub(r"(?s)<\|channel>.*?(<channel\|>|$)", "", text)
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    if re.search(r"(?i)<think>", text):
        text = re.split(r"(?i)<think>", text, maxsplit=1)[0]
    return re.sub(r"^\s*/no_think\b", "", text).strip()


def _curated_target_dir() -> str:
    """Where auto-downloads land -- the first path registered under the
    'LLM' folder key, same root _discover_vision_models() already walks, so
    a downloaded pair is found normally on the next dropdown refresh with no
    change to the discovery logic itself."""
    try:
        base_dirs = list(folder_paths.get_folder_paths(LLM_FOLDER_KEY))
    except Exception:
        base_dirs = []
    base_dir = base_dirs[0] if base_dirs else os.path.join(folder_paths.models_dir, "LLM")
    os.makedirs(base_dir, exist_ok=True)
    return base_dir


# every curated download is pinned to one commit of its repo and checked against the file's sha256 afterwards
PINNED: dict[str, tuple[str, dict[str, str]]] = {
    "mradermacher/Qwen3-VL-4B-Instruct-c_abliterated-v2-GGUF": ("659915fa666b816ece4e18128103dd013322be53", {
        "Qwen3-VL-4B-Instruct-c_abliterated-v2.Q4_K_M.gguf": "ff9f3187189cb8ce385785c84da8843aa6cd1b3b308bc330716166354dc8f990",
        "Qwen3-VL-4B-Instruct-c_abliterated-v2.Q8_0.gguf": "68928bf53036bdd6b335fadcbe83e320fadbace1010466ca295475fb6cb8d992",
        "Qwen3-VL-4B-Instruct-c_abliterated-v2.f16.gguf": "01e12fe9358176c2d0096d778c35f035fc615fbd8c284851f3148d77a3c9d39c",
        "Qwen3-VL-4B-Instruct-c_abliterated-v2.mmproj-f16.gguf": "11ac51033acba21b650cb9724f27180a4d2abbca2784fba563e8b80f4c64ba0c",
    }),
    "prithivMLmods/Qwen3-VL-8B-Instruct-abliterated-v2-GGUF": ("cc4130ded656c7e6300d617bb107eed4dedac152", {
        "Qwen3-VL-8B-Instruct-abliterated-v2.Q8_0.gguf": "9c381dacf22fe012decb14461585500e017c45b3a046943336c7923b48822a7c",
        "Qwen3-VL-8B-Instruct-abliterated-v2.f16.gguf": "b13f3ccc42af69d3c373cfbc3c5fa26044d3c03399e9073a30d8bef82536b634",
        "Qwen3-VL-8B-Instruct-abliterated-v2.mmproj-f16.gguf": "e360d32141265b9956edaed10d0011e02b31a7d847063beac4863a3aaf438b6d",
    }),
    "mradermacher/Huihui-Qwen3.5-4B-abliterated-GGUF": ("9d3aebb998fcf084086a3d1c60c31035fcfbf8e1", {
        "Huihui-Qwen3.5-4B-abliterated.Q8_0.gguf": "1e78f9b48c8b69242fa45bbbbeb439ed818a71381a6362130d62a38561c3756d",
        "Huihui-Qwen3.5-4B-abliterated.mmproj-f16.gguf": "f14643c11f1e8244c59bca670e2a4c843be4234aa6bb88d0647dae7297798686",
    }),
    "mradermacher/Huihui-Qwen3.5-9B-abliterated-GGUF": ("419ca34f424adbd9276c09e0271cb6b718e8da1d", {
        "Huihui-Qwen3.5-9B-abliterated.Q4_K_M.gguf": "ea1858ef4dc4b648b8dbb44612962a0333e945060dd0545ac0f28d7c4416e4b3",
        "Huihui-Qwen3.5-9B-abliterated.Q8_0.gguf": "9df7ce00f4df74344dd788ade97c412ef9850e58b44ff337e56fbf07be24a97f",
        "Huihui-Qwen3.5-9B-abliterated.mmproj-f16.gguf": "56f07ff42fc9ab24fc06a93dce5a48fb2dbe08bff1a1c6e519d50af450820148",
    }),
}


def _ensure_downloaded(repo_id: str, filename: str, target_dir: str, label: str = "", size_hint: str = "",
                       cancel: bool = False, announce: bool = False) -> str:
    """Return the local path for repo_id/filename under target_dir, downloading it first if not already present
    (pinned revision, sha256 checked after). Defaults suit the settings button's own thread; a queued run passes
    cancel=True so Stop cancels it (no half file left), and announce=True for the first-use toast."""
    from .lc_first_download import download, hf_url

    dest_path = os.path.join(target_dir, filename)
    if os.path.exists(dest_path):
        return dest_path

    revision, hashes = PINNED.get(repo_id, ("main", {}))
    print(f"[LC Vision] '{filename}' not found locally -- downloading from {repo_id}...")
    download(hf_url(repo_id, filename, revision), dest_path, label or filename, size_hint, cancel=cancel, announce=announce)

    if not os.path.exists(dest_path):
        raise RuntimeError(f"[LC Vision] Download of '{filename}' from {repo_id} did not produce the expected file.")
    want = hashes.get(filename)
    if want:
        import hashlib

        h = hashlib.sha256()
        with open(dest_path, "rb") as f:
            for chunk in iter(lambda: f.read(16 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != want:
            os.remove(dest_path)
            raise RuntimeError(f"[LC Vision] '{filename}' from {repo_id} doesn't match its known checksum, so it was deleted. "
                               "Try the download again.")
    print(f"[LC Vision] Finished downloading '{filename}'.")
    return dest_path


# ---------------------------------------------------------------------------
# The handle passed downstream. Carries the build parameters alongside the
# live objects -- not just for bookkeeping. LC Vision Caption needs them to
# rebuild the model in place if a generation call fails with the decode
# error this pack's README traces to stale internal state: reset() and
# clearing _hybrid_cache_mgr don't fully cover it (confirmed empirically --
# a fresh instance handles the exact same request that a reused one fails
# on), and there's no full visibility into every cache a given
# llama-cpp-python build's native mtmd context keeps between calls. Rebuild
# and retry once is the reliable answer instead of chasing every possible
# private attribute.
# ---------------------------------------------------------------------------

@dataclass
class LCVisionBuildParams:
    model_path: str
    mmproj_path: str
    device_kind: str
    n_gpu_layers: int
    n_ctx: int
    n_batch: int
    image_min_tokens: int
    image_max_tokens: int
    batch_max_tokens: int
    verbose: bool


def handler_uses_mmproj(cls) -> bool:
    """True for the JamePeng-fork chat handlers (mmproj_path + image token args).
    The original upstream llama-cpp-python also ships a Qwen25VLChatHandler, but it
    sits on the old Llava15ChatHandler(clip_model_path, verbose) and cannot take them."""
    import inspect

    for klass in cls.__mro__:
        init = klass.__dict__.get("__init__")
        if init is None:
            continue
        try:
            params = inspect.signature(init).parameters
        except (TypeError, ValueError):
            return False
        if "mmproj_path" in params:
            return True
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return False
    return False


def build_llama(params: LCVisionBuildParams) -> tuple[Any, Any]:
    """Construct a fresh (Llama, chat_handler) pair from build params.
    Shared by the Loader's initial load and Caption's rebuild-on-failure
    path, so both go through exactly one code path for this."""
    linux_cuda_plugin()
    from llama_cpp import Llama

    handler_cls = None
    try:
        from llama_cpp.llama_chat_format import Qwen3VLChatHandler as handler_cls
    except ImportError:
        try:
            from llama_cpp.llama_chat_format import Qwen25VLChatHandler as handler_cls
        except ImportError:
            pass
    if handler_cls is None:
        raise RuntimeError(
            "[LC Vision] Installed llama_cpp has neither Qwen3VLChatHandler nor "
            "Qwen25VLChatHandler -- it doesn't have vision support compiled in. "
            "Run this pack's install.py to fix it."
        )
    if not handler_uses_mmproj(handler_cls):
        import llama_cpp

        raise RuntimeError(
            f"[LC Vision] Your llama_cpp ({getattr(llama_cpp, '__version__', '?')}) is the original "
            "llama-cpp-python build. It has an older Qwen-VL handler that cannot load Qwen3-VL models. "
            "LC Vision needs the JamePeng/llama-cpp-python fork: update this pack in ComfyUI-Manager "
            "(or run its install.py with ComfyUI's python) and restart ComfyUI. The installer replaces it for you."
        )

    mw, pw = gguf_width(params.model_path), gguf_width(params.mmproj_path)
    if mw and pw and mw != pw:
        raise ValueError(
            "[LC Vision] This vision projector does not fit this model.\n"
            f"  model:  {os.path.basename(params.model_path)} (size {mw})\n"
            f"  mmproj: {os.path.basename(params.mmproj_path)} (made for size {pw})\n"
            "A projector only fits its own model size (Qwen3-VL 4B = 2560, 8B = 4096, Qwen3.5 9B = 4096). Put the mmproj from the same "
            "download next to the model; keeping each model in its own folder under models/LLM makes the pairing certain."
        )
    handler_kw = {}
    arch = (gguf_architecture(params.model_path) or "").lower()
    if arch.startswith("gemma4"):  # Gemma 4 (E2B / E4B / 12B): its own chat format, thinking off for captions
        try:
            from llama_cpp.llama_chat_format import Gemma4ChatHandler as handler_cls
            handler_kw["enable_thinking"] = False
        except ImportError:
            raise RuntimeError("[LC Vision] This llama_cpp has no Gemma 4 support. Update the pack (install.py) and restart ComfyUI.")
    elif arch.startswith("qwen35"):  # Qwen3.5: its own chat format, reasoning off (with Qwen3-VL's it can reason past any cap)
        try:
            from llama_cpp.llama_chat_format import Qwen35ChatHandler as handler_cls
            handler_kw["enable_thinking"] = False
        except ImportError:
            pass  # an older llama_cpp: the Qwen3-VL format, as before
    # Gemma 4 sees an image as at most 280 tokens (its own budgets: 70 / 140 / 280); asking for more fails to load
    cap = 280 if arch.startswith("gemma4") else None
    min_tok = min(params.image_min_tokens, cap) if cap else params.image_min_tokens
    max_tok = params.image_max_tokens
    if cap and (max_tok < 0 or max_tok > cap):
        max_tok = cap
    if max_tok < 0:  # auto: a picture may fill at most half the context, the rest is for the prompt and the answer.
        # Qwen-VL's own limit lets a big picture take thousands of tokens, and Qwen3-VL can't make room once the
        # context is full (newer llama_cpp builds stop with "Context Shift is explicitly disabled").
        max_tok = max(256, int(params.n_ctx) // 2)
    if min_tok > 0 and min_tok > max_tok:
        min_tok = max_tok
    chat_handler = handler_cls(
        **handler_kw,
        mmproj_path=params.mmproj_path,
        image_min_tokens=min_tok,
        image_max_tokens=max_tok,
        batch_max_tokens=params.batch_max_tokens,
        verbose=params.verbose,
    )

    # flash attention on and the conversation cache at 8 bits: about 0.5 GB less VRAM for the same captions
    # (measured on an 8 GB RTX 5060 Laptop, 2026-10-12). Builds without those options get the plain load.
    import inspect

    extra = {}
    sig = inspect.signature(Llama.__init__).parameters
    if "flash_attn_type" in sig:
        extra["flash_attn_type"] = 1
    elif "flash_attn" in sig:
        extra["flash_attn"] = True
    if "type_k" in sig and "type_v" in sig:
        extra["type_k"] = extra["type_v"] = 8  # GGML_TYPE_Q8_0
    llm = new_llama(
        model_path=params.model_path,
        chat_handler=chat_handler,
        n_ctx=params.n_ctx,
        n_gpu_layers=params.n_gpu_layers,
        n_batch=params.n_batch,
        n_ubatch=params.n_batch,
        swa_full=True,
        verbose=params.verbose,
        **extra,
    )
    if params.device_kind != "cpu" and params.n_gpu_layers != 0 and gpu_offload() is False:
        _say_cpu()
    return llm, chat_handler


def gpu_offload():
    """True / False: can this llama_cpp use a graphics card here. None when it can't be asked (an older build)."""
    try:
        import llama_cpp

        return bool(llama_cpp.llama_supports_gpu_offload())
    except Exception:
        return None


_said_cpu = False


def _say_cpu():
    """llama.cpp drops to the CPU without a word when its GPU part can't load."""
    global _said_cpu
    print("[LC Vision] ⚠️ Running on the CPU, much slower: this llama_cpp can't use your graphics card. Run this pack's "
          "install.py with ComfyUI's python, then restart ComfyUI.")
    if _said_cpu:
        return
    _said_cpu = True
    try:
        from server import PromptServer

        PromptServer.instance.send_sync("lc.notice", {"detail": "LC Vision is running on the CPU, much slower: llama_cpp can't use "
                                                                "your graphics card. Run the pack's install.py, then restart ComfyUI."})
    except Exception:
        pass  # no browser connected: the console line still says it


@dataclass
class LCVisionModel:
    llm: Any
    chat_handler: Any
    model_name: str
    architecture: Optional[str]
    is_qwen3_family: bool
    n_ctx: int
    build_params: "LCVisionBuildParams" = field(default=None)
    keep_loaded: bool = True


N_CTX_CHOICES = ["4096", "8192", "16384", "32768"]


class LCVisionLoader:
    @classmethod
    def INPUT_TYPES(cls):
        models = _discover_vision_models()
        model_keys = sorted(models.keys())
        already_have = {os.path.basename(p[0]) for p in models.values()}
        model_keys += [
            label for label, entry in CURATED_DOWNLOADS.items()
            if entry["model_file"] not in already_have
        ]
        if not model_keys:
            model_keys = ["(no vision GGUF models found in models/LLM/GGUF)"]
        return {
            "required": {
                "model_name": (
                    model_keys,
                    {
                        "tooltip": (
                            "Vision-capable GGUF models found under models/LLM/GGUF (or any "
                            "path registered under the 'LLM' folder key) -- only files with an "
                            "mmproj sibling in the same folder are listed. Entries prefixed "
                            "'Download:' aren't on disk yet -- selecting one downloads it (and "
                            "its mmproj) on first use, matching upstream QwenVL-Mod's own "
                            "auto-download behavior."
                        ),
                    },
                ),
                "device": (
                    ["auto", "cuda", "cpu"],
                    {
                        "default": "auto",
                        "tooltip": (
                            "auto prefers CUDA when available. Any option works from the same "
                            "install -- CPU inference doesn't need a separate CPU-only build."
                        ),
                    },
                ),
                "n_gpu_layers": (
                    "INT",
                    {
                        "default": -1,
                        "min": -1,
                        "max": 999,
                        "tooltip": "-1 offloads every layer to GPU. 0 forces CPU-only. Any other value offloads that many layers, leaving the rest on CPU RAM.",
                    },
                ),
                "n_ctx": (
                    N_CTX_CHOICES,
                    {
                        "default": "8192",
                        "tooltip": "How much the model can read and write in one go (the context window, in tokens). It is "
                                   "reserved in VRAM up front, whether used or not: 4096 = about 0.6 GB, 8192 = 1.1 GB, "
                                   "16384 = 2.3 GB, 32768 = 4.5 GB.\n"
                                   "4096: one image and a short prompt (LC Vision Danbooru Caption).\n"
                                   "8192: Caption, Prompt Enhancer, a few reference images. The default.\n"
                                   "16384 / 32768: Moviemaker with several references or video frames and long answers.",
                    },
                ),
                "n_batch": (
                    "INT",
                    {
                        "default": 2048,
                        "min": 64,
                        "max": 32768,
                        "step": 64,
                        "tooltip": (
                            "Per-decode-call token capacity. Also sets n_ubatch to the same "
                            "value -- llama-cpp-python defaults n_ubatch to 512 independently "
                            "of n_batch (n_ubatch = min(n_batch, n_ubatch) internally), so "
                            "raising n_batch alone silently does nothing unless n_ubatch tracks "
                            "it. Raise this if a large or multi-reference input overflows it. 1024 saves about "
                            "0.6 GB of VRAM on 8 GB cards and is fine for a caption of one or two images."
                        ),
                    },
                ),
            },
            "optional": {
                "image_min_tokens": (
                    "INT",
                    {"default": 1024, "min": -1, "max": 16384, "tooltip": "-1 = model default. Qwen-VL models want at least 1024 for reliable grounding."},
                ),
                "image_max_tokens": (
                    "INT",
                    {"default": -1, "min": -1, "max": 16384, "tooltip": "Most tokens one picture may use. -1 = auto: half of n_ctx (4096 at 8192). Lower it to fit more pictures or a longer answer in the same n_ctx."},
                ),
                "batch_max_tokens": (
                    "INT",
                    {"default": 1024, "min": 64, "max": 16384, "tooltip": "The vision chat handler's own per-batch token limit for image embedding, separate from n_batch/n_ubatch. Raise alongside n_batch for multiple large references."},
                ),
                "verbose": ("BOOLEAN", {"default": False, "tooltip": "Print llama.cpp's own internal load/inference diagnostics to the console. Off by default to keep logs readable."}),
                "keep_model_loaded": ("BOOLEAN", {"default": True, "tooltip": "On: the model stays in VRAM between runs (fast reruns). Off: every LC Vision node unloads it once it has answered, so the image model gets the whole card, and the next node or run loads it again (a few seconds). Turn it off on smaller cards, e.g. with SDXL / Pony / Illustrious."}),
            },
        }

    @classmethod
    def VALIDATE_INPUTS(cls, model_name, n_ctx):
        # n_ctx: workflows saved before it was a list carry any number (e.g. 32768, 20000): keep accepting them
        try:
            if int(n_ctx) < 512:
                return f"n_ctx {n_ctx} is too small (512 at least)."
        except (TypeError, ValueError):
            return f"n_ctx '{n_ctx}' is not a number."
        # A 'Download:' entry drops out of the list once its file is on disk, but the
        # node that downloaded it still holds that label: keep accepting it.
        if model_name in CURATED_DOWNLOADS or model_name in _discover_vision_models() or _curated_for_name(model_name):
            return True
        lone = _models_without_mmproj().get(model_name)
        if lone:
            return _missing_mmproj_message(model_name, lone)
        return (f"LC Vision model '{model_name}' not found under models/LLM. Pick a model in the list, or a ⬇ Download "
                "entry to get one.")

    RETURN_TYPES = (MODEL_TYPE,)
    RETURN_NAMES = ("vision_model",)
    FUNCTION = "load"
    CATEGORY = "LC Vision"
    DESCRIPTION = (
        "Loads a Qwen-VL GGUF model + mmproj vision projector once. ComfyUI's own node "
        "caching keeps it resident across queues as long as these inputs don't change."
    )

    def load(
        self,
        model_name: str,
        device: str = "auto",
        n_gpu_layers: int = -1,
        n_ctx="8192",
        n_batch: int = 2048,
        image_min_tokens: int = 1024,
        image_max_tokens: int = -1,
        batch_max_tokens: int = 1024,
        verbose: bool = False,
        keep_model_loaded: bool = True,
    ) -> tuple[LCVisionModel]:
        try:
            linux_cuda_plugin()
            import llama_cpp  # noqa: F401
        except Exception as exc:
            hint = llama_missing_hint(exc)
            if hint:
                raise RuntimeError(f"[LC Vision] llama_cpp is installed but cannot load. {hint}") from exc
            raise RuntimeError(
                "[LC Vision] llama_cpp is not installed, or the installed copy cannot load or lacks vision "
                f"support ({type(exc).__name__}: {exc}). ComfyUI runs on this Python: {sys.executable}  "
                f"Install into that one: \"{sys.executable}\" -m pip install ...  (a plain 'python -m pip' often "
                "installs into another Python). Run this pack's install.py with it, or see README.md; AMD/Intel GPUs "
                "need a source build, see 'AMD, Intel and other non-NVIDIA GPUs'."
            ) from exc

        local_name = None
        if model_name not in CURATED_DOWNLOADS and model_name not in _discover_vision_models():
            cur = _curated_for_name(model_name)
            if cur:
                lone = _models_without_mmproj().get(model_name[:-5] if model_name.lower().endswith(".gguf") else model_name)
                label_key, entry = cur
                if lone:  # the model is on disk without its projector: fetch only the mmproj, into the same folder
                    label, _ = _download_label(label_key)
                    from .lc_first_download import toast

                    toast(f"{label}: vision projector (mmproj)", "~0.8GB")
                    _ensure_downloaded(entry["repo_id"], entry["mmproj_file"], os.path.dirname(lone), label, "~0.8GB",
                                       cancel=True)
                else:
                    model_name = label_key  # not on disk at all: download the pair like the ⬇ entry
        if model_name in CURATED_DOWNLOADS:
            entry = CURATED_DOWNLOADS[model_name]
            models = _discover_vision_models()
            local_name = next((k for k, v in models.items() if os.path.basename(v[0]) == entry["model_file"]), None)
            if local_name:  # already on disk (downloaded earlier or placed by hand)
                model_path, mmproj_path = models[local_name]
            else:
                target_dir = _curated_target_dir()
                label, size_hint = _download_label(model_name)
                if not (os.path.exists(os.path.join(target_dir, entry["model_file"]))
                        and os.path.exists(os.path.join(target_dir, entry["mmproj_file"]))):
                    from .lc_first_download import toast

                    toast(label, size_hint)  # one toast for the model + mmproj pair
                model_path = _ensure_downloaded(entry["repo_id"], entry["model_file"], target_dir, label, size_hint, cancel=True)
                mmproj_path = _ensure_downloaded(entry["repo_id"], entry["mmproj_file"], target_dir, label, size_hint, cancel=True)
                local_name = next((k for k, v in _discover_vision_models().items()
                                   if os.path.basename(v[0]) == entry["model_file"]), None)
        else:
            models = _discover_vision_models()
            if model_name not in models:
                lone = _models_without_mmproj().get(model_name)
                raise FileNotFoundError("[LC Vision] " + (_missing_mmproj_message(model_name, lone) if lone else
                                        f"'{model_name}' not found under models/LLM. Place the model .gguf and its "
                                        "mmproj .gguf in the same folder, or pick a ⬇ Download entry."))
            model_path, mmproj_path = models[model_name]

        if device == "auto":
            import torch

            device_kind = "cuda" if torch.cuda.is_available() else "cpu"
        else:
            device_kind = device
        effective_gpu_layers = 0 if device_kind == "cpu" else n_gpu_layers

        arch = gguf_architecture(model_path)
        is_qwen3_family = bool(arch and "qwen3" in arch.lower())

        build_params = LCVisionBuildParams(
            model_path=str(model_path),
            mmproj_path=str(mmproj_path),
            device_kind=device_kind,
            n_gpu_layers=effective_gpu_layers,
            n_ctx=int(n_ctx),
            n_batch=n_batch,
            image_min_tokens=image_min_tokens,
            image_max_tokens=image_max_tokens,
            batch_max_tokens=batch_max_tokens,
            verbose=verbose,
        )
        keep_loaded = keep_model_loaded is not False  # older saves put '' in this slot: they keep the model loaded, as before
        # keep_model_loaded off: load on first use (ensure_loaded), not here. ComfyUI can run the Loader before the
        # sampler, and the model would then sit in VRAM through the whole image run until a Vision node released it.
        if keep_loaded:
            llm, chat_handler = build_llama(build_params)
            print(
                f"[LC Vision] Loaded '{model_name}' (arch={arch}, "
                f"device={'cpu, ' + device_kind + ' not available' if device_kind != 'cpu' and effective_gpu_layers and gpu_offload() is False else device_kind}, "
                f"gpu_layers={effective_gpu_layers}, n_ctx={n_ctx}, n_batch/n_ubatch={n_batch})"
            )
        else:
            llm, chat_handler = None, None
            print(f"[LC Vision] '{model_name}' ready (keep_model_loaded is off: it loads when a Vision node needs it).")

        handle = LCVisionModel(
            llm=llm,
            chat_handler=chat_handler,
            model_name=model_name,
            architecture=arch,
            is_qwen3_family=is_qwen3_family,
            n_ctx=int(n_ctx),
            build_params=build_params,
            keep_loaded=keep_loaded,
        )
        if local_name:  # lets the node swap its 'Download:' entry for the file it now has
            return {"ui": {"lc_vision_model_name": [local_name]}, "result": (handle,)}
        return (handle,)


NODE_CLASS_MAPPINGS = {
    NODE_ID: LCVisionLoader,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    NODE_ID: NODE_DISPLAY_NAME,
}
