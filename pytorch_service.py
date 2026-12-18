"""Administrator-only TorchScript / UHI checkpoint inference and permanent WMS publication."""
import html
import json
import math
import re
import threading
import uuid
from pathlib import Path

import numpy as np
import rasterio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from rasterio.crs import CRS
from rasterio.transform import from_bounds
from starlette.concurrency import run_in_threadpool
from model_output import write_output


class Inference(BaseModel):
    model_id: str = ''
    adapter_id: str = ''               # uploaded processing code (.py); models become model_paths
    name: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_.-]{0,79}$')
    title: str = ''
    input_layer: str = ''
    input_file: str = ''
    bands: list[int] = Field(default_factory=lambda: [1])
    generator: str = 'zeros'
    shape: list[int] = Field(default_factory=lambda: [1, 1, 256, 256])
    value: float = 0
    seed: int = 42
    scale: float = 1
    offset: float = 0
    parameters: dict = Field(default_factory=dict)
    output_key: str = ''
    output_index: int | None = None
    output_mode: str = 'bands'
    crs: str = 'EPSG:4326'
    bounds: list[float] = Field(default_factory=lambda: [126, 33, 127, 34])
    extra_model_ids: list[str] = Field(default_factory=list)  # UHI: future + past together
    dynamic: bool = False              # value chosen per WMS request (TIME / DIM_<param>)
    dimension_param: str = ''          # TorchScript: forward() parameter to vary (UHI: year)
    dimension_values: str = ''         # TorchScript: "2020-2040" or "0.1, 0.5, 0.9"
    precompute: bool = False           # dynamic: compute every value in the background


MAX_DIMENSION_VALUES = 500


def value_key(value):
    """Filesystem-safe cache key for a dimension value."""
    if float(value).is_integer():
        return str(int(value)).replace('-', 'm')
    return repr(float(value)).replace('-', 'm').replace('.', 'p')


def parse_dimension_values(text):
    text = text.strip()
    range_match = re.fullmatch(r'(-?\d+)\s*(?:-|~|–)\s*(-?\d+)', text)
    if range_match:
        low, high = int(range_match.group(1)), int(range_match.group(2))
        if low > high:
            low, high = high, low
        values = list(range(low, high + 1))
    else:
        try:
            values = sorted({float(v) for v in re.split(r'[,\s]+', text) if v})
        except ValueError:
            raise ValueError('허용 값은 "2020-2040" 같은 정수 범위나 "0.1, 0.5, 0.9" 같은 숫자 목록이어야 합니다.')
        values = [int(v) if v.is_integer() else v for v in values]
    if not values or not all(math.isfinite(v) for v in values):
        raise ValueError('동적 파라미터의 허용 값을 입력하세요. 예: 2020-2040')
    if len(values) > MAX_DIMENSION_VALUES:
        raise ValueError(f'허용 값은 최대 {MAX_DIMENSION_VALUES}개까지입니다.')
    return values


def dimension_extent(values):
    """Compress sorted integer runs into WMS extent syntax: 1964/2035/P1Y (years) or a,b,c."""
    if not all(isinstance(v, int) for v in values):
        return ','.join(map(str, values))
    parts, start = [], values[0]
    for previous, current in zip(values, values[1:] + [None]):
        if current != previous + 1 if current is not None else True:
            parts.append(str(start) if start == previous else f'{start}/{previous}/P1Y')
            start = current
    return ','.join(parts)


