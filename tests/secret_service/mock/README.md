# libsecret's mock Secret Service (vendored)

These five files are copied unchanged from libsecret 0.21.7
(`libsecret/mock/` in https://gitlab.gnome.org/GNOME/libsecret, fetched from
Debian's `libsecret 0.21.7-1` source). Each keeps its own licence header:

| File | Licence |
| --- | --- |
| `__init__.py` | LGPL-2.1-or-later, Copyright 2012 Red Hat Inc. |
| `service.py`, `dh.py` | LGPL-2.0-or-later, Copyright 2011 Stef Walter (`dh.py` also uses public-domain tlslite code) |
| `aes.py` | Apache-2.0, SlowAES, Copyright 2008 Josh Davis, Alex Martelli |
| `hkdf.py` | GPL-2.0-or-later or TGPPL-1.0, Zooko O'Whielacronx |

All are compatible with SSH Pilot's GPL-3.0. Do not edit them: wrap
behaviour in `../run_mock_service.py` instead, so a later update can be
copied over as is. The package must stay named `mock`, because
`service.py` imports `from mock import aes, dh, hkdf`.

Known upstream quirks: `service.py` parses `sys.argv` at import and rejects
any option, and prompts always complete (never dismissed).
