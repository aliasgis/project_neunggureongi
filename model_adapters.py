"""Uploaded Python processing adapters (model_output contract v1.0).

An adapter is a trusted, administrator-uploaded .py file that defines

    def run(*, model_paths, inputs, parameters, context): ...

and returns either a model_output v1.0 dict, or just an array (numpy / torch)
on the same grid as ``inputs["raster"]`` - crs/transform are then filled in.

Optional module attributes / hooks:

    TITLE = "모델 이름"                      # shown in the admin page
    PARAMETERS = {"year": 2030}             # default parameters (pre-filled)
    COLORMAP = [{"quantity": 0, "color": "#313695"}, ...]   # fixed WMS colours
    def dimension(*, model_paths, inputs, parameters, context):
        return {"param": "year", "values": [2026, 2027, ...], "default": 2030}

The adapter runs inside the server process with the server's permissions.
"""
import importlib.util
import math
import re
import sys
import threading
import traceback
from pathlib import Path

import numpy as np
import rasterio

API_VERSION = '1.0'
_LOCK = threading.Lock()
_MODULES = {}


def load(path):
    """Import (or reuse) the adapter module at ``path``; re-imports when the file changes."""
    path = Path(path)
    key = (str(path.resolve()), path.stat().st_mtime_ns)
    with _LOCK:
        module = _MODULES.get(key)
        if module is not None:
            return module
        name = 'neung_adapter_' + path.stem
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True   # no __pycache__ in data/
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        finally:
            sys.dont_write_bytecode = previous
        if not callable(getattr(module, 'run', None)):
            sys.modules.pop(name, None)
            raise ValueError('처리 코드에 run(*, model_paths, inputs, parameters, context) 함수가 없습니다.')
        for old in [k for k in _MODULES if k[0] == key[0]]:
            _MODULES.pop(old)
        _MODULES[key] = module
        return module


def error_text(error):
    """Short, useful message for an exception raised inside adapter code."""
    if isinstance(error, SyntaxError):
        return f'처리 코드 문법 오류 ({error.lineno}행): {error.msg}'
    frames = traceback.extract_tb(error.__traceback__)
    where = next((f for f in reversed(frames) if Path(f.filename).parent.name == 'adapters'), None)
    suffix = f' (처리 코드 {where.lineno}행)' if where else ''
    message = str(error)
    if type(error).__name__ == 'UnpicklingError' and 'Weights only load failed' in message:
        blocked = re.search(r'Unsupported global: GLOBAL (\S+)', message)
        return ('모델 파일을 weights_only=True로 읽을 수 없습니다' +
                (f' (허용되지 않은 객체: {blocked.group(1)})' if blocked else '') +
                '. 체크포인트에 numpy 배열 등이 들어 있으면 torch.serialization.safe_globals([...])로 허용하세요 '
                '(템플릿의 read_checkpoint 참고). TorchScript·uhi_web 체크포인트라면 처리 코드 없이 올리면 됩니다.' + suffix)
    if len(message) > 400:
        message = message.splitlines()[0][:400] + ' …'
    return f'{type(error).__name__}: {message}{suffix}'


def describe(module):
    parameters = getattr(module, 'PARAMETERS', {})
    return {
        'title': str(getattr(module, 'TITLE', '') or ''),
        'description': (module.__doc__ or '').strip().splitlines()[0] if module.__doc__ else '',
        'parameters': parameters if isinstance(parameters, dict) else {},
        'has_dimension': callable(getattr(module, 'dimension', None)),
        'has_colormap': bool(getattr(module, 'COLORMAP', None)),
    }


def call_run(module, model_paths, inputs, parameters, context):
    return module.run(model_paths=model_paths, inputs=inputs, parameters=parameters, context=context)


def call_dimension(module, model_paths, inputs, parameters, context):
    hook = getattr(module, 'dimension', None)
    if not callable(hook):
        return None
    spec = hook(model_paths=model_paths, inputs=inputs, parameters=parameters, context=context)
    if not isinstance(spec, dict) or not isinstance(spec.get('param'), str) or not spec.get('values'):
        raise ValueError('dimension()은 {"param": "year", "values": [...], "default": ...}를 반환해야 합니다.')
    values = list(spec['values'])
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        raise ValueError('dimension() values는 유한한 숫자 목록이어야 합니다.')
    values = sorted({int(v) if float(v).is_integer() else float(v) for v in values})
    default = spec.get('default', values[0])
    return {'param': spec['param'], 'values': values, 'default': default}


def colormap(module):
    entries = getattr(module, 'COLORMAP', None)
    if not entries:
        return None
    result = []
    for entry in entries:
        result.append({'quantity': float(entry['quantity']), 'color': str(entry['color']),
                       'opacity': float(entry.get('opacity', 1))})
    return sorted(result, key=lambda e: e['quantity'])


def _to_numpy(value):
    if hasattr(value, 'detach'):          # torch.Tensor
        value = value.detach().cpu().float().numpy()
    return value


def normalize(result, input_path):
    """Accept dict / numpy / torch results; fill crs & transform from the input raster."""
    if not isinstance(result, dict):
        result = {'data': result}
    result = dict(result)
    data = _to_numpy(result.get('data'))
    if isinstance(data, np.ndarray) and data.ndim == 4 and data.shape[0] == 1:
        data = data[0]                     # drop batch axis
    if isinstance(data, np.ndarray) and data.dtype == np.float64:
        data = data.astype('float32')
    result['data'] = data
    result.setdefault('api_version', API_VERSION)
    if ('crs' not in result or 'transform' not in result) and input_path is not None:
        with rasterio.open(input_path) as source:
            if isinstance(data, np.ndarray) and data.shape[-2:] != (source.height, source.width):
                raise ValueError(f'출력 크기 {data.shape[-2:]}가 입력 {(source.height, source.width)}와 다릅니다. '
                                 '격자가 바뀌면 결과에 crs와 transform을 직접 지정하세요.')
            result.setdefault('crs', source.crs.to_string())
            result.setdefault('transform', list(source.transform)[:6])
    if 'transform' in result and not isinstance(result['transform'], list):
        result['transform'] = [float(v) for v in list(result['transform'])[:6]]
    if isinstance(data, np.ndarray) and np.isnan(data).any() and result.get('nodata') is None:
        result['nodata'] = -9999.0
    return result


def bounds_of(result):
    """(minx, miny, maxx, maxy) of a normalized result's grid."""
    a, b, c, d, e, f = result['transform']
    height, width = result['data'].shape[-2:]
    xs = [c, c + a * width, c + b * height, c + a * width + b * height]
    ys = [f, f + d * width, f + e * height, f + d * width + e * height]
    return min(xs), min(ys), max(xs), max(ys)
