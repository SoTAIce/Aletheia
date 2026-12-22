import codecs
import difflib
import os
import stat
from pathlib import Path
import tempfile
import re


# Host-fixed names the model may never read, list or write, whatever the root (D-029).
# Credentials and VCS internals: a read would send them to the model provider and the archive.
_SECRET_DIRS = frozenset({".git", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker"})
_SECRET_FILES = frozenset({".env", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
                           "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.json"})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")
# Places the host itself runs later (hooks, CI, IDE tasks, interpreter start-up): written
# there, model code would run outside the sandbox. Reading them is harmless.
_AUTORUN_DIRS = frozenset({".github", ".vscode", ".idea", ".devcontainer"})
_AUTORUN_FILES = frozenset({"sitecustomize.py", "usercustomize.py"})
_AUTORUN_SUFFIXES = (".pth",)
PROTECTED_MESSAGE = "path is protected: secrets, VCS internals and auto-run files are off limits"
OUTSIDE_MESSAGE = "path is outside the allowed root"
DENIED_MESSAGE = "path is in a folder the user has closed to the agent"


def _is_secret_name(name: str) -> bool:
    lower = name.lower()
    return (lower in _SECRET_FILES or lower.endswith(_SECRET_SUFFIXES)
            or (lower.startswith(".env.") and lower != ".env.example"))


def is_secret_path(parts) -> bool:
    """True when a root-relative path is or lies inside a secret file or directory."""
    parts = [p.lower() for p in parts]
    return any(p in _SECRET_DIRS for p in parts) or bool(parts and _is_secret_name(parts[-1]))


def is_protected_write_path(parts) -> bool:
    """Secrets plus the places the host runs automatically."""
    lowered = [p.lower() for p in parts]
    return (is_secret_path(parts) or any(p in _AUTORUN_DIRS for p in lowered)
            or bool(lowered and (lowered[-1] in _AUTORUN_FILES or lowered[-1].endswith(_AUTORUN_SUFFIXES))))


class FileAccess:
    def __init__(
        self,
        root: Path,
        max_read_bytes: int = 64 * 1024,
        *,
        write_root: Path | None = None,
        max_write_bytes: int = 64 * 1024,
        denied: tuple = (),
    ) -> None:
        if not isinstance(root, Path):
            raise TypeError("root must be a pathlib.Path")

        if not root.is_absolute():
            raise ValueError("root must be absolute Path")

        if type(max_read_bytes) is not int:
            raise TypeError("max_read_bytes must be integer")

        if max_read_bytes <= 0:
            raise ValueError("max_read_bytes must be positive")

        resolved_root = root.resolve(strict=True)

        if not resolved_root.is_dir():
            raise NotADirectoryError("root must be a directory")

        if type(max_write_bytes) is not int:
            raise TypeError("max_write_bytes must be an integer")
        if max_write_bytes <= 0:
            raise ValueError("max_write_bytes must be positive")

        resolved_write_root = None
        if write_root is not None:
            if not isinstance(write_root, Path):
                raise TypeError("write_root must be a pathlib.Path")
            if not write_root.is_absolute():
                raise ValueError("write_root must be absolute")
            resolved_write_root = write_root.resolve(strict=True)
            if not resolved_write_root.is_dir():
                raise NotADirectoryError("write_root must be a directory")

        self._write_root = resolved_write_root
        self._max_write_bytes = max_write_bytes
        self._root = resolved_root
        self._max_read_bytes = max_read_bytes
        self._max_list_entries: int = 200
        # Folders the user closed to the agent (workspace-001): never read, listed, searched or
        # written, as if they did not exist; compared after resolving links.
        self._denied = tuple(Path(d).resolve() for d in denied)

    def _is_denied(self, path: Path) -> bool:
        return any(path == d or d in path.parents for d in self._denied)

    def _resolve_inside(self, path: str) -> Path:
        """The real path of an existing entry the model may see.

        "Not found" is only said about places the model may look at. Outside the root, in protected
        and in closed places the answer is the same whether the path exists or not (D-131), so the
        order matters: the text alone first, which touches no other drive or network share, then the
        links, and existence last.
        """
        if not isinstance(path, str):
            raise TypeError("path must be a string")

        if not path.strip():
            raise ValueError("path must not be empty")

        if "\x00" in path:
            raise ValueError("path must not contain null bytes")

        candidate = Path(os.path.normpath(self._root / path))
        if not candidate.is_relative_to(self._root):
            raise PermissionError(OUTSIDE_MESSAGE)
        try:
            real = Path(os.path.realpath(candidate))
        except (OSError, ValueError):
            raise PermissionError(OUTSIDE_MESSAGE) from None

        if not real.is_relative_to(self._root):
            raise PermissionError(OUTSIDE_MESSAGE)

        if is_secret_path(real.relative_to(self._root).parts):
            raise PermissionError(PROTECTED_MESSAGE)

        if self._is_denied(real):
            raise PermissionError(DENIED_MESSAGE)

        return real.resolve(strict=True)

    def resolve_read_path(self, path: str) -> Path:
        if not isinstance(path, str):
            raise TypeError("path must be a string")

        if not path.strip():
            raise ValueError("path must not be empty")

        if "\x00" in path:
            raise ValueError("path must not contain null bytes")

        relative_path = Path(path)

        if relative_path.drive or relative_path.root:
            raise ValueError("path must be relative")

        if ".." in relative_path.parts:
            raise ValueError("parent directory traversal is not allowed")

        if ":" in path:
            raise ValueError("alternate data streams are not allowed")

        resolved_path = self._resolve_inside(path)

        if not resolved_path.is_file():
            raise ValueError("path must point to a regular file")

        return resolved_path

    def read_file(self, path: str, start_line: int | None = None, max_lines: int | None = None) -> str:
        """Whole file, or a 1-based line range when start_line or max_lines is given (D-052).

        A ranged read ends with a note naming the lines shown, the total, and where to
        continue, so a long source file can be read piece by piece.
        """
        return self.read_lines(path, start_line, max_lines)[0]

    def read_lines(self, path: str, start_line: int | None = None, max_lines: int | None = None):
        """read_file's text, and what it came from: (real path, the file's bytes, first line,
        last line, total lines), so the caller can record what was read (D-138)."""
        for name, value in (("start_line", start_line), ("max_lines", max_lines)):
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{name} must be a positive integer")
        resolved_path, data = self._read_bytes(path)
        text = self._decode(data)
        lines = text.splitlines(keepends=True)
        if start_line is None and max_lines is None:
            return text, (resolved_path, data, 1, len(lines), len(lines))
        first = start_line or 1
        if first > max(len(lines), 1):
            raise ValueError(f"start_line {first} is past the end of the file ({len(lines)} lines)")
        chosen = lines[first - 1:first - 1 + max_lines] if max_lines is not None else lines[first - 1:]
        last = first + len(chosen) - 1
        body = "".join(chosen)
        if body and not body.endswith("\n"):
            body += "\n"
        note = f"[lines {first}-{last} of {len(lines)}"
        note += f"; continue with start_line={last + 1}]" if last < len(lines) else "; end of file]"
        return body + note, (resolved_path, data, first, last, len(lines))

    def _read_bytes(self, path: str) -> tuple[Path, bytes]:
        resolved_path = self.resolve_read_path(path)

        with resolved_path.open("rb") as file:
            data = file.read(self._max_read_bytes + 1)

        if len(data) > self._max_read_bytes:
            raise ValueError(
                f"file exceeds the read limit of {self._max_read_bytes} bytes"
            )
        return resolved_path, data

    # ---- search (D-055) ---------------------------------------------------------------
    # Directories never worth searching: caches, installed packages, virtual environments.
    _SEARCH_SKIP_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", "venv", ".venv"})
    SEARCH_MAX_FILES = 5000
    SEARCH_MAX_RESULTS = 200
    SEARCH_LINE_CHARS = 300

    def search_files(self, pattern: str, path: str = ".", glob: str | None = None,
                     regex: bool = False, ignore_case: bool = False, max_results: int = 50) -> dict:
        """Lines matching pattern under path, as {path, line, text}, for reading around them
        with read_file(start_line=...). Read-only and bounded: hidden, secret and cache
        directories, symlinks, binary files and files over the read limit are skipped."""
        import fnmatch
        if not isinstance(pattern, str) or not pattern or len(pattern) > 200:
            raise ValueError("pattern must be a non-empty string of at most 200 characters")
        if glob is not None and (not isinstance(glob, str) or not glob or len(glob) > 100):
            raise ValueError("glob must be a non-empty string of at most 100 characters")
        for name, value in (("regex", regex), ("ignore_case", ignore_case)):
            if type(value) is not bool:
                raise ValueError(f"{name} must be true or false")
        if type(max_results) is not int or not 1 <= max_results <= self.SEARCH_MAX_RESULTS:
            raise ValueError(f"max_results must be between 1 and {self.SEARCH_MAX_RESULTS}")
        flags = re.IGNORECASE if ignore_case else 0
        try:
            matcher = re.compile(pattern if regex else re.escape(pattern), flags)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc.msg}") from None

        is_file = self._resolve_inside(path).is_file()
        start = self.resolve_read_path(path) if is_file else self.resolve_directory_path(path)
        links = [0]
        files = [start] if start.is_file() else self._search_walk(start, links)
        matches, searched, skipped, truncated = [], 0, 0, False
        for file in files:
            relative = file.relative_to(self._root).as_posix()
            if glob is not None and not (fnmatch.fnmatch(file.name, glob) or fnmatch.fnmatch(relative, glob)):
                continue
            if searched >= self.SEARCH_MAX_FILES:
                truncated = True
                break
            searched += 1
            try:
                with file.open("rb") as handle:
                    data = handle.read(self._max_read_bytes + 1)
                if len(data) > self._max_read_bytes or b"\x00" in data:
                    skipped += 1
                    continue
                text = self._decode(data)
            except (OSError, ValueError):
                skipped += 1
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if matcher.search(line[:2000]):
                    if len(matches) >= max_results:
                        truncated = True
                        break
                    matches.append({"path": relative, "line": number,
                                    "text": line.strip()[:self.SEARCH_LINE_CHARS]})
            if truncated:
                break
        result = {"matches": matches, "files_searched": searched, "files_skipped": skipped,
                  "truncated": truncated}
        if links[0]:
            # Only when there were links, so results without them stay as they were (D-092).
            result["links_skipped"] = links[0]
        return result

    def _search_walk(self, directory: Path, links: list[int] | None = None):
        """Plain files under directory. Links are skipped; links[0] counts them (D-092), after
        secret and closed paths, which are skipped silently so their existence is never shown."""
        def is_link(path: Path) -> bool:
            # A Windows junction is a directory link too: os.walk enters it, and it may lead outside
            # the root, where read_file refuses to go (os.path.isjunction is Python 3.12+).
            if not (path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path)):
                return False
            if links is not None:
                links[0] += 1
            return True

        for current, dirs, names in os.walk(directory, followlinks=False):
            base = Path(current)
            dirs[:] = sorted(d for d in dirs
                             if not d.startswith(".") and d not in self._SEARCH_SKIP_DIRS
                             and not is_secret_path((base / d).relative_to(self._root).parts)
                             and not self._is_denied(base / d)
                             and not is_link(base / d))
            for name in sorted(names):
                file = base / name
                if (is_secret_path(file.relative_to(self._root).parts) or self._is_denied(file)
                        or is_link(file)):
                    continue
                yield file

    @staticmethod
    def _decode(data: bytes) -> str:
        # A BOM is authoritative; malformed marked data must not fall back.
        # UTF-32 LE shares its first two BOM bytes with UTF-16 LE.
        if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            encodings = ("utf-32",)
        elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encodings = ("utf-16",)
        elif data.startswith(codecs.BOM_UTF8):
            encodings = ("utf-8-sig",)
        else:
            encodings = ("utf-8", "gb18030")

        last_error = None
        for encoding in encodings:
            try:
                return data.decode(encoding, errors="strict")
            except UnicodeError as exc:
                last_error = exc
        raise ValueError(
            f"cannot decode file using {', '.join(encodings)}; "
            "the file may be damaged or use an unsupported encoding"
        ) from last_error

    def resolve_directory_path(self, path: str) -> Path:
        resolved_path = self._resolve_inside(path)

        if not resolved_path.is_dir():
            raise ValueError("path must point to a directory")

        return resolved_path


    def list_directory(
                self,
                path: str = ".",
                offset: int = 0,
                limit: int = 50,
        ) -> dict:
        resolved_path = self.resolve_directory_path(path)
        entries = []
        for child in resolved_path.iterdir():
            if is_secret_path((child.name,)) or self._is_denied(child):
                continue            # never reveal that a secret or a closed folder exists (D-029)
            if child.is_file() and not child.is_symlink():
                entries.append({
                    "name": child.name,
                    "type": "file",
                })
            elif child.is_dir() and not child.is_symlink():
                entries.append({
                    "name": child.name,
                    "type": "directory",
                })
        entries.sort(
            key = lambda item: (
                item["type"] != "directory",
                item["name"].lower(),
            )
        )

        total = len(entries)
        page = entries[offset: offset + limit]

        has_more = offset + limit < total

        return {
            "entries": page,
            "offset": offset,
            "limit": limit,
            "total": total,
            "has_more": has_more,
        }


    def edit_file(self, path: str, old: str, new: str, replace_all: bool = False) -> dict:
        """Replace old with new in one existing file under the WRITE root (D-087).

        old must appear exactly once unless replace_all is true. Only UTF-8 files are edited
        (a BOM is kept); a file with CRLF line ends matches an old written with LF. The file
        and the result stay within the write limit, and the result is written atomically.
        Returns the number of replacements and the line where the first one starts.
        """
        return self.change_file(path, old, new, replace_all)[0]

    def change_file(self, path: str, old: str, new: str, replace_all: bool = False):
        """edit_file's result, and (real path, bytes before, bytes after) for the caller's record (D-138)."""
        for name, value in (("old", old), ("new", new)):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
        if not isinstance(replace_all, bool):
            raise TypeError("replace_all must be a bool")
        if not old:
            raise ValueError("old must not be empty")
        if old == new:
            raise ValueError("old and new are the same; nothing to change")
        resolved_path = self.resolve_write_path(path)
        if not resolved_path.is_file():
            raise FileNotFoundError("edit_file changes an existing file; create new files with write_file")
        with resolved_path.open("rb") as file:
            data = file.read(self._max_write_bytes + 1)
        if len(data) > self._max_write_bytes:
            raise ValueError(f"file exceeds the write limit of {self._max_write_bytes} bytes")
        bom = data.startswith(codecs.BOM_UTF8)
        try:
            text = data[len(codecs.BOM_UTF8):].decode("utf-8") if bom else data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("edit_file only edits UTF-8 files; rewrite this file with write_file") from None
        count = text.count(old)
        if count == 0 and "\r\n" in text and "\n" in old and "\r" not in old:
            # The model wrote LF; the file uses CRLF.
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            count = text.count(old)
        if count == 0 and not replace_all:
            # Relaxed tiers (D-120): whitespace and punctuation only, one match per tier.
            relaxed = _relaxed_edit(text, old, new)
            if relaxed is not None:
                updated, done = relaxed
                return done, (resolved_path, data, self._write_edited(resolved_path, bom, updated))
        if count == 0:
            raise ValueError(_not_found_message(text, old, new))
        if count > 1 and not replace_all:
            raise ValueError(f"old text appears {count} times; include more surrounding lines "
                             "or set replace_all=true")
        line = text.count("\n", 0, text.index(old)) + 1
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        after = self._write_edited(resolved_path, bom, updated)
        return {"replacements": count if replace_all else 1, "line": line}, (resolved_path, data, after)

    def _write_edited(self, resolved_path: Path, bom: bool, updated: str) -> bytes:
        result = (codecs.BOM_UTF8 if bom else b"") + updated.encode("utf-8")
        if len(result) > self._max_write_bytes:
            raise ValueError(f"the edited file would exceed the write limit of {self._max_write_bytes} bytes")
        self._write_atomic(resolved_path, result)
        return result

    def resolve_write_path(self, path: str) -> Path:
        """Validate a destination against the configured write permissions.

        The target may be new; its parent must exist and be an allowed directory.
        Validate path syntax and links before returning an absolute destination.
        Do not create directories or modify files here.

        Windows opens one file under several names (a DOS short name, another case), so the
        checks run again on the real name, and that name is returned: replacing a file under
        another name would rename it (D-132).
        """
        if self._write_root is None:
            raise PermissionError("file writing is disabled; configure write_root")
        if not isinstance(path, str):
            raise TypeError("path must be a string")
        if not path.strip() or "\x00" in path:
            raise ValueError("path must be non-empty and contain no null bytes")

        relative_path = Path(path)
        if relative_path.drive or relative_path.root:
            raise ValueError("path must be relative to write_root")
        if not relative_path.parts or ".." in relative_path.parts:
            raise ValueError("path must name a file without parent traversal")
        if ":" in path:
            raise ValueError("alternate data streams are not allowed")
        if path.endswith(("/", "\\")):
            raise ValueError("path must name a file, not a directory")
        if is_protected_write_path(relative_path.parts):
            raise PermissionError(PROTECTED_MESSAGE)
        if self._is_denied(self._write_root / relative_path):
            raise PermissionError(DENIED_MESSAGE)

        # Reject Windows device names and ambiguous filename normalization.
        reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
        reserved.update(f"{prefix}{suffix}" for prefix in ("COM", "LPT")
                        for suffix in "123456789\u00b9\u00b2\u00b3")
        for part in relative_path.parts:
            if (part.endswith((".", " "))
                    or any(ord(char) < 32 or char in '<>"|?*' for char in part)
                    or part.split(".")[0].rstrip(" ").upper() in reserved):
                raise ValueError("path contains an unsupported filename")

        candidate = self._write_root
        for index, part in enumerate(relative_path.parts):
            candidate = candidate / part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                if index != len(relative_path.parts) - 1:
                    raise FileNotFoundError("destination parent does not exist") from None
                break
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise PermissionError("links and reparse points are not allowed for writing")
            if index < len(relative_path.parts) - 1:
                if not stat.S_ISDIR(info.st_mode):
                    raise NotADirectoryError("destination parent must be a directory")
            elif not stat.S_ISREG(info.st_mode):
                raise ValueError("destination must be a regular file")

        parent = candidate.parent.resolve(strict=True)
        if not parent.is_relative_to(self._write_root):
            raise PermissionError("path is outside the allowed write root")
        destination = Path(os.path.realpath(parent / candidate.name))
        if not destination.is_relative_to(self._write_root):
            raise PermissionError("path is outside the allowed write root")
        if is_protected_write_path(destination.relative_to(self._write_root).parts):
            raise PermissionError(PROTECTED_MESSAGE)
        if self._is_denied(destination):
            raise PermissionError(DENIED_MESSAGE)
        return destination

        
    def write_file(
        self,
        path: str,
        content: str,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Write one file and return its real path."""

        if not isinstance(content, str):
            raise TypeError("content must be a string")
        if not isinstance(overwrite, bool):
            raise TypeError("overwrite must be a bool")

        data = content.encode("utf-8")

        if len(data) > self._max_write_bytes:
            raise ValueError(
                f"content exceeds the write limit of "
                f"{self._max_write_bytes} bytes"
            )

        resolved_path = self.resolve_write_path(path)

        if not overwrite:
            with resolved_path.open("xb") as file:
                file.write(data)
            return resolved_path

        self._write_atomic(resolved_path, data)
        return resolved_path

    @staticmethod
    def _write_atomic(resolved_path: Path, data: bytes) -> None:
        """Write to a temporary file beside the destination, then replace it (write_file, edit_file)."""
        temporary_path: Path | None = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved_path.parent,
                prefix=".aletheia-",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = Path(file.name)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())

            temporary_path.replace(resolved_path)

        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


# ---- edit_file relaxed matching (D-120) ----

# Codex apply-patch's table: dashes, quotes and special spaces compared as plain ASCII (tier 3 only).
_PUNCTUATION = str.maketrans({
    **{c: "-" for c in "‐‑‒–—―−"},
    **{c: "'" for c in "‘’‚‛"},
    **{c: '"' for c in "“”„‟"},
    **{c: " " for c in "            　"},
})
_TIERS = (
    ("trailing_space", lambda line: line.rstrip()),
    ("indent", lambda line: line.strip()),
    ("unicode", lambda line: line.strip().translate(_PUNCTUATION)),
)
_CLOSEST_LINES, _CLOSEST_CHARS, _CLOSEST_TOTAL = 5, 200, 2000


def _blank(line: str) -> bool:
    return not line.strip()


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]


def _trim_blank(lines: list[str]) -> tuple[list[str], int, int]:
    """Lines without leading and trailing blank lines, and how many were dropped at each end."""
    start, end = 0, len(lines)
    while start < end and _blank(lines[start]):
        start += 1
    while end > start and _blank(lines[end - 1]):
        end -= 1
    return lines[start:end], start, len(lines) - end


def _indent_shift(old_lines: list[str], file_lines: list[str]) -> tuple[str, str] | None:
    """('deeper' | 'shallower' | 'same', prefix) when every non-blank line differs by one prefix."""
    shift = None
    for o, f in zip(old_lines, file_lines):
        if _blank(o):
            continue
        io, i_f = _indent(o), _indent(f)
        if i_f == io:
            current = ("same", "")
        elif i_f.endswith(io):
            current = ("deeper", i_f[:len(i_f) - len(io)])
        elif io.endswith(i_f):
            current = ("shallower", io[:len(io) - len(i_f)])
        else:
            return None
        if shift is None:
            shift = current
        elif shift != current:
            return None
    return shift or ("same", "")


def _relaxed_edit(text: str, old: str, new: str):
    """(updated text, result) for the one relaxed match of old, or None when no tier matches once.

    Raises ValueError when a tier matches more than once (the wider tiers are not tried) or
    when new cannot take the file's indentation."""
    old_lines, lead, trail = _trim_blank(old.replace("\r\n", "\n").split("\n"))
    if not old_lines:
        return None
    pieces = text.split("\n")
    file_lines = [p[:-1] if p.endswith("\r") else p for p in pieces]
    offsets, position = [], 0
    for piece in pieces:
        offsets.append(position)
        position += len(piece) + 1
    k = len(old_lines)
    for tier, key in _TIERS:
        wanted = [key(line) for line in old_lines]
        hits = []
        for i in range(len(file_lines) - k + 1):
            window = file_lines[i:i + k]
            if [key(line) for line in window] != wanted:
                continue
            shift = ("same", "") if tier == "trailing_space" else _indent_shift(old_lines, window)
            if shift is not None:
                hits.append((i, shift))
        if len(hits) > 1:
            raise ValueError(f"old text appears {len(hits)} times when spacing differences are ignored; "
                             "include more surrounding lines")
        if not hits:
            continue
        (i, (direction, prefix)), = hits
        new_lines = new.replace("\r\n", "\n").split("\n")
        if old.replace("\r\n", "\n").endswith("\n") and new_lines and new_lines[-1] == "":
            new_lines.pop()
        while lead and new_lines and _blank(new_lines[0]):
            new_lines.pop(0)
            lead -= 1
        while trail and new_lines and _blank(new_lines[-1]):
            new_lines.pop()
            trail -= 1
        if direction == "deeper":
            new_lines = [line if _blank(line) else prefix + line for line in new_lines]
        elif direction == "shallower":
            if any(not _blank(line) and not line.startswith(prefix) for line in new_lines):
                raise ValueError("old matched with different indentation, but new does not share old's "
                                 "indentation; read the lines again with read_file and copy them exactly")
            new_lines = [line if _blank(line) else line[len(prefix):] for line in new_lines]
        last = i + k - 1
        eol = "\r\n" if "\r\n" in text else "\n"
        start = offsets[i]
        end = offsets[last] + len(file_lines[last])
        replacement = eol.join(new_lines)
        if not new_lines and last + 1 < len(pieces):
            end = offsets[last + 1]      # deleting whole lines takes their line ends too
        updated = text[:start] + replacement + text[end:]
        done = {"replacements": 1, "line": i + 1, "last_line": last + 1, "match": tier}
        if direction != "same":
            done["indent"] = direction
        return updated, done
    return None


def _not_found_message(text: str, old: str, new: str) -> str:
    """The not-found error, with the closest real lines and a hint when new is already there."""
    message = "old text not found; read the lines again with read_file and copy them exactly"
    first = next((line.strip() for line in old.replace("\r\n", "\n").split("\n") if line.strip()), "")
    scored = []
    if first:
        matcher = difflib.SequenceMatcher(autojunk=False)
        matcher.set_seq2(first)
        for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
            stripped = line.strip()
            if not stripped:
                continue
            matcher.set_seq1(stripped)
            if matcher.real_quick_ratio() < 0.6 or matcher.quick_ratio() < 0.6:
                continue
            ratio = matcher.ratio()
            if ratio >= 0.6:
                scored.append((-ratio, number, line))
    if scored:
        best = sorted(sorted(scored)[:_CLOSEST_LINES], key=lambda item: item[1])
        listing = "\n".join(f"{number}: {line[:_CLOSEST_CHARS]}" for _, number, line in best)
        message += ". Closest lines in the file:\n" + listing[:_CLOSEST_TOTAL]
    if new.strip() and new in text:
        message += "\nnew already appears in the file; the change may already be made, read it to check."
    return message
