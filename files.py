import re
from hashlib import sha256
from pathlib import PureWindowsPath
from uuid import uuid4

from fastapi import HTTPException


MAX_FILE_BYTES = 50 * 1024 * 1024
FILE_ID = r'^[0-9a-f]{24}$'


def valid_name(name):
    return (0 < len(name) <= 180 and name == name.strip(' .') and
            not re.search(r'[<>:"/\\|?*\x00-\x1f]', name) and not PureWindowsPath(name).is_reserved())


def file_path(folder, file_id):
    if not re.fullmatch(FILE_ID, file_id):
        return None
    directory = folder / file_id
    if not directory.is_dir() or directory.is_symlink():
        return None
    return next((path for path in directory.iterdir() if path.is_file() and not path.is_symlink()), None)


def file_info(path):
    return {'id': path.parent.name, 'name': path.name, 'bytes': path.stat().st_size}


def file_reference(path):
    digest = sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return {'name': path.name, 'bytes': path.stat().st_size, 'sha256': digest.hexdigest()}


def case_file_bindings(steps, uploads):
    bindings = {}
    missing = []
    for step in steps:
        if step['action'] != 'upload' or step['file_id'] in bindings:
            continue
        file_id = step['file_id']
        path = file_path(uploads, file_id)
        reference = step.get('file')
        if reference is not None and (path is None or file_reference(path) != reference):
            path = next((candidate for directory in uploads.iterdir()
                         if (candidate := file_path(uploads, directory.name)) is not None
                         and candidate.name == reference['name'] and candidate.stat().st_size == reference['bytes']
                         and file_reference(candidate) == reference), None) if uploads.is_dir() else None
        if path is None:
            name = reference['name'] if reference else file_id
            if name not in missing:
                missing.append(name)
        else:
            bindings[file_id] = path.parent.name
    return bindings, missing


async def register_upload(request, folder, name):
    if not valid_name(name):
        raise HTTPException(422, 'Недопустимое имя файла.')
    directory = folder / uuid4().hex[:24]
    directory.mkdir(parents=True)
    path = directory / name
    size = 0
    try:
        with path.open('xb') as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise HTTPException(413, 'Файл превышает 50 МБ.')
                stream.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        directory.rmdir()
        raise
    return file_info(path)


async def save_download(download, folder):
    source = await download.path()
    if source.stat().st_size > MAX_FILE_BYTES:
        return
    file_id = uuid4().hex[:24]
    folder.mkdir(parents=True, exist_ok=True)
    staging = folder / (file_id + '.part')
    name = download.suggested_filename
    directory = folder / file_id
    try:
        await download.save_as(staging)
        directory.mkdir()
        staging.replace(directory / (name if valid_name(name) else 'download.bin'))
    finally:
        staging.unlink(missing_ok=True)


def downloads_in(folder):
    if not folder.is_dir():
        return []
    files = (file_path(folder, directory.name) for directory in folder.iterdir())
    return [file_info(path) for path in files if path is not None]
