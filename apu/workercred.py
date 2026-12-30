"""A one-use inherited pipe gives a worker its own checked credential, never the owner reference."""
from __future__ import annotations

import os
import stat

from apuq.cli import secrets
from apuq.cli.out import AUTH, CliError
from apuq.http import TOKEN_PATTERN
from apu.harness import ChildEnv


def worker_environment(owner):
    """Remove the owner store reference and owner value before exec, including aliases."""
    owner_path = os.environ.get('APU_TOKEN_FILE')

    def names_owner(text):
        return bool((owner_path and owner_path in text) or owner.reveal() in text)

    return ChildEnv({key: value for key, value in os.environ.items()
                     if key != 'APU_TOKEN_FILE' and not names_owner(key) and not names_owner(value)})


def credential_pipe(identity):
    """Read through APUQ's identity/home/file checks; return only a private read descriptor."""
    secrets._check_identity(identity, worker=True)
    token = secrets.read_token(identity)
    read_fd, write_fd = os.pipe()
    try:
        view = memoryview(token.reveal().encode('ascii'))
        while view:
            written = os.write(write_fd, view)
            if written <= 0:
                raise OSError()
            view = view[written:]
    except Exception:
        os.close(read_fd)
        raise CliError(AUTH, 'the worker credential channel failed',
                       'the identity credential could not be passed privately') from None
    finally:
        os.close(write_fd)
    return read_fd


def read_credential(fd):
    """Consume and close the inherited pipe before starting any harness child."""
    if type(fd) is not int or fd < 3:
        raise CliError(AUTH, 'the worker credential channel is refused', 'a private inherited pipe is required')
    try:
        st = os.fstat(fd)
        if not stat.S_ISFIFO(st.st_mode) or st.st_uid != os.getuid():
            raise OSError()
        token = secrets.Secret(os.read(fd, 4099).decode('ascii', 'replace'))
    except OSError:
        raise CliError(AUTH, 'the worker credential channel is refused',
                       'the inherited reference is not a readable private pipe') from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if not TOKEN_PATTERN.fullmatch(token.reveal()):
        raise CliError(AUTH, 'the worker credential channel is refused',
                       'the pipe did not hold an identity credential')
    return token
