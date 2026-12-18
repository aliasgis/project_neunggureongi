"""Version 1 raster output contract shared by model processing adapters."""
import json
import math
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from rasterio.crs import CRS

API_VERSION = '1.0'
MAX_VALUES = 16_777_216


def validate_output(result):
    """Validate an adapter result without writing files or registering a layer."""
    if not isinstance(result, dict) or result.get('api_version') != API_VERSION:
        raise ValueError('출력 api_version은 "1.0"이어야 합니다.')
    allowed = {'api_version', 'data', 'crs', 'transform', 'nodata', 'band_names', 'metadata'}
    if set(result) - allowed:
        raise ValueError('지원하지 않는 출력 필드: ' + ', '.join(sorted(set(result) - allowed)))
    data = result.get('data')
    if not isinstance(data, np.ndarray) or data.dtype.kind not in 'iuf':
        raise ValueError('data는 실수/정수 NumPy 배열이어야 합니다. Tensor는 CPU NumPy로 변환하세요.')
    if data.ndim == 2:
        data = data[None]
    if data.ndim != 3 or min(data.shape) < 1 or data.shape[0] > 256 or data.size > MAX_VALUES:
        raise ValueError('data는 [H,W] 또는 [bands,H,W], 최대 256밴드/16,777,216개 값이어야 합니다.')
    if not result.get('crs'):
        raise ValueError('출력 crs가 필요합니다.')
    crs = CRS.from_user_input(result['crs'])
    coefficients = result.get('transform')
    if not isinstance(coefficients, (list, tuple)) or len(coefficients) != 6:
        raise ValueError('transform은 Affine 순서 [a,b,c,d,e,f]의 6개 숫자여야 합니다.')
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in coefficients):
        raise ValueError('transform은 유한한 숫자여야 합니다.')
    transform = Affine(*coefficients)
    if transform.determinant == 0:
        raise ValueError('transform은 역변환이 가능해야 합니다.')
    nodata = result.get('nodata')
    if nodata is not None:
        if isinstance(nodata, bool) or not isinstance(nodata, (int, float)) or not math.isfinite(nodata) or abs(nodata) > np.finfo(np.float32).max:
            raise ValueError('nodata는 float32 범위의 유한한 숫자여야 합니다.')
        nodata = float(np.float32(nodata))
    if np.isinf(data).any() or (np.isnan(data).any() and nodata is None):
        raise ValueError('무한대는 허용하지 않으며 NaN은 nodata 지정이 필요합니다.')
    if np.any(np.abs(data[np.isfinite(data)]) > np.finfo(np.float32).max):
        raise ValueError('data가 float32 범위를 초과합니다.')
    names = result.get('band_names', [])
    if not isinstance(names, list) or (names and len(names) != data.shape[0]) or any(not isinstance(v, str) or not v.strip() for v in names):
        raise ValueError('band_names는 밴드 수와 같은 길이의 비어 있지 않은 문자열 목록이어야 합니다.')
    metadata = result.get('metadata', {})
    if not isinstance(metadata, dict) or any(not isinstance(k, str) for k in metadata):
        raise ValueError('metadata는 문자열 키의 JSON 객체여야 합니다.')
    try:
        encoded = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError('metadata는 유한한 JSON 값만 포함해야 합니다.') from error
    if len(encoded.encode('utf-8')) > 65536:
        raise ValueError('metadata는 최대 64KiB까지 지원합니다.')
    data = data.astype('float32', copy=True)
    if nodata is not None:
        data[np.isnan(data)] = nodata
    return dict(data=data, crs=crs, transform=transform, nodata=nodata,
                band_names=names, metadata=encoded)


def write_output(path, result):
    """Write a validated result as GeoTIFF; remove partial files on failure."""
    output = validate_output(result)
    path = Path(path)
    data = output['data']
    try:
        with rasterio.open(path, 'w', driver='GTiff', width=data.shape[2], height=data.shape[1],
                           count=data.shape[0], dtype='float32', crs=output['crs'],
                           transform=output['transform'], nodata=output['nodata'], compress='deflate') as dst:
            dst.write(data)
            for index, name in enumerate(output['band_names'], 1):
                dst.set_band_description(index, name)
            dst.update_tags(model_output_api_version=API_VERSION, model_metadata=output['metadata'])
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {'crs': str(output['crs']), 'band_count': data.shape[0],
            'width': data.shape[2], 'height': data.shape[1]}
