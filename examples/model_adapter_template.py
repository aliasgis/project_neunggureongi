"""처리 코드(어댑터) 템플릿 — 모델 출력 규약 v1.0

PyTorch → WMS 화면에서 이 파일을 "처리 코드(.py)"로, 가중치 파일(.pth/.pt/.ckpt …)을
"모델 파일"로 함께 올리면 됩니다. 서버는 run()을 호출하고, 반환값을 검증해
GeoTIFF로 저장한 뒤 WMS 레이어로 등록합니다.

※ 이 파일은 예제입니다. 아래 Net 클래스와 전처리를 자기 모델에 맞게 고쳐야 합니다.
※ TorchScript 모델과 uhi_web 체크포인트(model_future.pt / model_past.pt)는
  처리 코드 없이 올리면 바로 실행됩니다. 이 템플릿을 함께 올리지 마세요.

필수
  run(*, model_paths, inputs, parameters, context) -> 배열 또는 dict

  model_paths : {이름: Path}  올린 모델 파일. 이름은 파일명에서 확장자를 뺀 것
                (model_future.pt -> "model_future"). "model"은 첫 번째 파일의 별칭.
  inputs      : {"raster": Path}  입력 GeoTIFF (입력을 안 올렸으면 빈 dict)
  parameters  : 화면의 "모델 파라미터" JSON. 동적 레이어면 요청마다 값이 바뀜
                (예: WMS …&TIME=2033 -> parameters["year"] == 2033)
  context     : {"device": "cpu", "work_dir": 임시 작업 폴더, "api_version": "1.0"}

반환
  · 입력과 같은 격자라면 numpy 배열(또는 torch Tensor)만 반환해도 됩니다.
    [H,W] 또는 [밴드,H,W]. 좌표계·격자는 입력에서 자동으로 채웁니다.
    NaN은 nodata(-9999)로 저장됩니다.
  · 밴드 이름·메타데이터·다른 격자가 필요하면 dict로 반환합니다:
    {"data": 배열, "crs": "EPSG:5186", "transform": [a,b,c,d,e,f],
     "nodata": -9999.0, "band_names": [...], "metadata": {...}}
    (자세한 규칙은 MODEL_OUTPUT_CONTRACT.md)
  · WMS 지도에는 첫 번째 밴드가 표시됩니다.

선택
  TITLE       화면에 보일 이름
  PARAMETERS  기본 파라미터 (화면에 미리 채워짐)
  COLORMAP    모든 연도/값에 같은 색 범위를 쓰는 고정 색상표
  dimension() 동적 레이어에서 허용할 값 목록을 코드가 직접 정함
              (없으면 화면에서 파라미터 이름과 범위를 입력)

주의: 이 코드는 서버 권한으로 실행됩니다. 신뢰하는 코드만 올리세요.
모듈은 한 번 불러온 뒤 계속 재사용되므로, 모델은 아래처럼 전역 캐시에 두면
동적 레이어에서 매번 다시 읽지 않습니다.
"""
import numpy as np
import rasterio
import torch
import torch.nn as nn

TITLE = '예제: state_dict 분할/회귀 모델'
PARAMETERS = {'threshold': 0.5}

# 고정 색상표 (선택). 없으면 기본값 결과의 2~98% 범위로 고정됩니다.
COLORMAP = [
    {'quantity': 0.0, 'color': '#2c7bb6', 'opacity': 0.9},
    {'quantity': 0.5, 'color': '#ffffbf', 'opacity': 0.9},
    {'quantity': 1.0, 'color': '#d7191c', 'opacity': 0.9},
]


# 1) 학습할 때 쓴 모델 클래스를 그대로 붙여 넣습니다.
class Net(nn.Module):
    def __init__(self, in_channels=1, out_channels=1):
        super().__init__()
        self.body = nn.Sequential(
            nn.Conv2d(in_channels, 16, 3, padding=1), nn.ReLU(),
            nn.Conv2d(16, out_channels, 1),
        )

    def forward(self, x):
        return torch.sigmoid(self.body(x))


_MODELS = {}


def read_checkpoint(path):
    """pickle 코드를 실행하지 않고(weights_only=True) 읽습니다. 체크포인트에 흔히 들어 있는
    numpy 배열(정규화 평균·표준편차 등)은 허용합니다."""
    try:
        from numpy._core.multiarray import _reconstruct
    except ImportError:                    # NumPy 1.x
        from numpy.core.multiarray import _reconstruct
    allowed = [_reconstruct, np.ndarray, np.dtype, type(np.dtype('float32'))]
    with torch.serialization.safe_globals(allowed):
        return torch.load(path, map_location='cpu', weights_only=True)
    # 신뢰하는 파일인데도 읽히지 않으면 마지막 수단으로:
    # return torch.load(path, map_location='cpu', weights_only=False)


def load_model(path):
    """가중치를 한 번만 읽어 재사용합니다."""
    if path not in _MODELS:
        state = read_checkpoint(path)
        if isinstance(state, dict):        # 체크포인트 dict 안의 state_dict 꺼내기
            for key in ('state_dict', 'model_state_dict', 'model', 'net'):
                if isinstance(state.get(key), dict):
                    state = state[key]
                    break
        if not isinstance(state, dict) or not all(hasattr(v, 'shape') for v in state.values()):
            keys = list(state)[:8] if isinstance(state, dict) else type(state).__name__
            raise ValueError(f'state_dict를 찾지 못했습니다 (파일 내용: {keys}). load_model()을 '
                             '체크포인트 구조에 맞게 고치세요. uhi_web 체크포인트나 TorchScript 모델은 '
                             '처리 코드 없이 올리면 바로 실행됩니다.')
        model = Net()                      # ← 학습 코드의 모델 클래스로 바꾸세요
        try:
            model.load_state_dict(state)
        except RuntimeError as error:
            raise ValueError('가중치가 Net 구조와 맞지 않습니다. 템플릿의 Net을 학습할 때 쓴 모델 '
                             '클래스로 바꾸세요. (' + str(error).splitlines()[0] + ')') from None
        _MODELS[path] = model.eval()
    return _MODELS[path]


def run(*, model_paths, inputs, parameters, context):
    model = load_model(str(model_paths['model']))

    # 2) 전처리: 입력 래스터 읽기 + 학습 때와 같은 정규화
    with rasterio.open(inputs['raster']) as source:
        data = source.read(1, masked=True).astype('float32')
    valid = ~np.ma.getmaskarray(data)
    x = data.filled(0)
    x = (x - x[valid].mean()) / (x[valid].std() + 1e-6)

    # 3) 추론
    with torch.inference_mode():
        y = model(torch.from_numpy(x)[None, None])[0, 0].numpy()

    # 4) 후처리: 파라미터 사용 예 + 결측 영역 제외
    y = np.where(y >= float(parameters.get('threshold', 0.5)), y, 0).astype('float32')
    y[~valid] = np.nan
    return y            # 입력과 같은 격자 → 배열만 반환


# 5) (선택) 동적 레이어에서 허용할 값. WMS 요청의 TIME(=year) 또는 DIM_<이름>으로 바뀝니다.
# def dimension(*, model_paths, inputs, parameters, context):
#     return {'param': 'threshold', 'values': [0.3, 0.5, 0.7], 'default': 0.5}
