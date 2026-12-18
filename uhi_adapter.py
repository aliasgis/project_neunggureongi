"""UHI ExtrapNet checkpoint adapter (model_future.pt / model_past.pt from uhi_web).

The checkpoint is a dict {states: [state_dict x members], mu, sd, K, H_max,
direction, train_years}. It is loaded with ``weights_only=True`` and only NumPy
array reconstruction allow-listed, so no arbitrary pickle code runs.

Inference code (load_stack, make_domain, context_stats, get_context, ExtrapNet,
infer) is copied from uhi_web/uhi_st_model.py so results match uhi_web exactly.
Returns a model_output v1.0 result.
"""
import os
import re
import threading

import numpy as np
import rasterio
import torch
import torch.nn as nn
import torch.nn.functional as F

KIND = 'uhi_extrapnet'
VARS = ['UHI', 'NDVI', 'NDBI']
K = 10
HSCALE = 20.0
NODATA = -9999.0


# --------------------------------------------------------------- checkpoint
def _safe_globals():
    try:
        from numpy._core.multiarray import _reconstruct
    except ImportError:  # NumPy < 2
        from numpy.core.multiarray import _reconstruct
    return [_reconstruct, np.ndarray, np.dtype, type(np.dtype('float32'))]


_CACHE_LOCK = threading.Lock()
_STACK_CACHE = {}        # one input stack in memory (~1.3 GB for 126 bands, like uhi_web)
_CHECKPOINT_CACHE = {}


def _file_key(path):
    stat = os.stat(path)
    return (os.path.abspath(path), stat.st_size, stat.st_mtime_ns)


def cached_stack(input_path):
    """(Y, years, prof, empty, domain) for input_path, loaded once and reused across requests."""
    key = _file_key(input_path)
    with _CACHE_LOCK:
        hit = _STACK_CACHE.get(key)
        if hit:
            return hit
        Y, years, prof, empty = load_stack(input_path)
        value = (Y, years, prof, empty, make_domain(Y))
        _STACK_CACHE.clear()
        _STACK_CACHE[key] = value
        return value


_FEATURE_CACHE = {}


def cached_features(input_path, Y, c_idx, direction, mu, sd):
    key = (_file_key(input_path), c_idx, direction, mu.tobytes(), sd.tobytes())
    with _CACHE_LOCK:
        hit = _FEATURE_CACHE.get(key)
        if hit:
            return hit
    f, n5 = context_stats(get_context(Y, c_idx, direction), mu, sd)
    value = (torch.from_numpy(f)[None], torch.from_numpy(n5)[None])
    with _CACHE_LOCK:
        if len(_FEATURE_CACHE) > 4:
            _FEATURE_CACHE.clear()
        _FEATURE_CACHE[key] = value
    return value


def cached_nets(ck):
    nets = ck.get('_nets')
    if nets is None:
        nets = []
        for state in ck['states']:
            net = ExtrapNet(); net.load_state_dict(state); net.eval()
            nets.append(net)
        ck['_nets'] = nets
    return nets


def load_checkpoint(path):
    """Return checkpoint dict if ``path`` is a UHI ExtrapNet checkpoint, else None (cached)."""
    key = _file_key(path)
    with _CACHE_LOCK:
        if key in _CHECKPOINT_CACHE:
            return _CHECKPOINT_CACHE[key]
    checkpoint = _load_checkpoint(path)
    if checkpoint is not None:
        with _CACHE_LOCK:
            if len(_CHECKPOINT_CACHE) > 8:
                _CHECKPOINT_CACHE.clear()
            _CHECKPOINT_CACHE[key] = checkpoint
    return checkpoint


def _load_checkpoint(path):
    try:
        with torch.serialization.safe_globals(_safe_globals()):
            ck = torch.load(str(path), weights_only=True, map_location='cpu')
    except Exception:
        return None
    required = {'states', 'mu', 'sd', 'K', 'H_max', 'direction'}
    if not isinstance(ck, dict) or not required <= set(ck):
        return None
    if ck['direction'] not in (1, -1) or not ck['states'] or int(ck['K']) != K:
        return None
    return ck


def describe(ck):
    return {'kind': KIND, 'direction': int(ck['direction']), 'H_max': int(ck['H_max']),
            'members': len(ck['states']), 'train_years': list(ck.get('train_years') or [])}


