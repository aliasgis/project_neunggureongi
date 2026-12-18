# 모델 처리 코드 및 출력 규약 v1.0

이 규약은 Python 전처리·추론 코드와 WMS 서버 사이의 경계입니다. 코드는 결과 배열과 공간 정보를 반환하고, 서버는 검증 → GeoTIFF 저장 → 레이어 등록을 담당합니다. 레이어 이름·제목·저장 경로는 서버 요청에서 지정합니다.

현재 구현 범위: TorchScript 직접 실행, 내장 UHI 체크포인트 로더(`uhi_adapter.py`), 그리고 **처리 코드(.py) 업로드**(`model_adapters.py`)가 모두 이 출력 규약을 사용합니다. 관리 화면(`/admin/layers/pytorch`)에서 모델 파일(형식 무관, 여러 개 가능)과 처리 코드를 함께 올리면 서버가 `run()`을 호출하고 결과를 GeoTIFF·WMS 레이어로 등록합니다. 동적 레이어로 등록하면 WMS 요청의 `TIME`(파라미터가 `year`일 때) 또는 `DIM_<이름>` 값이 `parameters`로 전달됩니다. 작성 예는 `examples/model_adapter_template.py`를 참조하세요.

### 처리 코드 편의 규칙

- `run()`은 입력과 같은 격자라면 NumPy 배열(또는 torch Tensor)만 반환해도 됩니다. `crs`·`transform`은 입력 래스터에서 채우고, NaN이 있으면 `nodata=-9999`를 씁니다. dict를 반환할 때도 `crs`·`transform`을 생략하면 같은 방식으로 채웁니다.
- `model_paths` 키는 업로드한 파일명에서 확장자를 뺀 이름입니다(`model_future.pt` → `model_future`). `model`은 첫 번째 파일의 별칭입니다.
- 선택 속성: `TITLE`(화면 표시 이름), `PARAMETERS`(기본 파라미터), `COLORMAP`(모든 값에 같은 색 범위), `dimension(*, model_paths, inputs, parameters, context)` → `{"param", "values", "default"}`(동적 레이어의 허용 값).
- 모듈은 한 번 불러온 뒤 재사용합니다(파일이 바뀌면 다시 불러옴). 모델·입력은 모듈 전역 캐시에 두면 동적 레이어 요청마다 다시 읽지 않습니다.

## Python 진입점

```python
API_VERSION = "1.0"

def run(*, model_paths, inputs, parameters, context):
    # 전처리, 모델 로드, 추론, 역정규화를 수행합니다.
    return {
        "api_version": "1.0",
        "data": prediction,           # numpy.ndarray
        "crs": "EPSG:4326",
        "transform": [0.01, 0, 126, 0, -0.01, 34],
        "nodata": -9999.0,
        "band_names": ["UHI"],
        "metadata": {"year": 2030, "unit": "degC"},
    }
```

| 인자 | 의미 |
| --- | --- |
| `model_paths` | 서버가 해석한 모델 이름 → 로컬 Path 사전. UHI 예: `future`, `past` |
| `inputs` | 서버가 해석한 입력 이름 → 로컬 Path 사전. 예: `raster` |
| `parameters` | 사용자가 지정한 JSON 객체. 예: `{"year":2030}` |
| `context` | 서버 실행 정보 사전. v1 예약 키: `device="cpu"`. 코드에서 변경하지 않습니다. |

모든 경로는 서버가 업로드 ID나 레이어 ID에서 해석합니다. 임의 경로를 사용자 파라미터로 받아 열지 않습니다. 실행마다 모델을 학습하지 않으며, 입력 파일·원본 모델·레이어 목록은 코드가 수정하지 않습니다. 실패 시 예외를 발생시킵니다. 서버는 결과를 등록하지 않고 오류를 반환합니다.

## 출력 필드

