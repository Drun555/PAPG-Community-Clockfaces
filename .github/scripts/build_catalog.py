import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[2]
TAGS = {
    "home_assistant": "Home Assistant",
    "url": "HTTP",
}
LUA_TOKENS = re.compile(
    r"(?P<comment>--\[(?P<comment_level>=*)\[.*?\](?P=comment_level)\]|--[^\n]*)"
    r"|\[(?P<string_level>=*)\[(?P<long_string>.*?)\](?P=string_level)\]"
    r"|(?P<string>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
    r"|(?P<number>0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"|[a-zA-Z_][a-zA-Z_0-9]*|[^\s]",
    re.DOTALL,
)
LUA_ESCAPE = re.compile(r"\\(?:z\s*|u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|\d{1,3}|.)", re.DOTALL)
UUID_THUMBNAIL = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.png")
TAG_KEYWORDS = re.compile(r"\b(?:" + "|".join(map(re.escape, TAGS)) + r")\b", re.IGNORECASE)
VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){1,2}")
MARKDOWN_ESCAPES = str.maketrans({char: f"&#{ord(char)};" for char in r"\`*_[]~<>!&|"})


def lua_string(token):
    if token["long_string"] is not None:
        return token["long_string"].removeprefix("\n")
    if token["string"] is None:
        return None

    def escape_bytes(value):
        if value.startswith("z"):
            return b""
        if value.startswith("u{"):
            return chr(int(value[2:-1], 16)).encode("utf-8")
        if len(value) == 3 and value.startswith("x"):
            return bytes([int(value[1:], 16)])
        if value.isdecimal():
            return bytes([int(value)])
        return dict(zip("abfnrtv", "\a\b\f\n\r\t\v")).get(value, value).encode("utf-8")

    literal = token[0][1:-1]
    result = bytearray()
    position = 0
    for escape in LUA_ESCAPE.finditer(literal):
        result.extend(literal[position:escape.start()].encode("utf-8"))
        result.extend(escape_bytes(escape[0][1:]))
        position = escape.end()
    result.extend(literal[position:].encode("utf-8"))
    return result.decode("utf-8", errors="replace")


def table_fields(tokens, name, fields):
    for index in range(len(tokens) - 2):
        if [token[0] for token in tokens[index:index + 3]] == [name, "=", "{"]:
            break
    else:
        return {}

    result = {}
    depth = 1
    for field_index in range(index + 3, len(tokens)):
        text = tokens[field_index][0]
        if text == "}":
            depth -= 1
            if depth == 0:
                break
        if depth == 1 and text in fields and field_index + 3 < len(tokens):
            equals, value, delimiter = tokens[field_index + 1:field_index + 4]
            if equals[0] == "=" and delimiter[0] in (",", ";", "}"):
                result[text] = value
        if text == "{":
            depth += 1
    return result


def dimension(token):
    if token is None or token["number"] is None:
        return None
    literal = token[0]
    if literal.lower().startswith("0x"):
        return int(literal, 16)
    number = float(literal)
    return int(number) if number.is_integer() else None


def read_clockface(path, relative_path):
    with ZipFile(path) as archive:
        source = archive.read("clockface.lua").decode("utf-8-sig")
        preview = archive.read("preview.png") if "preview.png" in archive.namelist() else None

    source = source.replace("\r\n", "\n").replace("\r", "\n")
    tokens = [token for token in LUA_TOKENS.finditer(source) if token["comment"] is None]
    meta = table_fields(tokens, "meta", {"title", "description", "author", "version"})
    metadata = {key: lua_string(token) for key, token in meta.items()}
    version = metadata.get("version")
    if version is None or VERSION.fullmatch(version) is None:
        raise ValueError('meta.version must be a string like "1.0" or "1.0.1"')
    canvas = table_fields(tokens, "canvas", {"width", "height"})
    width, height = (dimension(canvas.get(axis)) for axis in ("width", "height"))
    keywords = {match[0].lower() for token in tokens for match in TAG_KEYWORDS.finditer(token[0])}

    thumbnail = None
    if preview is not None:
        # Keep thumbnail links stable when a ZIP is updated in place.
        thumbnail_id = uuid5(NAMESPACE_URL, f"papg-clockfaces:{relative_path}")
        thumbnail = f"thumbnails/{thumbnail_id}.png"
    else:
        print(f"{relative_path!r}: preview.png is missing", file=sys.stderr)

    return {
        "title": metadata.get("title") or path.stem,
        "description": metadata.get("description") or "",
        "author": metadata.get("author") or "",
        "version": version,
        "zip": quote(relative_path),
        "thumbnail": thumbnail,
        "tags": [tag for keyword, tag in TAGS.items() if keyword in keywords],
        "resolution": {"width": width, "height": height} if width and height else None,
    }, preview


def markdown_table(entries):
    lines = ["| Preview | Name | Description | Author |", "| --- | --- | --- | --- |"]
    for entry in entries:
        title, description, author = (
            " ".join(entry[key].split()).translate(MARKDOWN_ESCAPES)
            for key in ("title", "description", "author")
        )
        thumbnail = f'![{title}](./{entry["thumbnail"]})' if entry["thumbnail"] else ""
        lines.append(f'| {thumbnail} | [{title}](./{entry["zip"]}) | {description} | {author} |')
    return "\n".join(lines) + "\n"


def build_catalog(root):
    archives = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name != ".git"]
        archives.extend(Path(directory) / name for name in files if name.lower().endswith(".zip"))

    entries = []
    previews = {}
    for path in sorted(archives):
        if path.is_symlink():
            continue
        relative_path = path.relative_to(root).as_posix()
        try:
            entry, preview = read_clockface(path, relative_path)
        except (BadZipFile, KeyError, OSError, ValueError) as error:
            raise SystemExit(f"Cannot read {relative_path!r}: {error}") from error
        entries.append(entry)
        if preview is not None:
            previews[root / entry["thumbnail"]] = preview

    thumbnail_dir = root / "thumbnails"
    thumbnail_dir.mkdir(exist_ok=True)
    for path, image in previews.items():
        path.write_bytes(image)
    for path in thumbnail_dir.iterdir():
        if UUID_THUMBNAIL.fullmatch(path.name) and path not in previews and path.is_file():
            path.unlink()

    (root / "manifest.json").write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (root / "README.md").write_text(markdown_table(entries), encoding="utf-8")


if __name__ == "__main__":
    build_catalog(ROOT)
