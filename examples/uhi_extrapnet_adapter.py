"""UHI ExtrapNet 처리 코드 예제 — uhi_web의 model_future.pt / model_past.pt

모델 파일: model_future.pt, model_past.pt (둘 중 하나만 올려도 됨)
입력 데이터: 연도별 UHI_YYYY / NDVI_YYYY / NDBI_YYYY 밴드가 쌓인 GeoTIFF (uhi_web의 input.tif)
파라미터: {"year": 2030}
결과: 6밴드 — UHI·NDVI·NDBI 예측(앙상블 평균) + 각각의 앙상블 표준편차.
관측 기간 안의 연도는 입력의 관측값을 그대로 돌려줍니다.

동적 레이어로 등록하면 dimension()이 정한 연도(과거 모델 범위 + 관측 + 미래 모델 범위)를
WMS …&TIME=2033 으로 호출할 수 있습니다.

※ 참고: 서버에는 같은 기능의 내장 실행기가 있어, 처리 코드 없이 모델 파일만 올려도 됩니다.
  이 파일은 '전처리가 복잡한 모델을 처리 코드로 옮기는 방법'의 실제 예제입니다.
  추론 코드는 uhi_web/uhi_st_model.py와 같으며 결과도 같습니다.
"""
import re

import numpy as np
import rasterio
import torch
import torch.nn as nn
import torch.nn.functional as F

TITLE = 'UHI ExtrapNet (미래·과거 예측)'
PARAMETERS = {'year': 2030}
VARS = ['UHI', 'NDVI', 'NDBI']
K = 10           # 문맥 연수
HSCALE = 20.0    # 수평선 정규화

# uhi_web STYLE["UHI"] = RdYlBu_r, -4~10°C
_COLORS = ['#313695', '#4575b4', '#74add1', '#abd9e9', '#e0f3f8', '#ffffbf',
           '#fee090', '#fdae61', '#f46d43', '#d73027', '#a50026']
COLORMAP = [{'quantity': -4 + i * 1.4, 'color': c, 'opacity': 220 / 255} for i, c in enumerate(_COLORS)]


# ---------------------------------------------------------------- 모델 (uhi_st_model.py와 동일)
class ResBlock(nn.Module):
    def __init__(self, c, d):
        super().__init__()
        self.c1 = nn.Conv2d(c, c, 3, padding=d, dilation=d)
        self.c2 = nn.Conv2d(c, c, 3, padding=d, dilation=d)
        self.n = nn.GroupNorm(8, c)

    def forward(self, x):
        return x + self.c2(F.gelu(self.n(self.c1(F.gelu(x)))))


class ExtrapNet(nn.Module):
    def __init__(self, cin=16 + 2, width=48):
        super().__init__()
        self.inp = nn.Conv2d(cin, width, 3, padding=1)
        self.body = nn.Sequential(*[ResBlock(width, d) for d in (1, 2, 4, 1)])
        self.out = nn.Conv2d(width, 3, 1)

    def forward(self, feats, h, near5):
        B, _, Hh, Ww = feats.shape
        hc = (h / HSCALE).view(B, 1, 1, 1).expand(B, 1, Hh, Ww)
        x = torch.cat([feats, hc, torch.sqrt(hc)], 1)
        return near5 + self.out(self.body(self.inp(x)))