| 필드 | 필수 | 규칙 |
| --- | --- | --- |
| `api_version` | 예 | 문자열 `"1.0"` |
| `data` | 예 | 정수/실수 NumPy 배열 `[H,W]` 또는 `[bands,H,W]`. 서버가 float32로 저장 |
| `crs` | 예 | Rasterio가 해석할 수 있는 CRS 문자열. EPSG 또는 WKT 권장 |
| `transform` | 예 | Affine 계수 `[a,b,c,d,e,f]`. 유한한 숫자 6개, 역변환 가능 |
| `nodata` | 아니오 | float32 범위의 유한한 숫자. 생략하면 결측 없음 |
| `band_names` | 아니오 | 생략/빈 목록 또는 밴드 수와 같은 길이의 비어 있지 않은 문자열 목록 |
| `metadata` | 아니오 | 문자열 키를 가진 JSON 객체. 최대 64KiB. NaN/Infinity 불가 |

알 수 없는 출력 필드는 오류입니다. Tensor는 `detach().cpu().float().numpy()`로 변환하고 배치 축을 제거합니다. 최대 256밴드, 총 16,777,216개 값을 허용합니다. 무한대와 float32 범위 초과 값은 오류입니다. NaN은 `nodata`를 지정한 경우 해당 값으로 변환합니다. nodata와 같은 유효값은 구별할 수 없으므로 데이터와 겹치지 않는 값을 사용합니다.

`transform`은 GDAL GeoTransform 순서와 다릅니다. 픽셀 열·행에 대해 `x=a*col+b*row+c`, `y=d*col+e*row+f`입니다. 픽셀 좌상단 모서리를 기준으로 하며 중심은 `col+0.5, row+0.5`입니다. 입력과 같은 격자는 `list(source.transform)[:6]`을 반환합니다. 출력 크기·범위가 바뀌면 출력 격자에 맞게 새 transform을 계산해야 합니다. 좌표계를 단순히 다른 EPSG 문자열로 바꾸면 재투영되지 않습니다.

밴드 이름과 메타데이터는 GeoTIFF 설명/태그에 보존합니다. 현재 WMS 기본 렌더러는 첫 번째 밴드를 표시합니다. 다른 변수를 각각 지도에 표시하려면 각각 별도 출력/레이어로 등록해야 합니다. v1의 한 번 호출은 GeoTIFF 한 개를 반환하며 여러 파일·JSON 전용 출력은 지원하지 않습니다.

## UHI 모델 적용

`model_future.pt`, `model_past.pt`는 `uhi_st_model.py`의 전처리·모델 구조·앙상블 추론을 감싼 어댑터가 필요합니다. 원본 시계열 GeoTIFF를 읽고 예측 연도를 검증한 후, 해당 방향 모델로 추론하고 역정규화한 실제 단위의 결과를 반환합니다. `.pt`를 TorchScript 예제 로더에 그대로 전달하지 않습니다.

권장 밴드 순서:

```python
output = np.concatenate([mean, std], axis=0)  # 각각 [3,H,W]
result = {
    "api_version": "1.0",
    "data": output.astype("float32"),
    "crs": source_crs,
    "transform": list(source_transform)[:6],
    "nodata": -9999.0,
    "band_names": ["UHI", "NDVI", "NDBI", "UHI_std", "NDVI_std", "NDBI_std"],
    "metadata": {"year": target_year, "direction": "future", "uncertainty": "ensemble_std"},
}
```

예측 연도는 모델의 학습 방향·`H_max` 범위와 대조합니다. 분석 영역 밖은 NaN으로 두고 nodata로 저장합니다. UHI·NDVI·NDBI는 서로 단위가 다르므로 밴드별 단위가 필요하면 `metadata`에 명시합니다.

UHI 체크포인트는 내장 로더가 자동으로 인식하므로 처리 코드 없이 실행됩니다. uhi_web의 `uhi_st_model.py`를 그대로 import하는 처리 코드로도 같은 결과(차이 0)를 얻을 수 있습니다.

실행 예제 인터페이스는 `examples/model_adapter_template.py`, 검증·저장은 `model_output.validate_output`, `model_output.write_output`을 참조하세요. 업로드한 Python은 서버 권한으로 실행되며 관리자 로그인 아래에서만 등록할 수 있습니다. 신뢰하는 코드만 올리세요.
