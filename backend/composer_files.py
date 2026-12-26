"""Make selected uploads readable for the lifetime of one native CLI invocation."""
from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import re
import secrets
import shutil
import stat


class Unavailable(Exception):
    pass


def _dir(stack, name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _remove(operation, name, parent):
    # The CLI may already have moved a file. Never follow links or delete a tree.
    with suppress(OSError):
        operation(name, dir_fd=parent)


def _prepare(stack, task, cwd, uploads, output):
    source = _dir(stack, uploads)
    target = None
    if task.managed_workspace and not task.external:
        if (Path(task.id).name != task.id or task.id in ("", ".", "..")
                or Path(cwd) != Path(output).absolute() / task.id):
            raise ValueError("workspace changed")
        target = _dir(stack, task.id, _dir(stack, output))
    paths = []
    for item in task.files:
        path = Path(item)
        match = re.fullmatch(r"[0-9a-f]{32}-([^/\\\x00-\x1f]+)", path.name)
        if path.parent != uploads or not match or match[1] in (".", ".."):
            raise ValueError("invalid upload")
        name = match[1]
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source)
        with os.fdopen(fd, "rb") as src:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError("invalid upload")
            if target is None:
                # User-selected projects and native sessions must remain untouched.
                paths.append(str(path))
                continue
            # Each file gets its own private folder, even if two filenames match.
            if task.runtime == "claude":
                # Filenames must not end a quoted file mention or start another.
                name = re.sub(r'["@]', "_", name)
            folder = ".fa-input-" + secrets.token_hex(12)
            os.mkdir(folder, 0o700, dir_fd=target)
            stack.callback(_remove, os.rmdir, folder, target)
            dest = _dir(stack, folder, target)
            new = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=dest)
            stack.callback(_remove, os.unlink, name, dest)
            with os.fdopen(new, "wb") as dst:
                shutil.copyfileobj(src, dst)
            paths.append(str(Path(cwd) / folder / name))
    return paths


@contextmanager
def worker_prompt(text, task, cwd, uploads, output):
    if not task.files:
        yield text
        return
    with ExitStack() as stack:
        try:
            paths = _prepare(stack, task, cwd, uploads, output)
        except (ValueError, OSError) as error:
            raise Unavailable("本轮附件不可用，请重新添加文件。") from error
        if task.runtime == "claude" and task.managed_workspace and not task.external:
            # A bare pathname lets the model answer without reading anything.
            # Claude resolves quoted mentions itself, before the first model call.
            refs = [f'@"{Path(path).relative_to(cwd)}"' for path in paths]
        else:
            refs = [f"[附件: {path}]" for path in paths]
        yield text + "\n" + "\n".join(refs)
