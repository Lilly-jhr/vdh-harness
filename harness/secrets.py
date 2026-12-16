"""At-rest protection for secrets the harness must persist (world tokens in order rows).

The key lives at ``$WORKDIR/secrets/harness.key`` (mode 0600). It is generated on first start and is
never logged or passed to child processes. Builders never see ``$WORKDIR``, because bwrap does not
mount it (PLAN.md D6). The point is that a dump of the order store, a log line or an exported file
never contains a usable token.
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, workdir: Path):
        d = Path(workdir) / "secrets"
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        kp = d / "harness.key"
        if not kp.exists():
            fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(Fernet.generate_key())
        self._f = Fernet(kp.read_bytes().strip())

    def seal(self, plaintext: str | bytes) -> bytes:
        if isinstance(plaintext, str):
            plaintext = plaintext.encode("utf-8")
        return self._f.encrypt(plaintext)

    def open(self, token: bytes) -> str:
        try:
            return self._f.decrypt(token).decode("utf-8")
        except InvalidToken as e:
            raise ValueError("sealed value cannot be opened with this harness key") from e
