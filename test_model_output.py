"""Output contract validation and real GeoTIFF round-trip checks."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import rasterio
from model_output import validate_output, write_output


class OutputContractTests(unittest.TestCase):
    def result(self, **changes):
        return dict(api_version='1.0', data=np.ones((2,3,4), dtype='float32'),
                    crs='EPSG:4326', transform=[0.1,0,126,0,-0.1,34],
                    band_names=['UHI','UHI_std'], metadata={'year':2030}, **changes)

    def test_round_trip_preserves_grid_and_metadata(self):
        result = self.result(nodata=-9999)
        result['data'][0,0,0] = np.nan
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'output.tif'
            write_output(path, result)
            with rasterio.open(path) as src:
                self.assertEqual(src.count, 2)
                self.assertEqual(src.descriptions, ('UHI','UHI_std'))
                self.assertEqual(src.nodata, -9999)
                self.assertEqual(src.read()[0,0,0], -9999)
                self.assertAlmostEqual(src.transform.a, .1)
                self.assertEqual(src.crs.to_epsg(),4326)
                self.assertEqual(src.tags()['model_metadata'], '{"year": 2030}')
            self.assertTrue(np.isnan(result['data'][0,0,0]))

    def test_single_band(self):
        result = self.result()
        result.update(data=np.ones((3,4)), band_names=['UHI'])
        self.assertEqual(validate_output(result)['data'].shape, (1,3,4))

    def test_invalid_outputs_rejected_before_file_creation(self):
        cases = [
            {'api_version':'2.0'}, {'crs':''}, {'crs':'not-a-crs'},
            {'transform':[1,0,0,0,0,0]}, {'transform':[1,2]},
            {'transform':[1,0,0,0,float('inf'),0]},
            {'data':np.ones((1,2,3,4))}, {'data':np.ones((2,3,4),dtype=complex)},
            {'data':np.full((2,3,4),np.nan)}, {'data':np.full((2,3,4),np.inf)},
            {'data':np.full((2,3,4),1e100)}, {'band_names':['only_one']},
            {'metadata':{'bad':float('nan')}}, {'metadata':{'bad':object()}},
            {'nodata':float('nan')}, {'unexpected':True},
        ]
        with tempfile.TemporaryDirectory() as root:
            for changes in cases:
                with self.subTest(changes=changes):
                    result = self.result(); result.update(changes)
                    path = Path(root)/'invalid.tif'
                    with self.assertRaises((ValueError, rasterio.errors.CRSError)):
                        write_output(path,result)
                    self.assertFalse(path.exists())

if __name__ == '__main__':
    unittest.main()
