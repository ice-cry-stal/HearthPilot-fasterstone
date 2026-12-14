"""Optional validation and graph packing for AutoStone FrameReader rows."""

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from types import SimpleNamespace


_SOURCE = Path(__file__).resolve().with_suffix(".c")
_CACHE = _SOURCE.parent / "__pycache__"
_MODULE = "_autostone_native_validate_v3"
_GCC = Path("gcc")


def _artifact():
    if (sys.implementation.name != "cpython" or sys.version_info < (3, 10)
            or sys.platform != "win32" or sys.maxsize <= 2**32
            or sysconfig.get_platform() != "win-amd64"
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        return None
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    return _CACHE / (_MODULE + suffix) if suffix else None


def _load():
    path = _artifact()
    try:
        if path is None or path.resolve() != path or not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(_MODULE, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if callable(module.try_validate) and callable(module.try_pack):
            return module
    except (ImportError, OSError, RuntimeError, AttributeError):
        return None
    return None


def _supported_config(cfg):
    # Use only the server's frozen config and plain namespaces with fixed values.
    return (type(cfg) is SimpleNamespace
            or type(cfg) is getattr(sys.modules.get("train_autostone"), "AutoConfig", None))


def try_validate(rows, cfg, vocab_size, policy, slot_count=256):
    """Return True after validating raw wire rows, or NotImplemented for fallback."""
    if _native is None or not _supported_config(cfg):
        return NotImplemented
    try:
        dense, attrs, comp, event_types = cfg.dense_dim, cfg.tok_attr_dim, cfg.max_comp, cfg.ev_type_vocab
    except AttributeError:
        return NotImplemented
    return _native.try_validate(rows, vocab_size, policy, slot_count, dense, attrs, comp, event_types)


def try_pack(rows, cfg, shape, host_bytes, views):
    """Pack the graph's history-free host buffer, or return NotImplemented."""
    if _native is None or not _supported_config(cfg):
        return NotImplemented
    try:
        history, dense, attrs, comp = cfg.history_mode, cfg.dense_dim, cfg.tok_attr_dim, cfg.max_comp
    except AttributeError:
        return NotImplemented
    if type(history) is not str or history != "none":
        return NotImplemented
    return _native.try_pack(rows, shape, host_bytes, views, dense, attrs, comp)


def _build():
    path = _artifact()
    if path is None:
        raise SystemExit("Build requires Windows x64 CPython 3.10 or later.")
    if path.resolve() != path:
        raise SystemExit("Refusing to build outside the local __pycache__ directory.")

    import numpy as np

    include = sysconfig.get_path("include")
    major, minor = sys.version_info[:2]
    lib = Path(sys.base_prefix) / "libs" / f"python{major}{minor}.lib"
    _CACHE.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="autostone-build-", dir=_CACHE) as temp:
        output = Path(temp) / path.name
        subprocess.run([
            str(_GCC), "-std=c11", "-O3", "-Wall", "-Wextra", "-shared", "-static",
            "-I", include, "-I", np.get_include(), str(_SOURCE), str(lib), "-o", str(output),
        ], check=True)
        os.replace(output, path)
    print(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", required=True, help="Compile the local extension.")
    parser.parse_args()
    _build()
else:
    _native = _load()
