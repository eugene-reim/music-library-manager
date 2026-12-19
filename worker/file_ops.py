import errno
import os
import shutil
from pathlib import Path
from uuid import uuid4


def safe_move(source, destination):
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
        try:
            source.unlink()
        except Exception:
            try:
                destination.unlink()
            except OSError:
                pass
            raise
        return
    except OSError as error:
        if error.errno == errno.EEXIST:
            raise
        if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
            raise
    mode = source.stat().st_mode & 0o777
    temporary = destination.parent / f".{destination.name}.tmp-{uuid4().hex}"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), mode)
        os.link(temporary, destination)
        temporary.unlink()
        try:
            source.unlink()
        except Exception:
            try:
                destination.unlink()
            except OSError:
                pass
            raise
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
