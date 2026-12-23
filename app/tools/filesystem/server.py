"""Start from the project root with python -m app.tools.filesystem.server."""

import argparse
import errno
import functools
from pathlib import Path, PureWindowsPath

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from app.tools.filesystem.file_access import FileAccess
from app.tools.filesystem.read_record import READER_META, SHOWN_META, ReadRecord

# What each tool does to the workspace, for the host (D-087).
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

_SHOWN_PATH_CHARS = 200
_LINE_NOTE_CHARS = 100      # room for read_file's "[lines ...]" note


def _plain_error(exc: OSError, path) -> OSError:
    """The same kind of error, saying what happened without the host's absolute paths (D-130)."""
    if exc.errno == errno.ENOSPC:
        return OSError("no space left on the disk")
    kinds = (
        (FileNotFoundError, "file or directory not found"),
        (PermissionError, "access denied, or the file is in use"),
        (FileExistsError, "file already exists (overwrite is false)"),
        (NotADirectoryError, "not a directory"),
        (IsADirectoryError, "is a directory"),
    )
    kind, text = next(((k, t) for k, t in kinds if isinstance(exc, k)), (OSError, None))
    if text is None:
        text = ("the file system refused this path" if exc.errno in (errno.EINVAL, errno.ENAMETOOLONG)
                else "the file system reported an error")
    if not isinstance(path, str):
        return kind(text)
    if path.startswith("/") or PureWindowsPath(path).anchor:
        return kind(f"{text}: the given path")
    shown = path if len(path) <= _SHOWN_PATH_CHARS else path[:_SHOWN_PATH_CHARS] + "..."
    return kind(f"{text}: {shown!r}")


def _host_free(function):
    """FastMCP sends str(exception) to the model, and system errors name absolute paths (D-130).

    Our own messages (ValueError, TypeError, an OSError without errno) pass unchanged; a system
    error is reworded; anything unexpected is reduced to its type name, as in the loop (D-033).
    """
    @functools.wraps(function)
    def call(**arguments):
        try:
            return function(**arguments)
        except OSError as exc:
            if exc.errno is None and exc.filename is None:
                raise
            raise _plain_error(exc, arguments.get("path")) from exc
        except (ValueError, TypeError):
            raise
        except Exception as exc:
            raise RuntimeError(f"the tool failed: {type(exc).__name__}") from exc
    return call


def _caller(ctx: Context | None) -> tuple[str, int | None]:
    """The loop that calls and how many characters of a result it sees whole (None: any length).
    The host sends them beside the arguments, so the model neither sees nor sets them (D-138)."""
    try:
        extra = ctx.request_context.meta.model_extra or {}
    except (AttributeError, ValueError):              # called directly, without a request
        extra = {}
    shown = extra.get(SHOWN_META)
    return str(extra.get(READER_META, "")), shown if type(shown) is int else None


def _part_to_read(lines: list[str], first: int, shown: int | None) -> int | None:
    """How many lines from first fit into one result shown whole; None when not even one does."""
    if shown is None:
        return len(lines) - first + 1
    room, count = shown - _LINE_NOTE_CHARS, 0
    for line in lines[first - 1:]:
        room -= len(line)
        if room < 0:
            break
        count += 1
    return count or None