def create_router(base, config, get_layer, read_rows, write_rows, layer_to_row, lock):
    router = APIRouter()
    directory = base / 'data' / 'pytorch'
    directory.mkdir(parents=True, exist_ok=True)
    inference_lock = threading.Lock()

    def torch_module():
        try:
            import torch
            return torch
        except ImportError:
            raise HTTPException(503, 'PyTorch가 설치되지 않았습니다. pip install torch 를 실행하세요.')

    def model_info(model_id):
        sidecar = directory / (model_id + '.json')
        if sidecar.is_file():
            try:
                return json.loads(sidecar.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                pass
        return {'kind': 'torchscript'}

    files_root = directory / 'files'        # model files used by processing code (any format)
    adapters_root = directory / 'adapters'  # uploaded processing code (.py)
    upload_limit = int(config.get('server', {}).get('upload_max_mb', 2048)) * 1024 * 1024

    @router.get('/api/pytorch/models')
    def models():
        items = []
        for p in directory.glob('*.pt'):
            info = model_info(p.stem)
            items.append({'id': p.stem, 'filename': info.get('filename', p.name), **info})
        for sidecar in directory.glob('*.json'):
            info = model_info(sidecar.stem)
            if info.get('kind') == 'file':
                items.append({'id': sidecar.stem, **info})
        return {'models': items}

    def safe_filename(filename):
        name = re.sub(r'[^\w.\-]', '_', Path(filename).name).strip('._')[:120]
        if not name:
            raise HTTPException(400, '파일명이 올바르지 않습니다.')
        return name

    async def receive(request, path, label):
        size = 0
        with path.open('wb') as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > upload_limit:
                    raise HTTPException(413, f'{label} 업로드 크기 제한을 초과했습니다.')
                stream.write(chunk)
        if not size:
            raise HTTPException(400, f'빈 {label} 파일입니다.')

    @router.post('/api/pytorch/models', status_code=201)
    async def upload(request: Request, filename: str):
        """Accept any model file. TorchScript / UHI checkpoints run directly; other formats need processing code."""
        name = safe_filename(filename)
        model_id = uuid.uuid4().hex
        temporary = directory / (model_id + '.upload')
        try:
            await receive(request, temporary, '모델')

            def inspect():
                try:
                    import torch
                except ImportError:
                    return {'kind': 'file'}
                # Never fall back to unrestricted pickle torch.load for uploaded files.
                try:
                    torch.jit.load(str(temporary), map_location='cpu')
                    return {'kind': 'torchscript'}
                except Exception:
                    pass
                import uhi_adapter
                checkpoint = uhi_adapter.load_checkpoint(temporary)  # weights_only=True
                return uhi_adapter.describe(checkpoint) if checkpoint is not None else {'kind': 'file'}
            info = await run_in_threadpool(inspect)
            info['filename'] = name
            if info['kind'] == 'file':
                folder = files_root / model_id
                folder.mkdir(parents=True)
                temporary.replace(folder / name)
            else:
                temporary.replace(directory / (model_id + '.pt'))
            (directory / (model_id + '.json')).write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return {'id': model_id, **info}

    def adapter_info(adapter_id):
        try:
            return json.loads((adapters_root / (adapter_id + '.json')).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def adapter_path(adapter_id):
        if not re.fullmatch(r'[a-f0-9]{32}', adapter_id):
            raise ValueError('처리 코드 ID가 올바르지 않습니다.')
        path = adapters_root / (adapter_id + '.py')
        if not path.is_file():
            raise ValueError('업로드한 처리 코드를 찾을 수 없습니다.')
        return path

    @router.get('/api/pytorch/adapters')
    def adapters():
        return {'adapters': [{'id': p.stem, **adapter_info(p.stem)} for p in adapters_root.glob('*.py')]}

    @router.post('/api/pytorch/adapters', status_code=201)
    async def upload_adapter(request: Request, filename: str):
        if not filename.lower().endswith('.py'):
            raise HTTPException(400, '처리 코드는 .py 파일이어야 합니다.')
        source = await request.body()
        if not source:
            raise HTTPException(400, '빈 처리 코드 파일입니다.')
        if len(source) > 1024 * 1024:
            raise HTTPException(413, '처리 코드는 1MB 이하여야 합니다.')
        try:
            text = source.decode('utf-8-sig')
            compile(text, filename, 'exec')
        except UnicodeDecodeError:
            raise HTTPException(400, '처리 코드는 UTF-8로 저장해야 합니다.')
        except SyntaxError as error:
            raise HTTPException(400, f'처리 코드 문법 오류 ({error.lineno}행): {error.msg}')
        import model_adapters
        adapter_id = uuid.uuid4().hex
        adapters_root.mkdir(parents=True, exist_ok=True)
        path = adapters_root / (adapter_id + '.py')
        path.write_text(text, encoding='utf-8')
        try:
            module = await run_in_threadpool(model_adapters.load, path)
            info = {'filename': safe_filename(filename), **model_adapters.describe(module)}
        except Exception as error:
            path.unlink(missing_ok=True)
            raise HTTPException(400, '처리 코드를 불러올 수 없습니다: ' + model_adapters.error_text(error))
        (adapters_root / (adapter_id + '.json')).write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
        return {'id': adapter_id, **info}

    @router.get('/api/pytorch/adapter-template')
    def adapter_template(name: str = ''):
        from fastapi.responses import FileResponse
        filename = {'': 'model_adapter_template.py', 'uhi': 'uhi_extrapnet_adapter.py'}.get(name)
        if filename is None:
            raise HTTPException(404, '없는 예제입니다.')
        return FileResponse(base / 'examples' / filename, media_type='text/x-python', filename=filename)

    @router.post('/api/pytorch/inputs', status_code=201)
    async def upload_input(request: Request, filename: str):
        if not filename.lower().endswith(('.tif', '.tiff')):
            raise HTTPException(400, 'GeoTIFF 파일(.tif, .tiff)을 선택하세요.')
        input_id = uuid.uuid4().hex
        path = directory / ('input_' + input_id + '.tif')
        limit = int(config.get('server', {}).get('upload_max_mb', 2048)) * 1024 * 1024
        try:
            size = 0
            with path.open('wb') as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, '입력 파일 업로드 크기 제한을 초과했습니다.')
                    stream.write(chunk)
            if not size:
                raise HTTPException(400, '빈 입력 파일입니다.')

            def inspect():
                with rasterio.open(path) as source:
                    if source.crs is None:
                        raise ValueError('좌표계(CRS)가 없는 GeoTIFF입니다.')
                    return {'bands': source.count, 'width': source.width, 'height': source.height,
                            'crs': str(source.crs)}
            info = await run_in_threadpool(inspect)
        except BaseException as error:
            path.unlink(missing_ok=True)
            if isinstance(error, HTTPException):
                raise
            if not isinstance(error, Exception):
                raise
            detail = str(error) if isinstance(error, ValueError) else 'GeoTIFF 파일을 읽을 수 없습니다.'
            raise HTTPException(400, detail)
        return {'id': input_id, 'filename': filename, **info}

    def model_path_for(model_id):
        if not re.fullmatch(r'[a-f0-9]{32}', model_id):
            raise ValueError('모델 ID가 올바르지 않습니다.')
        info = model_info(model_id)
        if info.get('kind') == 'file':
            path = files_root / model_id / info.get('filename', '')
        else:
            path = directory / (model_id + '.pt')
        if not path.is_file():
            raise ValueError('업로드한 모델을 찾을 수 없습니다.')
        return path

    def adapter_model_paths(data):
        """{name: Path} for processing code. Keys are file stems (model_future.pt -> "model_future");
        "model" is an alias of the first file."""
        paths = {}
        for model_id in [m for m in [data.model_id, *data.extra_model_ids] if m]:
            path = model_path_for(model_id)
            stem = re.sub(r'\W', '_', Path(model_info(model_id).get('filename', path.name)).stem) or 'model'
            key, n = stem, 2
            while key in paths:
                key, n = f'{stem}_{n}', n + 1
            paths[key] = path
        if paths and 'model' not in paths:
            paths['model'] = next(iter(paths.values()))
        return paths

    def adapter_context(data):
        work = directory / 'work' / data.adapter_id
        work.mkdir(parents=True, exist_ok=True)
        return {'device': 'cpu', 'api_version': '1.0', 'work_dir': str(work)}

    def compute_adapter(data, input_path):
        import model_adapters
        module = model_adapters.load(adapter_path(data.adapter_id))
        inputs = {'raster': input_path} if input_path is not None else {}
        try:
            result = model_adapters.call_run(module, adapter_model_paths(data), inputs, dict(data.parameters),
                                             adapter_context(data))
            result = model_adapters.normalize(result, input_path)
        except Exception as error:
            raise ValueError('처리 코드 실행 오류 — ' + model_adapters.error_text(error))
        if not result.get('crs') or not result.get('transform'):
            raise ValueError('입력 래스터가 없으면 처리 코드 결과에 crs와 transform을 지정해야 합니다.')
        metadata = result.get('metadata') if isinstance(result.get('metadata'), dict) else {}
        result['metadata'] = {**metadata, 'adapter_id': data.adapter_id}
        bounds = model_adapters.bounds_of(result)
        return result, bounds, CRS.from_user_input(result['crs'])

    def resolve_input(data):
        if data.input_file:
            if not re.fullmatch(r'[a-f0-9]{32}', data.input_file):
                raise ValueError('입력 파일 ID가 올바르지 않습니다.')
            path = directory / ('input_' + data.input_file + '.tif')
            if not path.is_file():
                raise ValueError('업로드한 입력 파일을 찾을 수 없습니다.')
            return path
        if data.input_layer:
            layer = get_layer(data.input_layer)
            if layer['type'] != 'raster':
                raise ValueError('입력 레이어는 래스터여야 합니다.')
            return base / layer['path']
        return None

    def uhi_checkpoints(data):
        import uhi_adapter
        checkpoints = []
        for model_id in [data.model_id, *data.extra_model_ids]:
            path = model_path_for(model_id)
            if model_info(model_id).get('kind') != uhi_adapter.KIND:
                raise ValueError('함께 사용할 모델도 UHI 체크포인트여야 합니다.')
            checkpoint = uhi_adapter.load_checkpoint(path)
            if checkpoint is None:
                raise ValueError('UHI 모델 체크포인트를 읽을 수 없습니다.')
            checkpoints.append(checkpoint)
        return checkpoints

    def compute(data, input_path):
        """Run the model once. Returns (model_output v1.0 result, bounds, crs)."""
        if data.adapter_id:
            return compute_adapter(data, input_path)
        if not data.model_id:
            raise ValueError('모델을 선택하세요.')
        kind = model_info(data.model_id).get('kind')
        if kind == 'file':
            name = model_info(data.model_id).get('filename', '')
            raise ValueError(f'{name}은(는) TorchScript 모델이 아니어서 바로 실행할 수 없습니다. '
                             '모델을 불러오고 추론하는 처리 코드(.py)를 함께 올려 주세요.')
        torch = torch_module()
        model_path = model_path_for(data.model_id)
        if not all(math.isfinite(v) for v in (data.value, data.scale, data.offset)):
            raise ValueError('입력 값은 유한한 수여야 합니다.')
        if kind == 'torchscript' and data.extra_model_ids:
            raise ValueError('TorchScript 모델은 하나만 바로 실행할 수 있습니다. 여러 모델을 함께 쓰려면 처리 코드(.py)를 올려 주세요.')
        if kind == 'uhi_extrapnet':
            import uhi_adapter
            if input_path is None:
                raise ValueError('UHI 모델은 입력 데이터(UHI/NDVI/NDBI 연도별 밴드 GeoTIFF)가 필요합니다.')
            year = data.parameters.get('year')
            if set(data.parameters) - {'year'}:
                raise ValueError('UHI 모델이 지원하지 않는 파라미터: ' +
                                 ', '.join(sorted(set(data.parameters) - {'year'})) + ' (year만 사용)')
            if isinstance(year, bool) or not isinstance(year, (int, float)) or int(year) != year:
                raise ValueError('UHI 모델은 예측 연도 파라미터가 필요합니다. 예: {"year": 2030}')
            checkpoints = uhi_checkpoints(data)
            if len(checkpoints) == 1:   # single model: keep its direction/range messages
                first, last, _ = uhi_adapter.stack_years(input_path)
                if first <= int(year) <= last:
                    result = uhi_adapter.observed_result(input_path, int(year))
                else:
                    result = uhi_adapter.run(checkpoints[0], input_path, data.parameters)
            else:
                result = uhi_adapter.run_any(checkpoints, input_path, int(year))
            result['metadata']['model_id'] = data.model_id
            with rasterio.open(input_path) as source:
                return result, source.bounds, source.crs
        if input_path is not None:
            with rasterio.open(input_path) as source:
                if not data.bands:
                    data.bands = list(range(1, source.count + 1))
                if any(b < 1 or b > source.count for b in data.bands):
                    raise ValueError('입력 밴드 번호가 올바르지 않습니다.')
                if source.width * source.height * len(data.bands) > 16_777_216:
                    raise ValueError('입력 텐서는 최대 16,777,216개 값까지 지원합니다.')
                array = source.read(data.bands, out_dtype='float32', masked=True).filled(0)[None]
                bounds, crs = source.bounds, source.crs
        else:
            if len(data.shape) != 4 or any(v < 1 for v in data.shape) or data.shape[0] != 1 or math.prod(data.shape) > 16_777_216:
                raise ValueError('shape는 [1,C,H,W]이며 최대 16,777,216개 값까지 지원합니다.')
            if data.generator == 'zeros':
                array = np.full(data.shape, data.value, dtype='float32')
            elif data.generator == 'random':
                array = np.random.default_rng(data.seed).random(data.shape, dtype=np.float32)
            else:
                raise ValueError('generator는 zeros 또는 random이어야 합니다.')
            bounds, crs = data.bounds, CRS.from_user_input(data.crs)
        if crs is None or len(bounds) != 4 or not all(math.isfinite(v) for v in bounds) or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            raise ValueError('유효한 CRS와 [minX,minY,maxX,maxY] 범위가 필요합니다.')
        tensor = torch.from_numpy(array * data.scale + data.offset)
        model = torch.jit.load(str(model_path), map_location='cpu').eval()
        with torch.inference_mode():
            result = model(tensor, **data.parameters)
        if data.output_key:
            result = result[data.output_key]
        if data.output_index is not None:
            result = result[data.output_index]
        if not isinstance(result, torch.Tensor):
            raise ValueError('출력 키/인덱스를 지정해 Tensor 출력을 선택하세요.')
        if result.ndim == 4 and result.shape[0] == 1:
            result = result[0]
        if data.output_mode == 'argmax':
            if result.ndim != 3:
                raise ValueError('argmax 출력은 [C,H,W] 텐서가 필요합니다.')
            result = result.argmax(dim=0)
        elif data.output_mode != 'bands':
            raise ValueError('output_mode는 bands 또는 argmax여야 합니다.')
        if result.ndim == 2:
            result = result.unsqueeze(0)
        if result.ndim != 3 or min(result.shape) < 1 or result.numel() > 16_777_216 or result.shape[0] > 256:
            raise ValueError('출력은 [H,W], [C,H,W], [1,C,H,W] 공간 텐서여야 합니다.')
        output = result.detach().cpu().float().numpy()
        if not np.isfinite(output).all():
            raise ValueError('모델 출력에 NaN 또는 무한대가 있습니다.')
        return {
            'api_version': '1.0', 'data': output, 'crs': str(crs),
            'transform': list(from_bounds(*bounds, output.shape[2], output.shape[1]))[:6],
            'band_names': [], 'metadata': {'model_id': data.model_id},
        }, bounds, crs

    def ensure_unique(name):
        if any(row['name'] == name for row in read_rows()):
            raise ValueError('이미 존재하는 레이어 이름입니다.')

    def register(data, result, bounds, crs, path=None, extra=None):
        """Write a model_output v1.0 result as GeoTIFF and register it as a WMS layer."""
        path = path or directory / ('output_' + uuid.uuid4().hex + '.tif')
        layer = {'name': data.name, 'title': data.title or data.name, 'type': 'raster',
                 'path': path.relative_to(base).as_posix(), 'crs': str(crs), 'enabled': True}
        try:
            write_output(path, result)
            with lock:
                ensure_unique(data.name)
                if extra:
                    extra()
                write_rows(read_rows() + [layer_to_row(layer)])
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {'layer': layer, 'wms_url': '/wms?SERVICE=WMS&REQUEST=GetCapabilities',
                'getmap_url': '/wms?SERVICE=WMS&VERSION=1.1.1&REQUEST=GetMap&LAYERS=' + data.name +
                '&SRS=' + str(crs) + '&BBOX=' + ','.join(map(str, bounds)) + '&WIDTH=512&HEIGHT=512&FORMAT=image/png'}

    # ------------------------------------------------------------ dynamic layers
    dynamic_root = directory / 'dynamic'
    compute_lock = threading.Lock()   # one on-demand inference at a time (memory)

    def definition_path(name):
        return dynamic_root / (name + '.json')

    def load_definition(name):
        path = definition_path(name)
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,79}', name) or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    def active_definition(layer):
        """Definition only while the registered layer still points into its own cache folder."""
        definition = load_definition(layer.get('name', ''))
        if definition and layer.get('path', '').startswith(f'data/pytorch/dynamic/{layer["name"]}/'):
            return definition
        return None

    def ensure_value(definition, value):
        folder = dynamic_root / definition['name']
        path = folder / (value_key(value) + '.tif')
        if path.is_file():
            return path
        with compute_lock:
            if path.is_file():
                return path
            data = Inference(**definition['request'])
            data.parameters = {**data.parameters, definition['param']: value}
            result, _, _ = compute(data, base / definition['input_path'] if definition['input_path'] else None)
            folder.mkdir(parents=True, exist_ok=True)
            temporary = folder / (value_key(value) + '.tmp.tif')
            write_output(temporary, result)
            temporary.replace(path)
        return path

    def publish_dynamic(data, input_path):
        if input_path is None and not data.adapter_id:
            raise ValueError('동적 레이어는 입력 데이터가 필요합니다.')
        ensure_unique(data.name)
        spec = None
        if data.adapter_id:
            import model_adapters
            module = model_adapters.load(adapter_path(data.adapter_id))
            try:
                spec = model_adapters.call_dimension(module, adapter_model_paths(data),
                                                     {'raster': input_path} if input_path else {},
                                                     dict(data.parameters), adapter_context(data))
            except Exception as error:
                raise ValueError('처리 코드 dimension() 오류 — ' + model_adapters.error_text(error))
            colormap = model_adapters.colormap(module)
        if spec:
            param, values = spec['param'], spec['values']
            fallback = next((v for v in values if abs(v - spec['default']) < 1e-9), values[0]) \
                if isinstance(spec['default'], (int, float)) and not isinstance(spec['default'], bool) else values[0]
        elif data.adapter_id:
            param = data.dimension_param.strip()
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,40}', param):
                raise ValueError('동적으로 바꿀 파라미터 이름을 입력하세요 (또는 처리 코드에 dimension()을 정의하세요).')
            values = parse_dimension_values(data.dimension_values)
            fallback = values[0]
        elif model_info(data.model_id).get('kind') == 'uhi_extrapnet':
            import uhi_adapter
            param = 'year'
            values = uhi_adapter.available_years(uhi_checkpoints(data), input_path)
            _, last, _ = uhi_adapter.stack_years(input_path)
            future = [v for v in values if v > last]
            fallback = future[min(4, len(future) - 1)] if future else values[-1]
            colormap = uhi_adapter.colormap()
        else:
            param = data.dimension_param.strip()
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,40}', param):
                raise ValueError('동적으로 바꿀 파라미터 이름을 입력하세요. 예: year')
            values = parse_dimension_values(data.dimension_values)
            fallback = values[0]
            colormap = None
        requested = data.parameters.get(param)
        default = next((v for v in values if requested is not None and not isinstance(requested, bool)
                        and isinstance(requested, (int, float)) and abs(v - requested) < 1e-9), fallback)
        request = data.model_dump(exclude={'dynamic', 'dimension_param', 'dimension_values', 'precompute',
                                           'input_file', 'input_layer'})
        request['parameters'] = {**data.parameters, param: default}
        data.parameters = request['parameters']
        result, bounds, crs = compute(data, input_path)
        if colormap is None:   # one fixed colour range for every value, from the default result
            band = result['data'][0] if result['data'].ndim == 3 else result['data']
            finite = band[np.isfinite(band)]
            if result.get('nodata') is not None:
                finite = finite[finite != result['nodata']]
            low, high = (np.percentile(finite, [2, 98]) if finite.size else (0.0, 1.0))
            high = high if high > low else low + 1e-6
            colormap = [{'quantity': float(low), 'color': '#3c6446', 'opacity': 1},
                        {'quantity': float(high), 'color': '#f0e6dc', 'opacity': 1}]
        definition = {'name': data.name,
                      'kind': 'adapter' if data.adapter_id else model_info(data.model_id).get('kind', 'torchscript'),
                      'param': param, 'values': values, 'default': default, 'colormap': colormap,
                      'input_path': input_path.resolve().relative_to(base.resolve()).as_posix() if input_path else None,
                      'request': request}
        folder = dynamic_root / data.name
        if folder.exists():   # leftovers of a deleted layer with the same name
            import shutil
            shutil.rmtree(folder)
        folder.mkdir(parents=True)

        def save_definition():
            definition_path(data.name).write_text(json.dumps(definition, ensure_ascii=False), encoding='utf-8')
        try:
            response = register(data, result, bounds, crs, path=folder / (value_key(default) + '.tif'),
                                extra=save_definition)
        except BaseException:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
            raise
        response['dimension'] = {'name': param, 'wms_param': 'TIME' if param == 'year' else 'DIM_' + param.upper(),
                                 'extent': dimension_extent(values), 'default': default}
        response['getmap_url'] += f"&{response['dimension']['wms_param']}={default}"
        if data.precompute:
            start_precompute(definition)
            response['precompute'] = len(values)
        return response

    def start_precompute(definition):
        def worker():
            for value in definition['values']:
                prefix = f'data/pytorch/dynamic/{definition["name"]}/'
                if not any(row.get('name') == definition['name'] and (row.get('path') or '').startswith(prefix)
                           for row in read_rows()):   # layer was deleted
                    return
                try:
                    ensure_value(definition, value)
                except Exception as error:
                    print(f'[PYTORCH DYNAMIC] {definition["name"]} {definition["param"]}={value}: {error}')
        threading.Thread(target=worker, name=f'dynamic-{definition["name"]}', daemon=True).start()

    def resolve_dimension(layer, query):
        """Return the layer pointing at the GeoTIFF for the requested TIME / DIM_<param> value."""
        definition = active_definition(layer)
        if not definition:
            return layer
        layer = {**layer, '_sld_colormap': definition['colormap']}
        param = definition['param']
        raw = (query.get('TIME') if param == 'year' else None) or query.get('DIM_' + param.upper()) or query.get(param.upper())
        if not raw or str(raw).lower() == 'current':
            return layer
        raw = str(raw).split('/')[0].split(',')[0].strip()
        values = definition['values']
        if param == 'year':
            match = re.match(r'(-?\d{1,4})', raw)   # 2030, 2030-01-01, 2030-01-01T00:00:00Z
            value = int(match.group(1)) if match else None
        else:
            try:
                value = float(raw)
            except ValueError:
                value = None
        chosen = next((v for v in values if value is not None and abs(v - value) < 1e-9), None)
        if chosen is None:
            raise ValueError(f'{param}={raw} 값은 제공 범위가 아닙니다. 가능한 값: {dimension_extent(values)}')
        if chosen == definition['default']:
            return layer
        path = ensure_value(definition, chosen)
        return {**layer, 'path': path.relative_to(base).as_posix()}

    def dimension_xml(layer):
        definition = active_definition(layer)
        if not definition:
            return ''
        if definition['param'] == 'year':
            return (f'<Dimension name="time" units="ISO8601" default="{definition["default"]}" nearestValue="0">'
                    f'{dimension_extent(definition["values"])}</Dimension>')
        name = html.escape(definition['param'].lower())
        return (f'<Dimension name="{name}" units="" default="{definition["default"]}" nearestValue="0">'
                f'{dimension_extent(definition["values"])}</Dimension>')

    router.resolve_dimension = resolve_dimension
    router.dimension_xml = dimension_xml

    @router.get('/api/pytorch/dynamic/{name}')
    def dynamic_info(name: str):
        definition = load_definition(name)
        if not definition:
            raise HTTPException(404, '동적 레이어가 아닙니다.')
        folder = dynamic_root / name
        ready = [v for v in definition['values'] if (folder / (value_key(v) + '.tif')).is_file()]
        return {'name': name, 'param': definition['param'], 'extent': dimension_extent(definition['values']),
                'default': definition['default'], 'values': definition['values'],
                'computed': len(ready), 'total': len(definition['values'])}

    @router.post('/api/pytorch/publish', status_code=201)
    def publish(data: Inference):
        if not inference_lock.acquire(blocking=False):
            raise HTTPException(409, '다른 모델을 실행 중입니다. 완료 후 다시 시도하세요.')
        try:
            input_path = resolve_input(data)
            if data.dynamic:
                return publish_dynamic(data, input_path)
            result, bounds, crs = compute(data, input_path)
            return register(data, result, bounds, crs)
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(400, str(error))
        finally:
            inference_lock.release()

    @router.get('/admin/layers/pytorch', response_class=HTMLResponse)
    def page():
        return (base / 'pytorch_admin.html').read_text(encoding='utf-8')

    return router