# --------------------------------------------------------------- uhi_st_model (copied)
def load_stack(tif):
    with rasterio.open(tif) as src:
        arr = src.read().astype(np.float32); prof = src.profile.copy()
        desc = src.descriptions; nod = src.nodata
    if nod is not None:
        arr[arr == nod] = np.nan
    pattern = re.compile(r'^(UHI|NDVI|NDBI)_(\d{4})$')
    if not desc or any(d is None or not pattern.match(d) for d in desc):
        raise ValueError('입력 GeoTIFF의 밴드 이름이 UHI_1984, NDVI_1984, NDBI_1984 … 형식이어야 합니다 '
                         '(uhi_web의 input.tif와 같은 연도별 3밴드 스택).')
    yrs = [int(pattern.match(d).group(2)) for d in desc]
    years = np.arange(min(yrs), max(yrs) + 1)
    Y = np.full((len(years), 3, arr.shape[1], arr.shape[2]), np.nan, np.float32)
    for i, d in enumerate(desc):
        v, yr = d.split('_')
        Y[int(yr) - years[0], VARS.index(v)] = arr[i]
    for k in (1, 2):
        Y[:, k][(Y[:, k] < -1) | (Y[:, k] > 1)] = np.nan
    empty = [int(y) for i, y in enumerate(years) if np.isfinite(Y[i, 0]).mean() < 0.02]
    for y in empty:
        Y[y - years[0]] = np.nan
    return Y, years, prof, empty


def make_domain(Y, min_frac=0.5):
    n_years = int((np.isfinite(Y[:, 0]).mean(axis=(1, 2)) > 0.02).sum())
    return np.isfinite(Y[:, 0]).sum(0) >= min_frac * n_years


def context_stats(C, mu, sd):
    Z = (C - mu[None, :, None, None]) / sd[None, :, None, None]
    m = np.isfinite(Z)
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


def get_context(Y, c_idx, direction):
    if direction > 0:
        return Y[c_idx - K + 1: c_idx + 1]
    return Y[c_idx: c_idx + K][::-1]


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


@torch.no_grad()
def infer(net, Y, c_idx, direction, hs, mu, sd, domain):
    net.eval()
    f, n5 = context_stats(get_context(Y, c_idx, direction), mu, sd)
    f = torch.from_numpy(f)[None]; n5 = torch.from_numpy(n5)[None]
    out = []
    for h in hs:
        z = net(f, torch.tensor([float(h)]), n5)[0].numpy()
        x = z * sd[:, None, None] + mu[:, None, None]
        x[1:] = np.clip(x[1:], -1, 1)
        x[:, ~domain] = np.nan
        out.append(x)
    return np.stack(out)


# --------------------------------------------------------------- dynamic (year dimension)
# uhi_web STYLE["UHI"] = RdYlBu_r, -4..10 degC, alpha 220/255
RDYLBU_R = ['#313695', '#4575b4', '#74add1', '#abd9e9', '#e0f3f8', '#ffffbf',
            '#fee090', '#fdae61', '#f46d43', '#d73027', '#a50026']


def colormap(low=-4.0, high=10.0):
    step = (high - low) / (len(RDYLBU_R) - 1)
    return [{'quantity': low + i * step, 'color': c, 'opacity': 220 / 255} for i, c in enumerate(RDYLBU_R)]


def stack_years(input_path):
    """(first, last, observed years with data) of the input stack, read from band names only."""
    with rasterio.open(input_path) as src:
        desc = src.descriptions
    pattern = re.compile(r'^(UHI|NDVI|NDBI)_(\d{4})$')
    if not desc or any(d is None or not pattern.match(d) for d in desc):
        raise ValueError('입력 GeoTIFF의 밴드 이름이 UHI_1984, NDVI_1984, NDBI_1984 … 형식이어야 합니다.')
    years = sorted({int(pattern.match(d).group(2)) for d in desc})
    return years[0], years[-1], years


def available_years(checkpoints, input_path):
    """All years servable from these checkpoints + input: observed years and each model's range."""
    first, last, observed = stack_years(input_path)
    years = set(observed)
    for ck in checkpoints:
        h = int(ck['H_max'])
        if int(ck['direction']) > 0:
            years.update(range(last + 1, last + h + 1))
        else:
            years.update(range(first - h, first))
    return sorted(years)


