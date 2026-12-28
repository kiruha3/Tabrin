from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import stat

from files import MAX_FILE_BYTES, file_path, valid_name


def ensure(ok):
    if not ok:
        raise RuntimeError("Выберите исходный файл заново и укажите его точное имя в команде")


def inspect_file(path):
    ensure(path.is_absolute() and not path.drive.startswith("\\") and valid_name(path.name))
    ensure(path.suffix.casefold() not in {".lnk", ".url", ".website", ".pif", ".scf", ".library-ms", ".search-ms"})
    ensure(not re.search(r"[\u202a-\u202e\u2066-\u2069]", path.name))
    for node in (*reversed(path.parents), path):
        info = node.lstat()
        ensure(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    ensure(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_FILE_BYTES)
    ensure(path.resolve(strict=True) == path)
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            ensure(stream.tell() <= MAX_FILE_BYTES)
            digest.update(chunk)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, digest.hexdigest()


@dataclass(frozen=True)
class Attachment:
    path: Path
    identity: tuple

    @classmethod
    def read(cls, path):
        try:
            return cls(path, inspect_file(path))
        except (OSError, ValueError):
            raise RuntimeError("Не удалось проверить файл") from None

    def check(self):
        ensure(self == Attachment.read(self.path))

    def matches(self, goal):
        return bool(re.search(r"(?<![\w./\\-])" + re.escape(self.path.name) + r"(?![\w-]|\.\w)", goal))


def uploaded(folder, task):
    try:
        directory = folder / task.file_id
        ensure(directory.resolve(strict=True) == directory)
        path = file_path(folder, task.file_id)
        ensure(path and path.parent == directory and list(directory.iterdir()) == [path])
        attachment = Attachment.read(path)
        ensure(attachment.identity[-1] == task.file_sha256 and attachment.matches(task.goal))
        return (attachment,)
    except (OSError, ValueError):
        raise RuntimeError("Файл недоступен. Выберите его заново") from None


def target_key(window, documents):
    from .win_ui import require, title

    window.verify(active=False)
    require(len(documents) == 1 and documents[0], "Выберите окно с одной открытой формой")
    key = (window.hwnd, window.pid, window.identity, title(window.hwnd), documents)
    return sha256(repr(key).encode()).hexdigest()


def document_key(window):
    window.verify(active=False)
    entries = window._read_elements({"role": "document"}, 2)
    return target_key(window, tuple(tuple(e.GetRuntimeId()) for e, _ in entries))


def bind_target(hwnd, label):
    from .sky_controls import Accessible, adapter
    from .win_ui import require
    from .window import Window

    window = Window(hwnd)
    source = adapter(window)
    require(type(source) is Accessible and window.info["app"] + " · " + window.info["title"] == label,
            "Окно изменилось. Выберите форму заново")
    return document_key(window)