def create_server(
    root: Path,
    *,
    write_root: Path | None = None,
    max_read_bytes: int = 64 * 1024,
    max_write_bytes: int = 64 * 1024,
    denied: tuple = (),
) -> FastMCP:
    file_access = FileAccess(
        root=root,
        write_root=write_root,
        max_read_bytes=max_read_bytes,
        max_write_bytes=max_write_bytes,
        denied=tuple(denied),
    )
    mcp = FastMCP("AletheiaFilesystem")
    record = ReadRecord()                 # what each loop has read; gates write_file (D-138)

    def tool(annotations: ToolAnnotations):
        """Register a tool; every tool goes through _host_free."""
        return lambda function: mcp.tool(annotations=annotations)(_host_free(function))

    @tool(READ)
    def read_file(path: str, start_line: int | None = None, max_lines: int | None = None,
                  ctx: Context = None) -> str:
        """Read a text file relative to the configured READ root.

        Absolute paths and parent traversal are forbidden. Reads are bounded
        by the configured byte limit. Unicode BOMs are recognized; otherwise
        UTF-8 is tried before GB18030. The file must already exist.
        Optional start_line (1-based) and max_lines read a range of lines; the
        result then ends with a note like "[lines 1-200 of 540; continue with
        start_line=201]". Use them for long files instead of reading saved copies.
        To find where something is defined or used, call search_files first and
        read only the lines around its matches.
        """
        text, (real, data, first, last, total) = file_access.read_lines(path, start_line, max_lines)
        reader, shown = _caller(ctx)
        # A longer result reaches the model as a preview: its lines were not seen.
        record.read(reader, real, data, first, last, total, shown=shown is None or len(text) <= shown)
        return text

    @tool(READ)
    def search_files(pattern: str, path: str = ".", glob: str | None = None, regex: bool = False,
                     ignore_case: bool = False, max_results: int = 50) -> dict:
        """Find lines containing pattern in text files under path (a directory or one file)
        relative to the READ root. Returns matches as {path, line, text}, plus how many files
        were searched or skipped and whether results were cut off.

        pattern is plain text unless regex=true. glob filters file names or paths, e.g.
        "*.py" or "app/agent/*.py". max_results is 1-200 (default 50). Hidden, secret and
        cache directories, binary files and files over the read limit are skipped.
        Use it to locate a function or name, then read_file(path, start_line=line-20,
        max_lines=80) around the match instead of reading whole files.
        """
        return file_access.search_files(pattern, path=path, glob=glob, regex=regex,
                                        ignore_case=ignore_case, max_results=max_results)

    if write_root is not None:
        read_root = root.resolve(strict=True)
        output_root = write_root.resolve(strict=True)

        def readable(path):
            destination = output_root / path
            if destination.is_relative_to(read_root):
                return destination.relative_to(read_root).as_posix()
            return None

        def require_seen(path, destination, reader, shown):
            """Refuse to replace content the calling loop has not seen in full (D-138)."""
            read_path = readable(path)
            if read_path is None or not destination.is_file():
                return                    # outside the READ root it could never be read
            name = path if len(path) <= _SHOWN_PATH_CHARS else path[:_SHOWN_PATH_CHARS] + "..."
            other = "Write to a new file name instead."
            if destination.stat().st_size > max(max_read_bytes, max_write_bytes):
                raise ValueError(f"not written: {name!r} exists and is too large to read, so replacing it "
                                 f"would lose content you have not seen. {other}")
            data = destination.read_bytes()
            problem = record.problem(reader, destination, data)
            if problem is None:
                return
            kind, line = problem
            try:
                if len(data) > max_read_bytes:
                    raise ValueError("over the read limit")
                lines = file_access._decode(data).splitlines(keepends=True)
            except ValueError:
                raise ValueError(f"not written: {name!r} exists and read_file cannot read it, so replacing "
                                 f"it would lose content you have not seen. {other}") from None
            count = _part_to_read(lines, line, shown)
            if count is None:
                raise ValueError(f"not written: line {line} of {name!r} is too long to be shown to you whole, "
                                 "so replacing the file would lose content you have not seen. "
                                 "Change part of it with edit_file.")
            what = {"unread": f"{name!r} exists and you have not read it",
                    "changed": f"{name!r} has changed since you read it",
                    "partial": f"you have not seen all of {name!r} (next unread line: {line})"}[kind]
            to_end = line - 1 + count >= len(lines)
            part = "" if line == 1 and to_end else f", start_line={line}, max_lines={count}"
            raise ValueError(f"not written: {what}. Read it with read_file(path={read_path!r}{part})"
                             f"{'' if to_end else ' and continue to the end'}, or change part of it with edit_file.")

        @tool(WRITE)
        def write_file(path: str, content: str, overwrite: bool = False, ctx: Context = None) -> str:
            """Write UTF-8 text relative to the configured WRITE root.

            Use it for new files and for rewriting a whole file; to change part of an
            existing file, use edit_file. The WRITE root may differ from the READ root.
            Parents must exist. Existing files are protected unless overwrite=true, and then
            you must have read all of the current file with read_file (a long file in parts).
            Empty content is allowed. Links, traversal and oversized content are rejected.
            This replaces content; it never appends. On success, a read_file
            path is returned when the destination is also within the READ root.
            """
            reader, shown = _caller(ctx)
            if overwrite is True and isinstance(content, str):
                require_seen(path, file_access.resolve_write_path(path), reader, shown)
            try:
                real = file_access.write_file(path=path, content=content, overwrite=overwrite)
            except FileExistsError as exc:
                if readable(path) is None:
                    raise
                raise FileExistsError(f"{_plain_error(exc, path)}; to replace it, read all of it first and set "
                                      "overwrite=true; to change part of it, use edit_file") from exc
            record.wrote(reader, real, content.encode("utf-8"))
            read_path = readable(path)
            if read_path is not None:
                return f"File written successfully. Read it with read_file(path={read_path!r})."
            return "File written successfully. The destination is outside the configured READ root."

        @tool(WRITE)
        def edit_file(path: str, old: str, new: str, replace_all: bool = False, ctx: Context = None) -> str:
            """Change part of an existing UTF-8 file under the WRITE root by replacing text (D-087).

            old is the exact text to replace, copied from read_file (without its line note);
            it must appear exactly once, so include enough surrounding lines to make it
            unique, or set replace_all=true to replace every occurrence. new replaces it
            (it may be empty to delete). Prefer this to rewriting a whole file with
            write_file. Line ends may be written as \\n in a file that uses \\r\\n. Small
            differences in trailing spaces, indentation and quotes are tolerated; several
            matches are still refused.
            """
            done, (real, before, after) = file_access.change_file(path, old, new, replace_all)
            record.edited(_caller(ctx)[0], real, before, after)
            text = (f"Edited {path}: replaced {done['replacements']} occurrence(s) starting at "
                    f"line {done['line']}.")
            match = done.get("match")
            if match is not None:
                # Relaxed match (D-120): fixed wording, also read by the host to count tiers.
                lines = f"replaced lines {done['line']}-{done['last_line']}."
                if match == "trailing_space":
                    text += f" Matched ignoring trailing whitespace; {lines}"
                elif match == "indent":
                    text += (f" Matched ignoring indentation (the file is indented "
                             f"{'more' if done.get('indent') == 'deeper' else 'less'}; new was shifted "
                             f"to match); {lines}")
                else:
                    text += f" Matched after normalizing quotes, dashes and special spaces; {lines}"
            read_path = readable(path)
            if read_path is not None:
                text += (f" Read it with read_file(path={read_path!r}, "
                         f"start_line={max(1, done['line'] - 5)}, max_lines=40).")
            return text

    @tool(READ)
    def list_directory(path: str = ".", offset: int = 0, limit: int = 50) -> dict:
        """List files and directories under the configured READ root.

        Secret files such as .env and closed folders are never listed, whether or not they
        exist. When asked about one, do not say it is missing: say that such files are
        protected and that you cannot see whether it exists or what it contains.
        """
        return file_access.list_directory(path=path, offset=offset, limit=limit)

    from app.tools.git_access import GIT_BLAME_DEFAULT_LINES, GIT_LOG_DEFAULT, GitAccess
    git = GitAccess.detect(root, tuple(denied))
    if git is not None:
        @tool(READ)
        def git_status() -> str:
            """Show git branch and working-tree changes under the configured READ root (read-only).

            Secret files and closed folders are excluded.
            """
            return git.status()

        @tool(READ)
        def git_log(
            path: str | None = None,
            ref: str | None = None,
            max_count: int = GIT_LOG_DEFAULT,
            since: str | None = None,
            author: str | None = None,
            grep: str | None = None,
            pickaxe: str | None = None,
        ) -> str:
            """List recent git commits under the configured READ root (read-only).

            Secret files and closed folders are excluded. max_count is 1-50 (default 20).
            Use pickaxe to find commits that added or removed a given string. Narrow with
            path when output is truncated.
            """
            return git.log(
                path=path, ref=ref, max_count=max_count,
                since=since, author=author, grep=grep, pickaxe=pickaxe,
            )

        @tool(READ)
        def git_diff(
            path: str | None = None,
            base: str | None = None,
            target: str | None = None,
            staged: bool = False,
            stat_only: bool = False,
        ) -> str:
            """Show git diff under the configured READ root (read-only).

            Secret files and closed folders are excluded. Set staged=true for staged
            changes, or pass base (and optional target) to compare commits. Use path or
            stat_only=true when output is too long.
            """
            return git.diff(path=path, base=base, target=target, staged=staged, stat_only=stat_only)

        @tool(READ)
        def git_show(
            ref: str,
            path: str | None = None,
            stat_only: bool = False,
        ) -> str:
            """Show one git commit's message and changes under the configured READ root (read-only).

            Secret files and closed folders are excluded. Use path or stat_only=true when
            output is too long.
            """
            return git.show(ref=ref, path=path, stat_only=stat_only)

        @tool(READ)
        def git_blame(
            path: str,
            start_line: int = 1,
            max_lines: int = GIT_BLAME_DEFAULT_LINES,
        ) -> str:
            """Show the last commit, date and author for each line of a file under the READ root (read-only).

            Secret files and closed folders are refused. max_lines is 1-400 (default 80).
            """
            return git.blame(path=path, start_line=start_line, max_lines=max_lines)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Aletheia stdio filesystem MCP server")
    parser.add_argument("--root", type=Path, required=True, help="Existing absolute READ directory")
    parser.add_argument("--write-root", type=Path, help="Existing absolute WRITE directory; omitted means read-only")
    parser.add_argument("--max-read-bytes", type=int, default=64 * 1024)
    parser.add_argument("--max-write-bytes", type=int, default=64 * 1024)
    parser.add_argument("--deny", type=Path, action="append", default=[],
                        help="A folder the agent may never read or write (repeatable)")
    args = parser.parse_args()
    try:
        server = create_server(
            args.root,
            write_root=args.write_root,
            max_read_bytes=args.max_read_bytes,
            max_write_bytes=args.max_write_bytes,
            denied=tuple(args.deny),
        )
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()



