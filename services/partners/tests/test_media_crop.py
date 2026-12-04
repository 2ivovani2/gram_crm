import json
import subprocess

import pytest
from fastapi import HTTPException
from test_media import admin

from gramly_partners import media


@pytest.mark.parametrize("raw", ['{}', 'null', '[]', '{"x":true,"y":0,"zoom":1}',
                                  '{"x":0,"y":0,"zoom":0}', '{"x":0,"y":2,"zoom":1}',
                                  '{"x":NaN,"y":0,"zoom":1}', '{"x":0,"y":0,"zoom":5}',
                                  '{"x":0,"y":0,"zoom":1,"filter":"bad"}', 'x' * 129])
def test_crop_rejects_invalid_input(raw):
    with pytest.raises(HTTPException) as error:
        media.circle_crop(raw)
    assert error.value.status_code == 422


async def test_manual_crop_forces_encoding_and_removes_baked_black_border(tmp_path):
    source, output = tmp_path / "original.mp4", tmp_path / "result.mp4"
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'color=black:s=160x80:r=2:d=1,drawbox=x=80:y=0:w=80:h=80:color=red:t=fill',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(source)], check=True, capture_output=True)
    converted, duration, trimmed = await media.normalize_circle(str(source), str(output), source.stat().st_size,
                                                               1024 * 1024, {"x": 1, "y": .5, "zoom": 2})
    assert converted and not trimmed and duration == pytest.approx(1)
    video, _, _ = await media.video_info(str(output))
    assert video['width'] == video['height'] == 40
    frame = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(output), '-frames:v', '1',
                                     '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
    assert len(frame) == 40 * 40 * 3
    assert all(r > 200 and g < 40 and b < 40 for r, g, b in zip(frame[::3], frame[1::3], frame[2::3], strict=True))
    # An already square, compatible video must still be reframed when the user zooms.
    assert (await media.normalize_circle(str(output), str(tmp_path / 'smaller.mp4'), output.stat().st_size,
                                         1024 * 1024, {"x": .5, "y": .5, "zoom": 2}))[0]


async def test_crop_is_part_of_upload_idempotency(client, monkeypatch):
    class Storage:
        uploads = 0
        def upload_fileobj(self, *args, **kwargs):
            self.uploads += 1
        def close(self):
            pass
    store = Storage()
    calls = []
    async def normalize(*args, crop=None):
        calls.append(crop)
        return False, 1, False
    monkeypatch.setattr(media, 'storage', lambda _: store)
    monkeypatch.setattr(media, 'normalize_circle', normalize)
    files = {'file': ('local.mp4', b'synthetic-only', 'video/mp4')}
    crop = {'x': .25, 'y': 1, 'zoom': 2}
    url = '/api/admin/v1/partners/media?kind=circle'
    params = {'kind': 'circle', 'crop': json.dumps(crop)}
    first = await client.post(url, params=params, files=files, headers=admin())
    assert first.status_code == 200, first.text
    assert (await client.post(url, params=params, files=files, headers=admin())).json() == first.json()
    assert (await client.post(url, params={**params, 'crop': json.dumps({**crop, 'zoom': 3})}, files=files, headers=admin())).status_code == 409
    assert calls == [crop] and store.uploads == 2
    assert (await client.post('/api/admin/v1/partners/media', params={**params, 'kind': 'photo'}, files=files, headers=admin())).status_code == 422


async def test_auto_bounds_and_rotation_remove_letterbox_and_preserve_original(tmp_path):
    source = tmp_path / 'letterbox.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        'color=red:s=80x120:r=4:d=2,pad=160:160:40:20:black', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
        str(source)], check=True, capture_output=True)
    before = source.read_bytes()
    bounds = await media.content_bounds(str(source))
    assert bounds == {'x': .25, 'y': .125, 'width': .5, 'height': .75}
    for rotation in (0, 90, 180, 270):
        output = tmp_path / f'rotated-{rotation}.mp4'
        crop = {'x': .5, 'y': .5, 'zoom': 1, 'mode': 'auto', 'rotation': rotation, 'bounds': bounds}
        assert (await media.normalize_circle(str(source), str(output), len(before), 1024*1024, crop))[0]
        video, _, _ = await media.video_info(str(output))
        assert video['width'] == video['height'] == 80
        frame = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(output), '-frames:v', '1',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
        assert all(r > 200 and g < 40 and b < 40 for r,g,b in zip(frame[::3],frame[1::3],frame[2::3],strict=True))
    assert source.read_bytes() == before


@pytest.mark.parametrize('rotation,x,y', [(0,1,.5),(90,.5,1),(180,0,.5),(270,.5,0)])
async def test_manual_selection_rotates_with_the_image(tmp_path, rotation, x, y):
    source, output = tmp_path / 'halves.mp4', tmp_path / 'selected.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',
        'color=blue:s=160x80:r=2:d=1,drawbox=x=80:y=0:w=80:h=80:color=red:t=fill',
        '-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True,capture_output=True)
    await media.normalize_circle(str(source),str(output),source.stat().st_size,1024*1024,
                                 {'x':x,'y':y,'zoom':1,'rotation':rotation})
    frame=subprocess.check_output(['ffmpeg','-v','error','-i',str(output),'-frames:v','1',
                                   '-f','rawvideo','-pix_fmt','rgb24','-'])
    assert all(r>200 and g<40 and b<40 for r,g,b in zip(frame[::3],frame[1::3],frame[2::3],strict=True))
