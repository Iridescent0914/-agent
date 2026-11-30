from io import BytesIO

from PIL import Image
import pytest

from app.core.config import get_settings
from app.services.recognition_workflow import normalize_image
from app.services.submission_workflow import GradingValidation


def encode(image, fmt='PNG', **kwargs):
    output = BytesIO()
    image.save(output, format=fmt, **kwargs)
    return output.getvalue()


def test_wps_small_file_with_32_million_pixels_is_resized_with_preserved_aspect_ratio():
    with Image.new('RGB', (4760, 6735), 'white') as original:
        data = encode(original)
    assert len(data) < 250_000  # File size alone did not explain the old rejection.
    result, mime, width, height = normalize_image(data)
    assert mime == 'image/jpeg'
    assert width * height <= get_settings().recognition_max_pixels
    assert abs(width / height - 4760 / 6735) < .001
    with Image.open(BytesIO(result)) as decoded:
        assert decoded.size == (width, height) and decoded.mode == 'RGB'


@pytest.mark.parametrize('mode', ['RGBA', 'LA', 'P'])
def test_transparent_wps_page_is_white_and_ink_remains_visible(mode):
    original = Image.new('RGBA', (100, 150), (0, 0, 0, 0))
    for y in range(30, 60):
        for x in range(20, 50):
            original.putpixel((x, y), (0, 0, 0, 255))
    original = original.convert(mode)
    result, _, _, _ = normalize_image(encode(original))
    with Image.open(BytesIO(result)) as decoded:
        assert min(decoded.getpixel((0, 0))) > 245
        assert max(decoded.getpixel((35, 45))) < 10


def test_resource_limits_and_corrupt_files_remain_specific(monkeypatch):
    monkeypatch.setattr(get_settings(), 'recognition_max_pixels', 1000)
    with pytest.raises(GradingValidation, match='分辨率.*安全上限'):
        normalize_image(encode(Image.new('RGB', (100, 150), 'white')))
    with pytest.raises(GradingValidation, match='无法解码'):
        normalize_image(b'not a PNG')
    with pytest.raises(GradingValidation, match='只支持'):
        normalize_image(encode(Image.new('RGB', (10, 10)), 'GIF'))