# ---------------------------------------------------------------- 전처리 (uhi_st_model.py와 동일)
def load_stack(tif):
    with rasterio.open(tif) as src:
        arr = src.read().astype(np.float32)
        desc, nod = src.descriptions, src.nodata
    if nod is not None:
        arr[arr == nod] = np.nan
    pattern = re.compile(r'^(UHI|NDVI|NDBI)_(\d{4})$')
    if not desc or any(d is None or not pattern.match(d) for d in desc):
        raise ValueError('입력 밴드 이름이 UHI_1984, NDVI_1984, NDBI_1984 … 형식이어야 합니다.')
    yrs = [int(pattern.match(d).group(2)) for d in desc]
    years = np.arange(min(yrs), max(yrs) + 1)
    Y = np.full((len(years), 3, arr.shape[1], arr.shape[2]), np.nan, np.float32)
    for i, d in enumerate(desc):
        v, yr = d.split('_')
        Y[int(yr) - years[0], VARS.index(v)] = arr[i]
    for k in (1, 2):                                   # 지수는 [-1, 1]
        Y[:, k][(Y[:, k] < -1) | (Y[:, k] > 1)] = np.nan
    empty = [int(y) for i, y in enumerate(years) if np.isfinite(Y[i, 0]).mean() < 0.02]
    for y in empty:
        Y[y - years[0]] = np.nan
    return Y, years, empty


def make_domain(Y, min_frac=0.5):
    n_years = int((np.isfinite(Y[:, 0]).mean(axis=(1, 2)) > 0.02).sum())
    return np.isfinite(Y[:, 0]).sum(0) >= min_frac * n_years


def get_context(Y, c_idx, direction):
    if direction > 0:
        return Y[c_idx - K + 1: c_idx + 1]
    return Y[c_idx: c_idx + K][::-1]


def context_stats(C, mu, sd):
    with np.errstate(all='ignore'):
        Z = (C - mu[None, :, None, None]) / sd[None, :, None, None]
        m = np.isfinite(Z)
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', RuntimeWarning)
            near3 = np.nanmean(Z[-3:], 0); near5 = np.nanmean(Z[-5:], 0)
            mean = np.nanmean(Z, 0); std = np.nanstd(Z, 0)
        t = np.arange(Z.shape[0], dtype=np.float32)[:, None, None, None] / K
        n = m.sum(0); tb = np.where(m, t, 0).sum(0) / np.maximum(n, 1)
        zb = np.nansum(Z, 0) / np.maximum(n, 1)
        slope = (np.where(m, (t - tb) * (np.nan_to_num(Z) - zb), 0).sum(0)
                 / np.maximum(np.where(m, (t - tb) ** 2, 0).sum(0), 1e-3))
        slope = np.clip(slope, -10, 10)
        frac = m[:, 0].mean(0)[None]
        near5 = np.where(np.isfinite(near5), near5, mean)
        near3 = np.where(np.isfinite(near3), near3, near5)
    f = np.concatenate([near3, near5, mean, std, slope, frac], 0)
    return np.nan_to_num(f).astype(np.float32), np.nan_to_num(near5).astype(np.float32)


# ---------------------------------------------------------------- 캐시 (동적 레이어 반복 호출용)
_STACKS, _CHECKPOINTS, _FEATURES = {}, {}, {}


def stack(path):
    path = str(path)
    if path not in _STACKS:
        Y, years, empty = load_stack(path)
        _STACKS.clear(); _FEATURES.clear()
        _STACKS[path] = (Y, years, empty, make_domain(Y))
    return _STACKS[path]


def read_checkpoint(path):
    """pickle 코드 실행 없이(weights_only=True) 읽고, mu/sd numpy 배열만 허용."""
    try:
        from numpy._core.multiarray import _reconstruct
    except ImportError:
        from numpy.core.multiarray import _reconstruct
    with torch.serialization.safe_globals([_reconstruct, np.ndarray, np.dtype, type(np.dtype('float32'))]):
        return torch.load(path, map_location='cpu', weights_only=True)


def checkpoints(model_paths):
    """올린 파일 중 UHI 체크포인트를 방향(+1 미래, -1 과거)별로 반환."""
    found = {}
    for name, path in model_paths.items():
        if name == 'model' and len(model_paths) > 1:    # 첫 파일의 별칭 → 중복
            continue
        key = str(path)
        if key not in _CHECKPOINTS:
            ck = read_checkpoint(key)
            if not isinstance(ck, dict) or not {'states', 'mu', 'sd', 'H_max', 'direction'} <= set(ck):
                raise ValueError(f'{path.name}은(는) uhi_web 체크포인트가 아닙니다.')
            nets = []
            for state in ck['states']:
                net = ExtrapNet(); net.load_state_dict(state); nets.append(net.eval())
            _CHECKPOINTS[key] = {**ck, 'nets': nets}
        ck = _CHECKPOINTS[key]
        found[int(ck['direction'])] = ck
    if not found:
        raise ValueError('model_future.pt 또는 model_past.pt를 올려 주세요.')
    return found


