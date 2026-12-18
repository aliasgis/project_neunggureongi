import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import nullcontext
from types import SimpleNamespace
import numpy as np
import rasterio
from fastapi import HTTPException
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from pytorch_service import Inference, create_router

class Tensor:
    def __init__(self, array): self.array = np.asarray(array)
    @property
    def ndim(self): return self.array.ndim
    @property
    def shape(self): return self.array.shape
    def __getitem__(self, key): return Tensor(self.array[key])
    def argmax(self, dim): return Tensor(self.array.argmax(axis=dim))
    def unsqueeze(self, dim): return Tensor(np.expand_dims(self.array, dim))
    def numel(self): return self.array.size
    def detach(self): return self
    def cpu(self): return self
    def float(self): return self
    def numpy(self): return self.array

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.rows = []
        self.router = create_router(self.base, {}, lambda n: {}, lambda: self.rows,
                                    lambda rows: self.rows.extend(rows), lambda x: x, threading.RLock())
        self.publish = next(r.endpoint for r in self.router.routes if r.path.endswith('/publish'))
        self.model_id = 'a' * 32
        (self.base / 'data/pytorch' / (self.model_id + '.pt')).touch()
        model = SimpleNamespace(eval=lambda: lambda tensor, **kw: Tensor(tensor.array + kw.get('bias', 0)))
        self.torch = SimpleNamespace(Tensor=Tensor, from_numpy=Tensor, jit=SimpleNamespace(load=lambda *a, **k: model), inference_mode=nullcontext)
    def tearDown(self): self.tmp.cleanup()
    def run_model(self, **kw):
        with patch.dict('sys.modules', {'torch': self.torch}):
            return self.publish(Inference(model_id=self.model_id, name='prediction', **kw))
    def test_geotiff_and_registration(self):
        result = self.run_model(shape=[1,1,4,5], value=2, parameters={'bias': 3})
        with rasterio.open(self.base / result['layer']['path']) as src:
            self.assertEqual(src.shape, (4,5))
            self.assertEqual(src.crs.to_epsg(), 4326)
            self.assertTrue(np.all(src.read() == 5))
            self.assertEqual(tuple(src.bounds), (126,33,127,34))
        self.assertEqual(self.rows[0]['name'], 'prediction')
        self.assertIn('REQUEST=GetMap', result['getmap_url'])
    def test_bad_shape_does_not_publish(self):
        with self.assertRaises(HTTPException): self.run_model(shape=[2,1,4,5])
        self.assertFalse(self.rows)
    def test_duplicate_removes_new_file(self):
        self.run_model()
        with self.assertRaises(HTTPException): self.run_model()
        self.assertEqual(len(list((self.base/'data/pytorch').glob('output_*.tif'))), 1)
    def test_bad_bounds(self):
        with self.assertRaises(HTTPException): self.run_model(bounds=[127,33,126,34])
    def test_argmax(self):
        result = self.run_model(shape=[1,3,4,5], output_mode='argmax')
        with rasterio.open(self.base/result['layer']['path']) as src:
            self.assertEqual(src.count, 1)
            self.assertTrue(np.all(src.read() == 0))

ADAPTER = '''
import numpy as np, rasterio
TITLE = 'test adapter'
PARAMETERS = {'gain': 2}
def run(*, model_paths, inputs, parameters, context):
    weights = float(model_paths['model'].read_text())          # any file format
    assert set(model_paths) >= {'model', 'weights'}
    with rasterio.open(inputs['raster']) as src:
        x = src.read(1).astype('float32')
    if parameters.get('fail'):
        raise ValueError('boom')
    return x * weights * parameters.get('gain', 1)            # plain array, same grid
def dimension(*, model_paths, inputs, parameters, context):
    return {'param': 'gain', 'values': [1, 2, 3], 'default': 2}
'''


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.rows = []
        directory = self.base / 'data' / 'pytorch'
        self.router = create_router(self.base, {}, lambda n: {}, lambda: list(self.rows),
                                    lambda rows: self.rows.__setitem__(slice(None), rows), lambda x: x,
                                    threading.RLock())
        self.publish = next(r.endpoint for r in self.router.routes if r.path.endswith('/publish'))
        self.adapter_id, self.model_id, self.input_id = 'b' * 32, 'c' * 32, 'd' * 32
        (directory / 'adapters').mkdir()
        (directory / 'adapters' / (self.adapter_id + '.py')).write_text(ADAPTER, encoding='utf-8')
        (directory / 'files' / self.model_id).mkdir(parents=True)
        (directory / 'files' / self.model_id / 'weights.txt').write_text('1.5')
        (directory / (self.model_id + '.json')).write_text('{"kind": "file", "filename": "weights.txt"}')
        with rasterio.open(directory / ('input_' + self.input_id + '.tif'), 'w', driver='GTiff', width=5, height=4,
                           count=1, dtype='float32', crs='EPSG:5186',
                           transform=rasterio.transform.from_bounds(200000, 500000, 200050, 500040, 5, 4)) as dst:
            dst.write(np.full((1, 4, 5), 2, 'float32'))

    def tearDown(self): self.tmp.cleanup()

    def run_adapter(self, **kw):
        return self.publish(Inference(model_id=self.model_id, adapter_id=self.adapter_id, input_file=self.input_id,
                                      name=kw.pop('name', 'adapted'), **kw))

    def test_array_result_gets_input_grid(self):
        result = self.run_adapter(parameters={'gain': 2})
        with rasterio.open(self.base / result['layer']['path']) as src:
            self.assertEqual(src.crs.to_epsg(), 5186)
            self.assertEqual(tuple(src.bounds), (200000, 500000, 200050, 500040))
            self.assertTrue(np.all(src.read() == 6))   # 2 * 1.5 * 2
        self.assertEqual(self.rows[0]['name'], 'adapted')

    def test_adapter_error_reports_line(self):
        with self.assertRaises(HTTPException) as caught:
            self.run_adapter(parameters={'fail': True})
        self.assertIn('boom', caught.exception.detail)
        self.assertIn('행', caught.exception.detail)
        self.assertFalse(self.rows)

    def test_file_model_without_adapter_is_rejected(self):
        with self.assertRaises(HTTPException) as caught:
            self.publish(Inference(model_id=self.model_id, input_file=self.input_id, name='x'))
        self.assertIn('처리 코드', caught.exception.detail)

    def test_dynamic_dimension_from_adapter(self):
        result = self.run_adapter(name='dyn', dynamic=True, parameters={})
        self.assertEqual(result['dimension']['name'], 'gain')
        self.assertEqual(result['dimension']['default'], 2)
        layer = dict(result['layer'])
        resolved = self.router.resolve_dimension(layer, {'DIM_GAIN': '3'})
        with rasterio.open(self.base / resolved['path']) as src:
            self.assertTrue(np.all(src.read() == 9))   # 2 * 1.5 * 3
        with self.assertRaises(ValueError):
            self.router.resolve_dimension(layer, {'DIM_GAIN': '7'})
        self.assertIn('<Dimension name="gain"', self.router.dimension_xml(layer))


if __name__ == '__main__': unittest.main()
