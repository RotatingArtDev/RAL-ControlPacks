#!/usr/bin/env python3
"""校验启动器导出的 ZIP，并生成控件商店 v2 索引和缩略图。"""

import argparse
import hashlib
import json
import re
import stat
import sys
import zipfile
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
PACK_ID = re.compile(r'[A-Za-z0-9_-]+')


def validate_entries(archive):
    if sum(entry.file_size for entry in archive.infolist()) > MAX_EXTRACTED_BYTES:
        raise ValueError('解压后总大小超过 128 MiB')
    files = set()
    directories = set()
    for entry in archive.infolist():
        name = entry.filename
        path = name[:-1] if entry.is_dir() else name
        parts = path.split('/')
        if (name != entry.orig_filename or '\\' in name or ':' in name
                or any(part in ('', '.', '..') for part in parts)
                or stat.S_ISLNK(entry.external_attr >> 16)):
            raise ValueError(f'不安全的路径: {name!r}')
        directories.update('/'.join(parts[:i]) for i in range(1, len(parts)))
        if entry.is_dir():
            directories.add(path)
        elif path in files:
            raise ValueError(f'重复文件: {path}')
        else:
            files.add(path)
    if files & directories:
        raise ValueError('文件与目录路径冲突')
    for required in ('manifest.json', 'layout.json'):
        if required not in files:
            raise ValueError(f'ZIP 根目录缺少 {required}')
    bad = archive.testzip()
    if bad is not None:
        raise ValueError(f'CRC 校验失败: {bad}')


def pack_preview(archive, manifest):
    names = manifest.get('previewImagePaths', [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError('previewImagePaths 必须是字符串数组')
    # 与启动器一致：旧包可能没有路径列表，也可能引用已不存在的文件。
    for name in names or ['preview.jpg', 'preview.png', 'preview.webp']:
        try:
            entry = archive.getinfo(name)
        except KeyError:
            continue
        if entry.is_dir():
            continue
        try:
            with archive.open(entry) as stream, Image.open(stream) as source:
                if source.width * source.height > 50_000_000:
                    raise ValueError('图片超过 5000 万像素')
                image = ImageOps.exif_transpose(source)
                if 'transparency' in image.info:
                    image = image.convert('RGBA')
                alpha = 'A' in image.getbands() and image.getchannel('A').getextrema()[0] < 255
                image = image.convert('RGBA' if alpha else 'RGB')
                image.thumbnail((640, 360), Image.Resampling.LANCZOS)
                output = BytesIO()
                image.quantize(colors=256).save(output, format='PNG', optimize=True)
                return output.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise ValueError(f'无法生成预览图 {name!r}: {error}') from error
    return None


def read_pack(path):
    if (path.is_symlink() or not path.is_file() or path.suffix != '.zip'
            or not PACK_ID.fullmatch(path.stem)):
        raise ValueError('仅接受 <id>.zip，id 只能包含英文字母、数字、下划线和短横线')
    size = path.stat().st_size
    if size > MAX_ZIP_BYTES:
        raise ValueError('ZIP 超过 64 MiB')
    with zipfile.ZipFile(path) as archive:
        validate_entries(archive)
        manifest = json.loads(archive.read('manifest.json').decode('utf-8'))
        layout = json.loads(archive.read('layout.json').decode('utf-8'))
        if not isinstance(manifest, dict) or manifest.get('id') != path.stem:
            raise ValueError('manifest.json 的 id 与文件名不匹配')
        preview = pack_preview(archive, manifest)
    controls = layout.get('controls') if isinstance(layout, dict) else None
    if not isinstance(controls, list) or not controls:
        raise ValueError('layout.json 的 controls 必须是非空数组')
    for control in controls:
        if not isinstance(control, dict) or not isinstance(control.get('type'), str):
            raise ValueError('控件缺少 type 字符串')

    info = {'id': path.stem, 'name': manifest.get('name'),
            'author': manifest.get('author', ''), 'version': manifest.get('version', '1.0.0'),
            'description': manifest.get('description', '')}
    for key, value in info.items():
        if not isinstance(value, str):
            raise ValueError(f'{key} 必须是字符串')
    if not info['name'].strip():
        raise ValueError('name 不能为空')
    version = info['version']
    if not re.fullmatch(r'[0-9]+[.][0-9]+[.][0-9]+', version) or any(int(n) > 2147483647 for n in version.split('.')):
        raise ValueError('version 必须为三段数字版本号，例如 1.0.0')
    game_id = manifest.get('gameId')
    if not isinstance(game_id, str) or not game_id.strip():
        raise ValueError('请在布局信息中填写游戏分类 gameId')
    tags = manifest.get('tags', [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError('tags 必须是字符串数组')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    entry = dict(info, tags=tags, fileSize=size, sha256=digest, hasPreview=preview is not None,
                 gameId=game_id.strip())
    return entry, preview


def generate_repository():
    previews = {}
    packs = []
    for path in sorted((ROOT / 'packs').iterdir()):
        try:
            entry, preview = read_pack(path)
            packs.append(entry)
            if preview is not None:
                previews[path.stem + '.png'] = preview
        except (ValueError, zipfile.BadZipFile, RuntimeError) as error:
            raise ValueError(f'{path.name}: {error}') from error
    if not packs:
        raise ValueError('没有找到控件包')
    packs.sort(key=lambda pack: (pack['name'], pack['id']))
    return {'version': 2, 'packs': packs}, previews


def sync_previews(previews, check):
    directory = ROOT / 'previews'
    if directory.is_symlink():
        raise ValueError('previews 不能是符号链接')
    existing = set()
    if directory.exists():
        for path in directory.iterdir():
            if (path.is_symlink() or not path.is_file() or path.suffix != '.png'
                    or not PACK_ID.fullmatch(path.stem)):
                raise ValueError(f'无效预览图路径: {path.name}')
            existing.add(path.name)
    if check:
        if existing != previews.keys():
            raise ValueError('预览图缺失或多余，请运行 python3 generate_repository.py')
        for name, data in previews.items():
            # 不同平台的 PNG 压缩结果可能不同，只比较解码后的图像。
            with Image.open(directory / name, formats=['PNG']) as actual, Image.open(BytesIO(data)) as expected:
                if actual.size != expected.size or actual.convert('RGBA').tobytes() != expected.convert('RGBA').tobytes():
                    raise ValueError(f'预览图已过期: {name}')
        return
    directory.mkdir(exist_ok=True)
    for name, data in previews.items():
        (directory / name).write_bytes(data)
    for name in existing - previews.keys():
        (directory / name).unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='仅检查索引和缩略图是否最新，不写入文件')
    args = parser.parse_args()
    try:
        repository, previews = generate_repository()
        sync_previews(previews, args.check)
        output = ROOT / 'repository.json'
        data = (json.dumps(repository, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        if args.check:
            if not output.exists() or output.read_bytes() != data:
                raise ValueError('请运行 python3 generate_repository.py 更新 repository.json')
        else:
            output.write_bytes(data)
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        sys.exit(f'错误: {error}')
    print(f"repository.json: {len(repository['packs'])} 个控件包，{len(previews)} 张缩略图")


if __name__ == '__main__':
    main()
