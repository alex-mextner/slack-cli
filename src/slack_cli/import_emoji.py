"""Verify custom emoji images and materialize native aliases."""
from __future__ import annotations
import hashlib
import io
import re
import warnings
from .archive_input import read_json, safe_member
from .migration_common import require

LIMIT = 512*1024

def _image(data):
    from PIL import Image
    require(0 < len(data) <= LIMIT,'emoji_size_limit')
    with warnings.catch_warnings():
        warnings.simplefilter('error',Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as picture:
            require(picture.format in ('PNG','GIF','JPEG'),'emoji_image_format')
            picture.verify()
        with Image.open(io.BytesIO(data)) as picture:
            frames = getattr(picture,'n_frames',1)
            require(0 < frames <= 256,'emoji_frame_limit')
            pixels = 0
            for frame in range(frames):
                picture.seek(frame)
                require(0 < picture.width <= 1024 and 0 < picture.height <= 1024,'emoji_dimension_limit')
                pixels += picture.width*picture.height
                require(pixels <= 16*1024*1024,'emoji_pixel_limit')
                picture.load()

def _resolve(name,rows):
    seen = set()
    while name in rows and rows[name].get('alias'):
        require(name not in seen,'emoji_alias_cycle')
        seen.add(name); name = rows[name]['alias']
    return name

def emoji_assets(archive):
    document = read_json(archive.zip,'emoji.json',{'emoji':[]})
    rows = {}
    for row in document.get('emoji',[]):
        name = row.get('name','')
        require(re.fullmatch(r'[a-z0-9_+\-]{1,64}',name) is not None and name not in rows,'invalid_emoji_name')
        rows[name] = row
    result, aliases = [], {}
    for name,row in sorted(rows.items()):
        target = _resolve(name,rows)
        if target not in rows:
            aliases[name] = target
            continue
        source = rows[target]
        if not source.get('available'): continue
        path = source.get('path','')
        require(path.startswith('slack-archive/emoji/') and safe_member(path),'unsafe_emoji_path')
        require(archive.zip.getinfo(path).file_size <= LIMIT,'emoji_size_limit')
        data = archive.zip.read(path)
        require(len(data) == source.get('bytes'),'emoji_size_mismatch')
        require(hashlib.sha256(data).hexdigest() == source.get('sha256'),'emoji_digest_mismatch')
        _image(data)
        native_path = 'emoji/'+name+'/'+path.rsplit('/',1)[-1]
        result.append({'name':name,'path':native_path,'data':data,'sha256':source['sha256']})
    return result, aliases
