"""Verify custom emoji images and materialize native aliases."""
from __future__ import annotations
import hashlib
import io
import re
import warnings
from .archive_input import object_record, read_json, safe_member
from .migration_common import MigrationError, require

LIMIT = 512*1024
# The only formats Pillow is allowed to try: every other decoder (TIFF, BMP, WebP, ...)
# is attack surface for an archive nobody has vouched for, and would be rejected anyway.
FORMATS = ('PNG', 'GIF', 'JPEG')

def _image(data):
    from PIL import Image
    require(0 < len(data) <= LIMIT, 'emoji_size_limit')
    try:
        _verify_image(data, Image)
    except MigrationError:
        raise
    except Image.UnidentifiedImageError:
        raise MigrationError('emoji_image_format') from None
    except (Image.DecompressionBombError, Image.DecompressionBombWarning,
            OSError, ValueError, SyntaxError, EOFError):
        raise MigrationError('invalid_emoji_image') from None


def _verify_image(data, image_library):
    with warnings.catch_warnings():
        warnings.simplefilter('error', image_library.DecompressionBombWarning)
        with image_library.open(io.BytesIO(data), formats=FORMATS) as picture:
            require(picture.format in FORMATS, 'emoji_image_format')
            picture.verify()
        with image_library.open(io.BytesIO(data), formats=FORMATS) as picture:
            frames = getattr(picture, 'n_frames', 1)
            require(0 < frames <= 256, 'emoji_frame_limit')
            pixels = 0
            for frame in range(frames):
                picture.seek(frame)
                require(0 < picture.width <= 1024 and 0 < picture.height <= 1024,
                        'emoji_dimension_limit')
                pixels += picture.width * picture.height
                require(pixels <= 16 * 1024 * 1024, 'emoji_pixel_limit')
                picture.load()


def _resolve(name,rows):
    seen = set()
    while name in rows and rows[name].get('alias'):
        require(name not in seen,'emoji_alias_cycle')
        seen.add(name); name = rows[name]['alias']
    return name

def emoji_assets(archive):
    document = object_record(read_json(archive.zip, 'emoji.json', {'emoji': []}),
                             'invalid_emoji_metadata')
    entries = document.get('emoji', [])
    require(isinstance(entries, list), 'invalid_emoji_metadata')
    rows = {}
    for row in entries:
        object_record(row, 'invalid_emoji_record')
        name = row.get('name', '')
        require(isinstance(name, str)
                and re.fullmatch(r'[a-z0-9_+\-]{1,64}', name) is not None
                and name not in rows, 'invalid_emoji_name', name=str(name)[:64])
        alias = row.get('alias')
        require(alias is None or isinstance(alias, str) and alias, 'invalid_emoji_alias')
        require(type(row.get('available', False)) is bool, 'invalid_emoji_availability')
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
        require(isinstance(path, str) and path.startswith('slack-archive/emoji/')
                and safe_member(path), 'unsafe_emoji_path')
        try:
            info = archive.zip.getinfo(path)
        except KeyError:
            raise MigrationError('emoji_member_missing', name=name) from None
        require(info.file_size <= LIMIT, 'emoji_size_limit')
        data = archive.zip.read(path)
        require(len(data) == source.get('bytes'),'emoji_size_mismatch')
        require(hashlib.sha256(data).hexdigest() == source.get('sha256'),'emoji_digest_mismatch')
        _image(data)
        native_path = 'emoji/'+name+'/'+path.rsplit('/',1)[-1]
        result.append({'name':name,'path':native_path,'data':data,'sha256':source['sha256']})
    return result, aliases