# ---------------------------------------------------------------- 서버가 호출하는 함수
def dimension(*, model_paths, inputs, parameters, context):
    """동적 레이어에서 제공할 연도: 과거 모델 범위 + 관측 기간 + 미래 모델 범위."""
    _, years, empty, _ = stack(inputs['raster'])
    first, last = int(years[0]), int(years[-1])
    values = {y for y in range(first, last + 1) if y not in empty}
    for direction, ck in checkpoints(model_paths).items():
        h = int(ck['H_max'])
        values.update(range(last + 1, last + h + 1) if direction > 0 else range(first - h, first))
    return {'param': 'year', 'values': sorted(values), 'default': parameters.get('year', 2030)}


def run(*, model_paths, inputs, parameters, context):
    if 'raster' not in inputs:
        raise ValueError('입력 데이터(연도별 UHI/NDVI/NDBI GeoTIFF)가 필요합니다.')
    year = int(parameters.get('year', 2030))
    Y, years, empty, domain = stack(inputs['raster'])
    first, last = int(years[0]), int(years[-1])
    std_names = [f'{v}_{year}_ens_std' for v in VARS]

    if first <= year <= last:                           # 관측 연도 → 관측값 그대로
        if year in empty:
            raise ValueError(f'{year}년은 관측이 전부 결측입니다.')
        x = Y[year - first].copy(); x[:, ~domain] = np.nan
        return {'data': np.concatenate([x, np.full_like(x, np.nan)]), 'nodata': -9999.0,
                'band_names': [f'{v}_{year}_obs' for v in VARS] + std_names,
                'metadata': {'year': year, 'source': 'observed'}}

    direction = 1 if year > last else -1
    ck = checkpoints(model_paths).get(direction)
    if ck is None:
        raise ValueError(f'{year}년은 {"미래" if direction > 0 else "과거"} 연도입니다. '
                         f'{"model_future.pt" if direction > 0 else "model_past.pt"}를 함께 올려 주세요.')
    edge = last if direction > 0 else first
    h = abs(year - edge)
    if h > int(ck['H_max']):
        lo, hi = (last + 1, last + ck['H_max']) if direction > 0 else (first - ck['H_max'], first - 1)
        raise ValueError(f'예측 가능 범위는 {lo}–{hi}년입니다.')

    mu, sd = np.asarray(ck['mu'], np.float32), np.asarray(ck['sd'], np.float32)
    key = (direction, mu.tobytes(), sd.tobytes())
    if key not in _FEATURES:                            # 문맥 특징은 연도와 무관 → 1회 계산
        f, n5 = context_stats(get_context(Y, edge - first, direction), mu, sd)
        _FEATURES[key] = (torch.from_numpy(f)[None], torch.from_numpy(n5)[None])
    feats, near5 = _FEATURES[key]

    predictions = []
    with torch.no_grad():
        for net in ck['nets']:                          # 시드 앙상블
            z = net(feats, torch.tensor([float(h)]), near5)[0].numpy()
            x = z * sd[:, None, None] + mu[:, None, None]   # 역정규화
            x[1:] = np.clip(x[1:], -1, 1)
            x[:, ~domain] = np.nan
            predictions.append(x)
    P = np.stack(predictions)
    return {'data': np.concatenate([P.mean(0), P.std(0)]).astype('float32'), 'nodata': -9999.0,
            'band_names': [f'{v}_{year}_pred' for v in VARS] + std_names,
            'metadata': {'year': year, 'direction': 'future' if direction > 0 else 'past',
                         'members': len(ck['nets'])}}
