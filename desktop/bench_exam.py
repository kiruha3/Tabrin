import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import stat
from tempfile import mkdtemp
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output" / "desktop" / "exam"
SOURCE = {
    "Tabrin-Benchmark.xlsx": "3cc62035988870be13810c95b964b22fdf53d789dc7fe3323c6528bf2c88e8e8",
    "Tabrin-inputs.zip": "0f3b78d8e3b298d8959f7bc006e7c40247df758850430f519d689e9888850e00",
}
TASKS = tuple(f"W{i:02}" for i in range(1, 16))
VARIANTS = ("A", "B", "C")


def source_material(folder):
    data = {}
    for name, digest in SOURCE.items():
        content = (folder / name).read_bytes()
        if sha256(content).hexdigest() != digest:
            raise ValueError(f"Другая редакция набора: {name}")
        data[name] = content
    return data


def goals(workbook):
    with ZipFile(BytesIO(workbook)) as files:
        strings = ["".join(node.itertext()) for node in ElementTree.fromstring(files.read("xl/sharedStrings.xml"))]
        sheet = ElementTree.fromstring(files.read("xl/worksheets/sheet2.xml"))
        tasks = {}
        for row in sheet.findall(".//{*}row")[1:]:
            cells = {}
            for cell in row.findall("{*}c"):
                value = cell.findtext("{*}v")
                cells[cell.get("r")[0]] = strings[int(value)] if cell.get("t") == "s" else value
            tasks[cells["A"]] = dict(goal=cells["D"], limit_seconds=int(cells["C"]))
        if tuple(tasks) != TASKS or any(not task["goal"] for task in tasks.values()):
            raise ValueError("Набор команд не совпадает с протоколом")
        return tasks


def archive_files(content, task):
    with ZipFile(BytesIO(content)) as archive:
        return {name[len(task)+1:]: archive.read(name) for name in archive.namelist()
                if name.startswith(task + "/") and not name.endswith("/")}


def march_files(content):
    result = {}
    with ZipFile(BytesIO(content)) as archive:
        for name in archive.namelist():
            if name.endswith(".zip"):
                result.update(march_files(archive.read(name)))
            elif name.endswith(".txt") and archive.read(name).strip().endswith(b".03.2026"):
                result[name] = archive.read(name)
    return result


def inputs(content, task, variant):
    files = archive_files(content, task)
    if variant == "C":
        if task == "W03":
            files["Север/Акты/Маяк.txt"] = "Контрольный файл".encode("utf-8")
        elif task == "W07":
            files = dict(zip(sorted(files), [files[name] for name in sorted(files, reverse=True)]))
        elif task == "W09":
            with ZipFile(BytesIO(files["Вход.zip"])) as outer:
                with ZipFile(BytesIO(outer.read("А.zip"))) as inner:
                    files.update({"А/" + name: inner.read(name) for name in inner.namelist()})
        elif task == "W10":
            files["Скан.txt"] = files.pop("Счёт.txt")
    return files


def prepare(folder, versions):
    data = source_material(folder)
    commands = goals(data["Tabrin-Benchmark.xlsx"])
    if OUT.drive.casefold() != "e:" or OUT.resolve().drive.casefold() != "e:":
        raise ValueError("Для прогона нужна локальная папка проекта на E:")
    OUT.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="series-", dir=OUT))
    schedule = []
    for version in versions:
        (root / version).mkdir()
        (root / version / "Tabrin-Benchmark.xlsx").write_bytes(data["Tabrin-Benchmark.xlsx"])
    for i, (task, variant) in enumerate((t, v) for t in TASKS for v in VARIANTS):
        files = inputs(data["Tabrin-inputs.zip"], task, variant)
        for version in versions[::1 if i % 2 == 0 else -1]:
            path = root / version / variant / task
            path.mkdir(parents=True)
            for name, content in files.items():
                target = path / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as file:
                    file.write(content)
            schedule.append(dict(task=task, variant=variant, version=version, **commands[task],
                                 folder=path.relative_to(root).as_posix(), status="not_run"))
    (root / "manifest.json").write_text(json.dumps(dict(sources=SOURCE, attempts=schedule),
                                                  indent=2, ensure_ascii=False), encoding="utf-8")
    return root


def inventory(folder):
    dirs = set()
    files = {}
    def visit(path):
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or path.is_symlink():
            raise ValueError("Переход по ссылке исключён")
        name = path.relative_to(folder).as_posix()
        if stat.S_ISDIR(info.st_mode):
            if path != folder:
                dirs.add(name)
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            files[name] = path
        else:
            raise ValueError("Необычный тип файла")
    visit(folder)
    return dirs, files


def verify_files(folder, task, variant, archive):
    expected = inputs(archive, task, variant)
    dirs, files = inventory(folder)
    preserved = all(name in files and files[name].stat().st_size == len(content)
                    and files[name].read_bytes() == content for name, content in expected.items())
    if not preserved:
        return dict(preserved=False, artifact_ok=False)
    if task == "W03":
        roots = {"Север", "Юг", "Центр"}
        children = {"Договоры", "Акты", "Счета", "Отчёты"}
        tree = roots | {f"{a}/{b}" for a in roots for b in children}
        ok = dirs == tree and files.keys() == expected.keys()
    elif task == "W04":
        largest = sorted(expected, key=lambda name: len(expected[name]), reverse=True)[:5]
        copies = {"Топ-5/" + Path(name).name: expected[name] for name in largest}
        ok = (dirs == {"Вход", "Топ-5"} and files.keys() == expected.keys() | copies.keys()
              and all(files[name].stat().st_size == len(body) and files[name].read_bytes() == body
                      for name, body in copies.items()))
    elif task == "W09":
        contents = march_files(expected["Вход.zip"])
        ok = False
        if "Март.zip" in files:
            try:
                with ZipFile(files["Март.zip"]) as result:
                    ok = (sorted(result.namelist()) == sorted(contents)
                          and all(result.getinfo(name).file_size == len(body) and result.read(name) == body
                                  for name, body in contents.items()))
            except (BadZipFile, RuntimeError, OSError, EOFError):
                ok = False
    else:
        raise ValueError("Для этого задания нужна отдельная проверка результата")
    return dict(preserved=True, artifact_ok=ok)


def main():
    parser = argparse.ArgumentParser(description="Подготовка чистых данных и независимая проверка файлов Windows")
    parser.add_argument("source", type=Path)
    parser.add_argument("--versions", nargs="+", choices=("baseline", "compat", "current"),
                        default=["baseline", "current"])
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    if args.verify:
        folder = args.verify.absolute()
        if not folder.resolve().is_relative_to(OUT.resolve()) or folder.name not in {"W03", "W04", "W09"}:
            parser.error("Нужна папка W03, W04 или W09 внутри каталога экзамена")
        if folder.parent.name not in VARIANTS:
            parser.error("Укажите вариант A, B или C")
        data = source_material(args.source)
        result = verify_files(folder, folder.name, folder.parent.name, data["Tabrin-inputs.zip"])
        print(json.dumps(result))
        return 0 if result["artifact_ok"] else 1
    print(prepare(args.source, list(dict.fromkeys(args.versions))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