def observed_result(input_path, year):
    Y, years, prof, empty, domain = cached_stack(input_path)
    i = year - int(years[0])
    if not (0 <= i < len(years)) or year in empty:
        raise ValueError(f'{year}년은 관측이 전부 결측입니다.')
    x = Y[i].copy(); x[:, ~domain] = np.nan
    std = np.full_like(x, np.nan)
    return {
        'api_version': '1.0', 'data': np.concatenate([x, std], 0).astype('float32'),
        'crs': str(prof['crs']), 'transform': list(prof['transform'])[:6], 'nodata': NODATA,
        'band_names': [f'{v}_{year}_obs' for v in VARS] + [f'{v}_{year}_ens_std' for v in VARS],
        'metadata': {'year': year, 'source': 'observed'},
    }


def run_any(checkpoints, input_path, year):
    """Serve any year: observed from input, otherwise the checkpoint whose direction covers it."""
    first, last, observed = stack_years(input_path)
    if first <= year <= last:
        return observed_result(input_path, year)
    direction = 1 if year > last else -1
    for ck in checkpoints:
        if int(ck['direction']) == direction:
            return run(ck, input_path, {'year': year})
    raise ValueError(f'{year}년을 예측할 {"미래(model_future.pt)" if direction > 0 else "과거(model_past.pt)"} 모델이 없습니다.')


# --------------------------------------------------------------- entry point
def run(ck, input_path, parameters):
    """Predict one year. parameters: {"year": 2030}. Returns model_output v1.0 dict."""
    year = parameters.get('year')
    if isinstance(year, bool) or not isinstance(year, (int, float)) or int(year) != year:
        raise ValueError('UHI 모델은 예측 연도 파라미터가 필요합니다. 예: {"year": 2030}')
    year = int(year)
    unknown = set(parameters) - {'year'}
    if unknown:
        raise ValueError('UHI 모델이 지원하지 않는 파라미터: ' + ', '.join(sorted(unknown)) + ' (year만 사용)')
    direction, h_max = int(ck['direction']), int(ck['H_max'])
    Y, years, prof, _, domain = cached_stack(input_path)
    first, last = int(years[0]), int(years[-1])
    name = 'model_future.pt (미래)' if direction > 0 else 'model_past.pt (과거)'
    if first <= year <= last:
        raise ValueError(f'{year}년은 입력 데이터의 관측 기간({first}–{last}) 안입니다. '
                         f'예측할 연도는 미래 {last + 1}–… 또는 과거 …–{first - 1}입니다.')
    if direction > 0 and year < first:
        raise ValueError(f'{year}년은 과거 연도입니다. 이 모델은 {name}이므로 model_past.pt를 올려 주세요.')
    if direction < 0 and year > last:
        raise ValueError(f'{year}년은 미래 연도입니다. 이 모델은 {name}이므로 model_future.pt를 올려 주세요.')
    edge = last if direction > 0 else first
    h = abs(year - edge)
    if h > h_max:
        lo, hi = (last + 1, last + h_max) if direction > 0 else (first - h_max, first - 1)
        raise ValueError(f'{name}의 예측 가능 범위는 {lo}–{hi}년입니다 (학습한 최대 외삽 {h_max}년).')
    if Y.shape[0] < K:
        raise ValueError(f'입력 데이터에 최소 {K}년의 관측이 필요합니다.')
    mu = np.asarray(ck['mu'], np.float32); sd = np.asarray(ck['sd'], np.float32)
    # Same math as uhi_st_model.infer, but the context features (identical for every
    # ensemble member) are computed once and cached instead of once per member.
    feats, near5 = cached_features(input_path, Y, edge - first, direction, mu, sd)
    predictions = []
    with torch.no_grad():
        for net in cached_nets(ck):
            z = net(feats, torch.tensor([float(h)]), near5)[0].numpy()
            x = z * sd[:, None, None] + mu[:, None, None]
            x[1:] = np.clip(x[1:], -1, 1)
            x[:, ~domain] = np.nan
            predictions.append(x[None])
    P = np.stack(predictions)
    mean, std = P.mean(0)[0], P.std(0)[0]
    return {
        'api_version': '1.0',
        'data': np.concatenate([mean, std], 0).astype('float32'),
        'crs': str(prof['crs']),
        'transform': list(prof['transform'])[:6],
        'nodata': NODATA,
        'band_names': [f'{v}_{year}_pred' for v in VARS] + [f'{v}_{year}_ens_std' for v in VARS],
        'metadata': {'year': year, 'direction': 'future' if direction > 0 else 'past',
                     'members': len(ck['states']), 'observed': [first, last],
                     'uncertainty': 'ensemble_std'},
    }
