import argparse
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
import zlib


def _load_rhwp_wasm_sha256():
    try:
        from scripts.install_rhwp import RHWP_WASM_SHA256
        return RHWP_WASM_SHA256
    except ModuleNotFoundError:
        spec = importlib.util.spec_from_file_location("install_rhwp", Path(__file__).with_name("install_rhwp.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.RHWP_WASM_SHA256


RHWP_WASM_SHA256 = _load_rhwp_wasm_sha256()
ROOT = Path(__file__).resolve().parents[1]
RESTIC_VERSION = "0.20.0"
RESTIC_MEMBER = f"restic_{RESTIC_VERSION}_windows_amd64.exe"
RESTIC_NOTICE_NAME = "RESTIC-THIRD-PARTY-NOTICES.txt"
NODE_VERSION = "22.24.0"
NODE_ZIP_NAME = f"node-v{NODE_VERSION}-win-x64.zip"
NODE_EXE_SHA256 = "f691be7921d1e32d13307f3ed4ef16958d2ea36b69586c5a51043cbd220ca825"
NODE_LICENSE_NAME = "NODE-LICENSE.txt"
KORDOC_VERSION = "4.26.26"
KORDOC_TARBALL_NAME = f"kordoc-{KORDOC_VERSION}.tgz"
KORDOC_TARBALL_SHA256 = "1447a8cc387432203ac4b4a7ac1577345d88959a00adb5c84eff8b5a2c1cdaca"
KORDOC_ZIP_SHA256 = "2ce587bd21a51796316be5cb4e320c862eb813b6beebefd4a897dbade7ddbfae"
KORDOC_CLI_SHA256 = "d38b56149ce61478443871ce455d4de2e0ac77c2d90a82646d8b1e9420f4c28c"
KORDOC_LICENSE_NAME = "KORDOC-LICENSE.txt"
KORDOC_NOTICE_NAME = "KORDOC-THIRD-PARTY-NOTICES.txt"
DOCFIT_LICENSE = "hwp-auto-docfit.LICENSE"
INPUTS = {
    "restic.zip": (f"https://github.com/restic/restic/releases/download/v{RESTIC_VERSION}/"
                   f"restic_{RESTIC_VERSION}_windows_amd64.zip",
                   "bba9061c3dce081701ab353ec8cb73a78be73b71a538aad560f2d1067602b7fe"),
    "node.zip": (f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_ZIP_NAME}",
                 "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366"),
    "kordoc.tgz": (f"https://registry.npmjs.org/kordoc/-/{KORDOC_TARBALL_NAME}",
                   KORDOC_TARBALL_SHA256),
    DOCFIT_LICENSE: ("https://raw.githubusercontent.com/haijun93/HWP_AutoDocFit/"
                     "791b31af8ba66b726292def12d1f6f5740143396/LICENSE",
                     "9622e3874ecab83ce3c7f789b3f326a63b576d1df5136615a0a091bbcf88ed85"),
    "tzdata.whl": ("https://files.pythonhosted.org/packages/0a/66/"
                   "9a06c2227fedfd4919f0eaaa8b94377d9730882a7e4f95823c9a331ab5e1/tzdata-2026.6-py2.py3-none-any.whl",
                   "0a10eec6e13ef16b627fabed9a5f2ba61a62b1c67f327305f4e7e412a70b4aec"),
    "cryptography.whl": ("https://files.pythonhosted.org/packages/18/83/"
                         "bf4889a36372945397435ab22b9129de03c8c3c6ae5f511fdb160e97797f/"
                         "cryptography-51.0.1-cp311-abi3-win_amd64.whl",
                         "4cff43c6fde29acf0466adca952a9be5832e08fc4486d2e2bc500578b15c4854"),
    "cffi.whl": ("https://files.pythonhosted.org/packages/60/a6/"
                 "8b149b2c3f2e11aaa1618ef64500b45f50f22c57a977a4dff1aff1f91042/"
                 "cffi-2.1.1-cp313-cp313-win_amd64.whl",
                 "1aa5645c30469b09530c4ebca77ebf8f17618293c58f8549cb1a543a50236e7d"),
    "pycparser.whl": ("https://files.pythonhosted.org/packages/b6/ae/"
                      "315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/"
                      "pycparser-3.12-py3-none-any.whl",
                      "a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e"),
    "pyyaml.whl": ("https://files.pythonhosted.org/packages/97/c9/"
                   "39d5b874e8b28845e4ec2202b5da735d0199dbe5b8fb85f91398814a9a46/"
                   "pyyaml-6.0.3-cp313-cp313-win_amd64.whl",
                   "79005a0d97d5ddabfeeea4cf676af11e647e41d81c9a7722a193022accdb6b7c"),
    "psycopg.whl": ("https://files.pythonhosted.org/packages/52/5d/"
                    "a7957d1b5484f8e5094a15b1a400929324f978b670bd4a95179e1a012ec2/"
                    "psycopg-3.3.9-py3-none-any.whl",
                    "d2d7d04a1ce6dab4f5b27316bea3b52585cafa2f2d631e5b09dd69823f5c26f6"),
    "psycopg-binary.whl": ("https://files.pythonhosted.org/packages/9e/97/"
                           "06d96b1e9c1b2369cd9d7ada4c70f0649df7c542b8c5da5bb01bacf05eaf/"
                           "psycopg_binary-3.3.9-cp313-cp313-win_amd64.whl",
                           "417c3fe0ac2079a82a8c72ba214a65c66c22036a5d2d8c24c77c5708a58938b9"),
    "python.zip": ("https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip",
                   "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"),
    "electron.zip": ("https://github.com/electron/electron/releases/download/v45.8.2/electron-v45.8.2-win32-x64.zip",
                     "995589212d0daceb6e37e828dcc565765c343aba9bf2b7acbc4f912c8b1be3b3"),
    "fuses.tgz": ("https://registry.npmjs.org/@electron/fuses/-/fuses-2.1.3.tgz",
                  "0ae60bdcbb9ef0a123508134e55c624bb477774a7528fb00fae31e52e541e9c7"),
    "ggml-base.bin": ("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin",
                      "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe"),
    "GPL-3.0.txt": ("https://www.gnu.org/licenses/gpl-3.0.txt",
                    "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986"),
    "POSTGRESQL-LICENSE.txt": ("https://raw.githubusercontent.com/postgres/postgres/REL_18_4/COPYRIGHT",
                               "3d6af92ff8a4c2cdf69afb1cf44edea727922f5cd0cf8b5f72b11cdecac8fdfd"),
    "PYTHON-THIRD-PARTY-NOTICES.txt": ("https://raw.githubusercontent.com/python/cpython/v3.13.17/Doc/license.rst",
                                       "952ac05720d7f1dcb63589b35eb0931b1442eb250230a4ad31198eddf0ad6abc"),
    "psycopg-3.3.9-source.tar.gz": ("https://github.com/psycopg/psycopg/archive/refs/tags/3.3.9.tar.gz",
                                    "d22836c3db05a20f19755d21188746c9289bc439abb14d8b103241b47c57f017"),
}
DOWNLOADED_LICENSE_FILES = ("GPL-3.0.txt", "POSTGRESQL-LICENSE.txt", "PYTHON-THIRD-PARTY-NOTICES.txt",
                            "psycopg-3.3.9-source.tar.gz")
ELECTRON_FFMPEG_SOURCE_NAME = "realminute-electron-45.8.2-ffmpeg-source.tar.gz"
ELECTRON_FFMPEG_SOURCE_TAR_SHA256 = "58e2ed02e5e3860c18b263b4c05e4b2a5aee9f28827fec779c37aa629de40191"
WHISPER_ZIP_SHA256 = "90d758bfb723ff92990df729b03c9eb353eb7d2fd4625e32bbd67ee10257b245"
WHISPER_BINARIES = ("whisper-cli.exe", "libwhisper.dll", "ggml.dll", "ggml-base.dll",
                    *(f"ggml-cpu-{variant}.dll" for variant in (
                        "alderlake", "cannonlake", "cascadelake", "cooperlake", "haswell", "icelake",
                        "ivybridge", "piledriver", "sandybridge", "sapphirerapids", "skylakex", "sse42",
                        "x64", "zen4")))
WHISPER_TEXTS = {"LICENSE.txt": "WHISPER-LICENSE.txt", "LICENSE-llvm.txt": "WHISPER-LLVM-LICENSE.txt",
                 "LICENSE-mingw-w64.txt": "WHISPER-MINGW-W64-RUNTIME.txt",
                 "BUILDINFO.txt": "WHISPER-BUILDINFO.txt"}
WHISPER_MODEL_LICENSE_NAME = "WHISPER-MODEL-LICENSE.txt"
WHISPER_THIRD_PARTY_NOTICE_NAME = "WHISPER-THIRD-PARTY-NOTICES.txt"
WHISPER_THIRD_PARTY_NOTICES = """Third-party code included in whisper.cpp v1.9.6
===============================================

In addition to whisper.cpp and ggml (WHISPER-LICENSE.txt), the LLVM runtime
(WHISPER-LLVM-LICENSE.txt), and the MinGW-w64 runtime
(WHISPER-MINGW-W64-RUNTIME.txt), the Windows whisper.cpp v1.9.6 build
incorporates or adapts the following third-party code.

1. YaRN (ggml/src/ggml-cpu/ops.cpp)
-----------------------------------
Source: https://github.com/jquesnelle/yarn (MIT License)
Reference in whisper.cpp v1.9.6: ggml/src/ggml-cpu/ops.cpp (lines 6081-6082)

MIT License

Copyright (c) 2023 Jeffrey Quesnelle and Bowen Peng

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

2. stb_vorbis.c (examples/stb_vorbis.c, included by examples/common-whisper.cpp)
--------------------------------------------------------------------------------
Source: https://github.com/nothings/stb
Reference in whisper.cpp v1.9.6: examples/stb_vorbis.c (dual license: MIT or Public Domain)

This software is available under 2 licenses -- choose whichever you prefer.
------------------------------------------------------------------------------
ALTERNATIVE A - MIT License
Copyright (c) 2017 Sean Barrett
Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to do
so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
------------------------------------------------------------------------------
ALTERNATIVE B - Public Domain (www.unlicense.org)
This is free and unencumbered software released into the public domain.
Anyone is free to copy, modify, publish, use, compile, sell, or distribute this
software, either in source code form or as a compiled binary, for any purpose,
commercial or non-commercial, and by any means.
In jurisdictions that recognize copyright laws, the author or authors of this
software dedicate any and all copyright interest in the software to the public
domain. We make this dedication for the benefit of the public at large and to
the detriment of our heirs and successors. We intend this dedication to be an
overt act of relinquishment in perpetuity of all present and future rights to
this software under copyright law.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN
ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
------------------------------------------------------------------------------

3. ARM optimized-routines (ggml/src/ggml-cpu/vec.h)
---------------------------------------------------
Source: https://github.com/ARM-software/optimized-routines
Reference in whisper.cpp v1.9.6: ggml/src/ggml-cpu/vec.h ("adapted from arm limited optimized routine")
License: MIT OR Apache-2.0 WITH LLVM-exception

MIT License
-----------

Copyright (c) 1999-2022, Arm Limited.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

If you elect Apache-2.0 WITH LLVM-exception instead of MIT, the Apache 2.0
terms appear in WHISPER-LLVM-LICENSE.txt and the LLVM exception is:

--- LLVM Exceptions to the Apache 2.0 License ----

As an exception, if, as a result of your compiling your source code, portions
of this Software are embedded into an Object form of such source code, you
may redistribute such embedded portions in such Object form without complying
with the conditions of Sections 4(a), 4(b) and 4(d) of the License.

In addition, if you combine or link compiled forms of this Software with
software that is licensed under the GPLv2 ("Combined Software") and if a
court of competent jurisdiction determines that the patent provision (Section
3), the indemnity provision (Section 9) or other Section of the License
conflicts with the conditions of the GPLv2, you may retroactively and
prospectively choose to deem waived or otherwise exclude such Section(s) of
the License, but only in their entirety and only with respect to the Combined
Software.
"""
CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME = "CRYPTOGRAPHY-THIRD-PARTY-NOTICES.txt"
CRYPTOGRAPHY_THIRD_PARTY_NOTICES = """Third-party notices for cryptography 51.0.1 (Windows wheel)
===========================================================

The cryptography wheel (cryptography-51.0.1-cp311-abi3-win_amd64.whl) ships
its own license files under:
  python/cryptography-51.0.1.dist-info/licenses/LICENSE
  python/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE
  python/cryptography-51.0.1.dist-info/licenses/LICENSE.BSD
and its CycloneDX SBOMs under:
  python/cryptography-51.0.1.dist-info/sboms/sbom.json
  python/cryptography-51.0.1.dist-info/sboms/cryptography-rust.cyclonedx.json

1. OpenSSL 4.1.1 (statically linked)
-------------------------------------
Source: https://github.com/openssl/openssl/releases/download/openssl-4.1.1/openssl-4.1.1.tar.gz
SHA-256: cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62
Build flags: no-zlib no-shared no-module no-comp no-apps no-docs no-sm2-precomp no-atexit
License: Apache License, Version 2.0
  Full license text: python/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE
  (identical to OpenSSL 4.1.1 LICENSE.txt sections 1-9).

The cffi wheel loads no libffi DLL: libffi (MIT) is linked into
_cffi_backend. Its license text is in python.zip-LICENSE.txt.

Authors
=======

This is the list of OpenSSL authors for copyright purposes.
It does not necessarily list everyone who has contributed code,
since in some cases, their employer may be the copyright holder.
To see the full list of contributors, see the revision history in
source control.

Groups
------

 * OpenSSL Software Services, Inc.
 * OpenSSL Software Foundation, Inc.
 * Google LLC

Individuals
-----------

 * Andy Polyakov
 * Ben Laurie
 * Ben Kaduk
 * Bernd Edlinger
 * Bodo Möller
 * David Benjamin
 * David von Oheimb
 * Dmitry Belyavskiy (Дмитрий Белявский)
 * Emilia Käsper
 * Eric Young
 * Geoff Thorpe
 * Holger Reif
 * Kurt Roeckx
 * Lutz Jänicke
 * Mark J. Cox
 * Matt Caswell
 * Matthias St. Pierre
 * Nicola Tuveri
 * Nils Larsch
 * Patrick Steuer
 * Paul Dale
 * Paul C. Sutton
 * Paul Yang
 * Ralf S. Engelschall
 * Rich Salz
 * Richard Levitte
 * Shane Lontis
 * Stephen Henson
 * Steve Marquess
 * Tim Hudson
 * Tomáš Mráz
 * Ulf Möller
 * Valerii Krygin
 * Viktor Dukhovni

2. Rust crates listed in cryptography-rust.cyclonedx.json
---------------------------------------------------------
Components included in the wheel SBOM (40 total: 7 internal cryptography-*
crates under Apache-2.0 OR BSD-3-Clause, and 33 external crates). For
dual-licensed crates that offer GPL-2.0-only as an alternative (self_cell 1.3.0),
Apache-2.0 is elected. Full Apache-2.0 text:
  python/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE

  - cryptography-cffi 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-crypto 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-keepalive 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-key-parsing 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-openssl 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-x509 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - cryptography-x509-verification 0.51.1 (Apache-2.0 OR BSD-3-Clause)
  - asn1 0.25.1 (BSD-3-Clause)
  - asn1_derive 0.25.1 (BSD-3-Clause)
  - base64 0.23.1 (MIT OR Apache-2.0)
  - bitflags 2.13.2 (MIT OR Apache-2.0)
  - cc 1.12.0 (MIT OR Apache-2.0)
  - cfg-if 1.0.5 (MIT OR Apache-2.0)
  - find-msvc-tools 0.1.16 (MIT OR Apache-2.0)
  - foreign-types-shared 0.1.1 (MIT OR Apache-2.0)
  - foreign-types 0.3.2 (MIT OR Apache-2.0)
  - heck 0.5.0 (MIT OR Apache-2.0)
  - itoa 1.0.19 (MIT OR Apache-2.0)
  - libc 0.2.191 (MIT OR Apache-2.0)
  - once_cell 1.21.4 (MIT OR Apache-2.0)
  - openssl-macros 0.1.1 (MIT OR Apache-2.0)
  - openssl-sys 0.9.118 (MIT)
  - openssl 0.10.82 (Apache-2.0)
  - pem 4.0.0 (MIT)
  - pkg-config 0.3.34 (MIT OR Apache-2.0)
  - portable-atomic 1.15.0 (Apache-2.0 OR MIT)
  - proc-macro2 1.0.107 (MIT OR Apache-2.0)
  - pyo3-build-config 0.30.1 (MIT OR Apache-2.0)
  - pyo3-ffi 0.30.1 (MIT OR Apache-2.0)
  - pyo3-macros-backend 0.30.1 (MIT OR Apache-2.0)
  - pyo3-macros 0.30.1 (MIT OR Apache-2.0)
  - pyo3 0.30.1 (MIT OR Apache-2.0)
  - quote 1.0.47 (MIT OR Apache-2.0)
  - self_cell 1.3.0 (Apache-2.0 OR GPL-2.0-only)
  - shlex 2.0.1 (MIT OR Apache-2.0)
  - syn 2.0.119 (MIT OR Apache-2.0)
  - syn 3.0.10 (MIT OR Apache-2.0)
  - target-lexicon 0.13.6 (Apache-2.0 WITH LLVM-exception)
  - unicode-ident 1.0.27 ((MIT OR Apache-2.0) AND Unicode-3.0)
  - vcpkg 0.2.15 (MIT OR Apache-2.0)

3. Verbatim notices and license texts from external Rust crates
---------------------------------------------------------------
(Full Apache-2.0 texts for Apache-2.0 / MIT-or-Apache-2.0 crates are omitted
below to avoid duplication; the Apache-2.0 text is in LICENSE.APACHE above.
The 7 internal cryptography-* crates are covered by LICENSE, LICENSE.APACHE,
and LICENSE.BSD above.)


[asn1 0.25.1 (LICENSE), asn1_derive 0.25.1 (LICENSE)]

Copyright (c) Alex Gaynor and individual contributors.
All rights reserved.

Redistribution and use in source and binary forms, with or without modification,
are permitted provided that the following conditions are met:

    1. Redistributions of source code must retain the above copyright notice,
       this list of conditions and the following disclaimer.

    2. Redistributions in binary form must reproduce the above copyright
       notice, this list of conditions and the following disclaimer in the
       documentation and/or other materials provided with the distribution.

    3. Neither the name of rust-asn1 nor the names of its contributors may be used
       to endorse or promote products derived from this software without
       specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR
ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
(INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON
ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

------------------------------------------------------------------------------

[base64 0.23.1 (LICENSE-MIT)]

The MIT License (MIT)

Copyright (c) 2025 Alice Maz, Marshall Pierce

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.

------------------------------------------------------------------------------

[bitflags 2.13.2 (LICENSE-MIT)]

Copyright (c) 2014 The Rust Project Developers

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[cc 1.12.0 (LICENSE-MIT), cfg-if 1.0.5 (LICENSE-MIT), find-msvc-tools 0.1.16 (LICENSE-MIT), openssl-sys 0.9.118 (LICENSE-MIT), pkg-config 0.3.34 (LICENSE-MIT)]

Copyright (c) 2014 Alex Crichton

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[foreign-types-shared 0.1.1 (LICENSE-MIT), foreign-types 0.3.2 (LICENSE-MIT)]

Copyright (c) 2017 The foreign-types Developers

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

------------------------------------------------------------------------------

[heck 0.5.0 (LICENSE-MIT)]

Copyright (c) 2015 The Rust Project Developers

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[itoa 1.0.19 (LICENSE-MIT), once_cell 1.21.4 (LICENSE-MIT), portable-atomic 1.15.0 (LICENSE-MIT), proc-macro2 1.0.107 (LICENSE-MIT), quote 1.0.47 (LICENSE-MIT), syn 2.0.119 (LICENSE-MIT), syn 3.0.10 (LICENSE-MIT), unicode-ident 1.0.27 (LICENSE-MIT)]

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[libc 0.2.191 (LICENSE-MIT)]

Copyright (c) The Rust Project Developers

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[openssl-macros 0.1.1 (LICENSE-MIT)]

Copyright (c) 2022 Steven Fackler

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

------------------------------------------------------------------------------

[openssl 0.10.82 (LICENSE)]

Copyright 2011-2017 Google Inc.
          2013 Jack Lloyd
          2013-2014 Steven Fackler

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

------------------------------------------------------------------------------

[pem 4.0.0 (LICENSE.md)]

The MIT License (MIT)

Copyright (c) 2016 Jonathan Creekmore

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

------------------------------------------------------------------------------

[pyo3-build-config 0.30.1 (LICENSE-APACHE header), pyo3-ffi 0.30.1 (LICENSE-APACHE header), pyo3-macros-backend 0.30.1 (LICENSE-APACHE header), pyo3-macros 0.30.1 (LICENSE-APACHE header), pyo3 0.30.1 (LICENSE-APACHE header)]

Copyright (c) 2017-present PyO3 Project and Contributors.  https://github.com/PyO3

------------------------------------------------------------------------------

[pyo3-build-config 0.30.1 (LICENSE-MIT), pyo3-ffi 0.30.1 (LICENSE-MIT), pyo3-macros-backend 0.30.1 (LICENSE-MIT), pyo3-macros 0.30.1 (LICENSE-MIT), pyo3 0.30.1 (LICENSE-MIT)]

Copyright (c) 2023-present PyO3 Project and Contributors.  https://github.com/PyO3

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

------------------------------------------------------------------------------

[shlex 2.0.1 (LICENSE-APACHE)]

Copyright 2015 Nicholas Allegra (comex).

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

------------------------------------------------------------------------------

[shlex 2.0.1 (LICENSE-MIT)]

The MIT License (MIT)

Copyright (c) 2015 Nicholas Allegra (comex).

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.

------------------------------------------------------------------------------

[target-lexicon 0.13.6 (LICENSE)]

--- LLVM Exceptions to the Apache 2.0 License ----

As an exception, if, as a result of your compiling your source code, portions
of this Software are embedded into an Object form of such source code, you
may redistribute such embedded portions in such Object form without complying
with the conditions of Sections 4(a), 4(b) and 4(d) of the License.

In addition, if you combine or link compiled forms of this Software with
software that is licensed under the GPLv2 ("Combined Software") and if a
court of competent jurisdiction determines that the patent provision (Section
3), the indemnity provision (Section 9) or other Section of the License
conflicts with the conditions of the GPLv2, you may retroactively and
prospectively choose to deem waived or otherwise exclude such Section(s) of
the License, but only in their entirety and only with respect to the Combined
Software.

------------------------------------------------------------------------------

[unicode-ident 1.0.27 (LICENSE-UNICODE)]

UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2023 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY
DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR
SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE
TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT
DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a
copy of data files and any associated documentation (the "Data Files") or
software and any associated documentation (the "Software") to deal in the
Data Files or Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, and/or sell
copies of the Data Files or Software, and to permit persons to whom the
Data Files or Software are furnished to do so, provided that either (a)
this copyright and permission notice appear with all copies of the Data
Files or Software, or (b) this copyright and permission notice appear in
associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF
THIRD PARTY RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE
BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES,
OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA
FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall
not be used in advertising or otherwise to promote the sale, use or other
dealings in these Data Files or Software without prior written
authorization of the copyright holder.

------------------------------------------------------------------------------

[vcpkg 0.2.15 (LICENSE-MIT)]

Copyright (c) 2017 Jim McGrath

Permission is hereby granted, free of charge, to any
person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the
Software without restriction, including without
limitation the rights to use, copy, modify, merge,
publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software
is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice
shall be included in all copies or substantial portions
of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF
ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED
TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT
SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR
IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.
"""
WHISPER_MODEL_LICENSE = """OpenAI Whisper model (ggml-base.bin)
====================================

Source: https://github.com/openai/whisper
Converted to ggml format: https://huggingface.co/ggerganov/whisper.cpp

MIT License

Copyright (c) 2022 OpenAI

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
FFMPEG_ZIP_SHA256 = "b5956718047f0419cdfa325de0deb5c9dfa3812e5fbec3305e686c4bd03a9e15"
FFMPEG_SOURCE_SHA256 = "f55924670046fb0404d9acd11cf7be2edb0ac0783b23a9b663efed8dc3271d4c"
FFMPEG_SOURCE_NAME = "realminute-ffmpeg-9.1-lgpl-corresponding-source.tar.gz"
FFMPEG_BINARIES = ("ffmpeg.exe", "ffprobe.exe", "avcodec-63.dll", "avdevice-63.dll", "avfilter-12.dll",
                   "avformat-63.dll", "avutil-61.dll", "swresample-7.dll", "swscale-10.dll")
FFMPEG_TEXTS = {"LICENSE.txt": "FFMPEG-LGPL-2.1.txt", "LICENSE-opus.txt": "LIBOPUS-COPYING.txt",
                "LICENSE-mingw-w64.txt": "FFMPEG-MINGW-W64-RUNTIME.txt",
                "BUILDINFO.txt": "FFMPEG-BUILDINFO.txt"}
FFMPEG_LGPL_NOTICE = f"""FFmpeg and libopus
==================

This software uses code of FFmpeg (https://ffmpeg.org) licensed under the
GNU Lesser General Public License, version 2.1 or later. RealMinute does not
own FFmpeg. Full license text: FFMPEG-LGPL-2.1.txt

The installer contains ffmpeg.exe, ffprobe.exe and these shared libraries,
built by RealMinute from FFmpeg n9.1-7-gb19b76de55 with GPL, nonfree and
version3 parts disabled:
  {", ".join(FFMPEG_BINARIES[2:])}

libopus (BSD-3-Clause) is linked statically into the FFmpeg libraries.
Copyright notice, license and patent license links: LIBOPUS-COPYING.txt

Runtime code of the MinGW-w64 toolchain is linked statically into these files.
Its notices: FFMPEG-MINGW-W64-RUNTIME.txt

Corresponding source:
  {FFMPEG_SOURCE_NAME}
  in the same folder as this notice. It holds the exact FFmpeg and libopus
  sources, including the change made to FFmpeg's configure script, and the
  build script. Build settings: FFMPEG-BUILDINFO.txt
  SHA-256: {FFMPEG_SOURCE_SHA256}

Replacing the libraries:
  You may modify FFmpeg and replace the DLL files in the bin folder next to
  this notice with interface-compatible builds. You may reverse engineer this
  software to debug such modifications.

Other code compiled into the FFmpeg libraries
---------------------------------------------
This software is based in part on the work of the Independent JPEG Group
(libavcodec jfdctfst.c, jfdctint_template.c and jrevdct.c).

MIT license:
  libebur128, Copyright (c) 2011 Jan Kokemüller
  musl scanf, Copyright (c) 2005-2014 Rich Felker, et al.
  Ogg demuxer, Copyright (C) 2005 Michael Ahlberg, Måns Rullgård;
    Copyright (C) 2005 Matthieu CASTET, Alex Beregszaszi;
    Copyright (C) 2008 Reimar Döffinger

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.

ISC license:
  x86inc.asm, Copyright (C) 2005-2024 x264 project
  faandct.c, Copyright (c) 2003 Michael Niedermayer, Roman Shaposhnik

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
"""

CONNECTOR_WHEELS = {
    "mcp.whl": ("https://files.pythonhosted.org/packages/e2/5e/d118fce19f87a2e7d8101c35c8ae0ec289098a4df0ff244cec23e415aca0/"
        "mcp-1.28.1-py3-none-any.whl",
        "2726bca5e7193f61c5dde8b12500a6de2d9acf6d1a1c0be9e8c2e706437991df"),
    "annotated-types.whl": ("https://files.pythonhosted.org/packages/99/91/8acff4f5e50511b911bbccb72b8628a49c68ce14148cd9f6431094859a90/"
        "annotated_types-0.8.0-py3-none-any.whl",
        "f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0"),
    "anyio.whl": ("https://files.pythonhosted.org/packages/a9/16/7757fb84c819accc7d7e9af5291b261e4abb8627ee040f99e7d35ef2457a/"
        "anyio-4.16.0-py3-none-any.whl",
        "c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026"),
    "attrs.whl": ("https://files.pythonhosted.org/packages/64/b4/17d4b0b2a2dc85a6df63d1157e028ed19f90d4cd97c36717afef2bc2f395/"
        "attrs-26.1.0-py3-none-any.whl",
        "c647aa4a12dfbad9333ca4e71fe62ddc36f4e63b2d260a37a8b83d2f043ac309"),
    "certifi.whl": ("https://files.pythonhosted.org/packages/6d/39/5eec3296860b94ac20bb8ed807725b88f6adfab3f343df592afd975f5f86/"
        "certifi-2026.11.20-py3-none-any.whl",
        "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f"),
    "click.whl": ("https://files.pythonhosted.org/packages/31/7d/164b7ffc8624fe9efb4221bf9af485d5c1e41b9ae118045d2b6dc5457d8b/"
        "click-8.5.1-py3-none-any.whl",
        "8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37"),
    "colorama.whl": ("https://files.pythonhosted.org/packages/d1/d6/3965ed04c63042e047cb6a3e6ed1a63a35087b6a609aa3a15ed8ac56c221/"
        "colorama-0.4.6-py2.py3-none-any.whl",
        "4f1d9991f5acc0ca119f9d443620b77f9d6b33703e51011c16baf57afb285fc6"),
    "h11.whl": ("https://files.pythonhosted.org/packages/04/4b/29cac41a4d98d144bf5f6d33995617b185d14b22401f75ca86f384e87ff1/"
        "h11-0.16.0-py3-none-any.whl",
        "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86"),
    "httpcore.whl": ("https://files.pythonhosted.org/packages/7e/f5/f66802a942d491edb555dd61e3a9961140fd64c90bce1eafd741609d334d/"
        "httpcore-1.0.9-py3-none-any.whl",
        "2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55"),
    "httpx.whl": ("https://files.pythonhosted.org/packages/82/c6/dddba524648da23345e446e6413530474e19e44122dba752d34ae7c4ae57/"
        "httpx-0.29.0-py3-none-any.whl",
        "6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1"),
    "httpx-sse.whl": ("https://files.pythonhosted.org/packages/d2/fd/6668e5aec43ab844de6fc74927e155a3b37bf40d7c3790e49fc0406b6578/"
        "httpx_sse-0.4.3-py3-none-any.whl",
        "0ac1c9fe3c0afad2e0ebb25a934a59f4c7823b60792691f779fad2c5568830fc"),
    "idna.whl": ("https://files.pythonhosted.org/packages/30/a7/caf58945e4b58d65a2e1600a58874c054186ed409c4ea39de423a0862dcb/"
        "idna-3.22-py3-none-any.whl",
        "31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4"),
    "jsonschema.whl": ("https://files.pythonhosted.org/packages/69/90/f63fb5873511e014207a475e2bb4e8b2e570d655b00ac19a9a0ca0a385ee/"
        "jsonschema-4.26.0-py3-none-any.whl",
        "d489f15263b8d200f8387e64b4c3a75f06629559fb73deb8fdfb525f2dab50ce"),
    "jsonschema-specifications.whl": ("https://files.pythonhosted.org/packages/41/45/1a4ed80516f02155c51f51e8cedb3c1902296743db0bbc66608a0db2814f/"
        "jsonschema_specifications-2025.9.1-py3-none-any.whl",
        "98802fee3a11ee76ecaca44429fda8a41bff98b00a0f2838151b113f210cc6fe"),
    "pydantic.whl": ("https://files.pythonhosted.org/packages/8a/8c/824a686c4ba815ddb0722f9e66272088bccd4e1ae1d2f7015375e4a4fc7f/"
        "pydantic-2.14.4-py3-none-any.whl",
        "653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc"),
    "pydantic-core.whl": ("https://files.pythonhosted.org/packages/7b/08/2759efbffc5643787a5a0a6e19b98805d102346a8e52ad2a181a92bd55ea/"
        "pydantic_core-2.50.5-cp313-cp313-win_amd64.whl",
        "d34c0d4dd4a318f2be788a60a972c3a1ed5da0155a7c06d6dd810dc5d60ad704"),
    "pydantic-settings.whl": ("https://files.pythonhosted.org/packages/d3/35/b4540541f66c9bd9508e44e1147af2032a43bed1f279a696c22dfa4e0e4e/"
        "pydantic_settings-2.16.4-py3-none-any.whl",
        "4847e7bee4579e8cc3c74beb22e462807270811e6aaadb4d07271a481e9daa75"),
    "pyjwt.whl": ("https://files.pythonhosted.org/packages/50/ca/44de4e75f8aadc457f0634be3b542815078ded46dca30efb960edeecad6e/"
        "pyjwt-2.15.1-py3-none-any.whl",
        "42d59d631f7768a1028a64c7ff581a9bf7519804daf91fc5b6c56e30eec5e193"),
    "python-dotenv.whl": ("https://files.pythonhosted.org/packages/60/d1/38f3a3405989a89ac18390803e70c6ad7c7760da4f9b83cbeca0c44a0c72/"
        "python_dotenv-1.2.4-py3-none-any.whl",
        "42269a8a5b3fd54ffa6f3d84b18abed50064717576b4ecf03dc4a55d8aa04fdc"),
    "python-multipart.whl": ("https://files.pythonhosted.org/packages/ba/0c/7cac656d268ae5b1c7626759d5481e1235656c6dfd21db32d0c8cdd9f066/"
        "python_multipart-0.0.37-py3-none-any.whl",
        "d5b93904aa435d764f9fe8136daf870671aeaba51655be8c1112131bfe8369cd"),
    "pywin32.whl": ("https://files.pythonhosted.org/packages/ba/db/36a78e3403099d31d9746d13fdcde5accc43c1155f375a34d15983a479a7/"
        "pywin32-312-cp313-cp313-win_amd64.whl",
        "c53e878d15a1c44788082bfe712a905433473aa38f86375b7cf8b45e3acbaaf9"),
    "referencing.whl": ("https://files.pythonhosted.org/packages/2c/58/ca301544e1fa93ed4f80d724bf5b194f6e4b945841c5bfd555878eea9fcb/"
        "referencing-0.37.0-py3-none-any.whl",
        "381329a9f99628c9069361716891d34ad94af76e461dcb0335825aecc7692231"),
    "rpds-py.whl": ("https://files.pythonhosted.org/packages/ac/cf/6a354556201da81192eb37b86faa2cf80c5f6da8854536e66c0da2910f7b/"
        "rpds_py-2026.12.2-cp313-cp313-win_amd64.whl",
        "2bf8492dd919de30588bf6403a023f81368d2eee63c5bdd75355ee5feb4a48ad"),
    "sse-starlette.whl": ("https://files.pythonhosted.org/packages/35/a0/be6debe162562af0b4cfbe5eaf75b153bd506d10bb7027ee5f559718b5aa/"
        "sse_starlette-4.0.1-py3-none-any.whl",
        "6541e721b83e15231fff916d9880249e60a857076ef4366e0006b379584074c5"),
    "starlette.whl": ("https://files.pythonhosted.org/packages/4f/c5/fe416a5a1e7666ad242bfe3fc875a3e0bc41636d0dbe55392ea6cabdda36/"
        "starlette-1.11.2-py3-none-any.whl",
        "90b90d0111f9dee1411d613b4a57efb31e6cd8c3f506efddd5f7b15dd32e1aa1"),
    "typing-extensions.whl": ("https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/"
        "typing_extensions-4.16.0-py3-none-any.whl",
        "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8"),
    "typing-inspection.whl": ("https://files.pythonhosted.org/packages/de/0c/ea2544850a7c135e15033a5c7a8e7211136184b7ae63e2239d557c2b3019/"
        "typing_inspection-0.4.5-py3-none-any.whl",
        "bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39"),
    "uvicorn.whl": ("https://files.pythonhosted.org/packages/0c/91/6f86d2781c752382f77f9b7f1dbbbaafd5172e9cc7b36a9804f99a0d9007/"
        "uvicorn-0.58.0-py3-none-any.whl",
        "438461e63406d4d7688c70cfe5b83ac9bbb3dae0554e653fe4d154c64665603e"),
}
CONNECTOR_NOTICE_NAME = "CONNECTOR-THIRD-PARTY-NOTICES.txt"
CONNECTOR_NOTICE = """Third-party notices for the search connector (Windows wheels)
==============================================================

RealMinute bundles these packages unmodified under python/ so the writing AI can search a
connected folder. Each package keeps its licence text in its own .dist-info folder there.

  - mcp 1.28.1 (MIT)
    https://pypi.org/project/mcp/1.28.1/#files
  - annotated-types 0.8.0 (MIT)
    https://pypi.org/project/annotated-types/0.8.0/#files
  - anyio 4.16.0 (MIT)
    https://pypi.org/project/anyio/4.16.0/#files
  - attrs 26.1.0 (MIT)
    https://pypi.org/project/attrs/26.1.0/#files
  - certifi 2026.11.20 (MPL-2.0)
    https://pypi.org/project/certifi/2026.11.20/#files
  - click 8.5.1 (BSD-3-Clause)
    https://pypi.org/project/click/8.5.1/#files
  - colorama 0.4.6 (BSD-3-Clause)
    https://pypi.org/project/colorama/0.4.6/#files
  - h11 0.16.0 (MIT)
    https://pypi.org/project/h11/0.16.0/#files
  - httpcore 1.0.9 (BSD-3-Clause)
    https://pypi.org/project/httpcore/1.0.9/#files
  - httpx 0.29.0 (BSD-3-Clause)
    https://pypi.org/project/httpx/0.29.0/#files
  - httpx-sse 0.4.3 (MIT)
    https://pypi.org/project/httpx-sse/0.4.3/#files
  - idna 3.22 (BSD-3-Clause)
    https://pypi.org/project/idna/3.22/#files
  - jsonschema 4.26.0 (MIT)
    https://pypi.org/project/jsonschema/4.26.0/#files
  - jsonschema-specifications 2025.9.1 (MIT)
    https://pypi.org/project/jsonschema-specifications/2025.9.1/#files
  - pydantic 2.14.4 (MIT)
    https://pypi.org/project/pydantic/2.14.4/#files
  - pydantic-core 2.50.5 (MIT)
    https://pypi.org/project/pydantic-core/2.50.5/#files
  - pydantic-settings 2.16.4 (MIT)
    https://pypi.org/project/pydantic-settings/2.16.4/#files
  - pyjwt 2.15.1 (MIT)
    https://pypi.org/project/pyjwt/2.15.1/#files
  - python-dotenv 1.2.4 (BSD-3-Clause)
    https://pypi.org/project/python-dotenv/1.2.4/#files
  - python-multipart 0.0.37 (Apache-2.0)
    https://pypi.org/project/python-multipart/0.0.37/#files
  - pywin32 312 (PSF-2.0 and the licences in its dist-info/licenses folder)
    https://pypi.org/project/pywin32/312/#files
  - referencing 0.37.0 (MIT)
    https://pypi.org/project/referencing/0.37.0/#files
  - rpds-py 2026.12.2 (MIT)
    https://pypi.org/project/rpds-py/2026.12.2/#files
  - sse-starlette 4.0.1 (BSD-3-Clause)
    https://pypi.org/project/sse-starlette/4.0.1/#files
  - starlette 1.11.2 (BSD-3-Clause)
    https://pypi.org/project/starlette/1.11.2/#files
  - typing-extensions 4.16.0 (PSF-2.0)
    https://pypi.org/project/typing-extensions/4.16.0/#files
  - typing-inspection 0.4.5 (MIT)
    https://pypi.org/project/typing-inspection/0.4.5/#files
  - uvicorn 0.58.0 (BSD-3-Clause)
    https://pypi.org/project/uvicorn/0.58.0/#files

certifi is distributed under the Mozilla Public License 2.0; its source is the package above.
"""

INPUTS.update(CONNECTOR_WHEELS)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def obtain(cache, name):
    url, expected = INPUTS[name]
    target = cache / name
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=cache) as work:
            part = Path(work) / name
            with urllib.request.urlopen(url, timeout=90) as response, part.open("xb") as output:
                shutil.copyfileobj(response, output)
            if digest(part) != expected:
                raise ValueError(name)
            part.rename(target)
    if digest(target) != expected:
        raise ValueError(name)
    return target


def install_time_zones(cache, runtime):
    with zipfile.ZipFile(obtain(cache, "tzdata.whl")) as archive:
        archive.extractall(runtime)


def install_yaml(cache, runtime):
    with zipfile.ZipFile(obtain(cache, "pyyaml.whl")) as archive:
        license_members = [m for m in archive.namelist() if ".dist-info/" in m and Path(m).name == "LICENSE"]
        if not license_members:
            raise ValueError("Missing license in pyyaml.whl")
        archive.extractall(runtime)
        require_nonempty_files(runtime, license_members)


REQUIRED_CRYPTOGRAPHY_SBOMS = ("sbom.json", "cryptography-rust.cyclonedx.json")


def install_phone_crypto(cache, runtime):
    for name in ("pycparser.whl", "cffi.whl", "cryptography.whl"):
        with zipfile.ZipFile(obtain(cache, name)) as archive:
            members = archive.namelist()
            license_members = [
                m for m in members
                if ".dist-info/" in m and ("LICENSE" in Path(m).name.upper() or "COPYING" in Path(m).name.upper())
            ]
            if not license_members:
                raise ValueError(f"Missing license in {name}")
            if name == "cryptography.whl":
                sbom_members = {
                    Path(m).name: m for m in members
                    if ".dist-info/sboms/" in m and Path(m).name in REQUIRED_CRYPTOGRAPHY_SBOMS
                }
                missing_sboms = [s for s in REQUIRED_CRYPTOGRAPHY_SBOMS if s not in sbom_members]
                if missing_sboms:
                    raise ValueError(f"Missing SBOM in {name}: {', '.join(missing_sboms)}")
                license_members = [*license_members, *(sbom_members[s] for s in REQUIRED_CRYPTOGRAPHY_SBOMS)]
            archive.extractall(runtime)
            require_nonempty_files(runtime, license_members)
    (runtime.parent / CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME).write_text(
        CRYPTOGRAPHY_THIRD_PARTY_NOTICES, encoding="utf-8"
    )


PSYCOPG_NOTICE_NAME = "PSYCOPG-LGPL-NOTICE.txt"
PSYCOPG_LGPL_NOTICE = """psycopg and psycopg-binary 3.3.9 (Windows wheels)
=================================================

This software bundles psycopg 3.3.9 and psycopg-binary 3.3.9
(https://www.psycopg.org/psycopg3/) for optional PostgreSQL read-only
reference access. RealMinute does not own psycopg.

Wheel SHA-256 (psycopg_binary-3.3.9-cp313-cp313-win_amd64.whl):
  417c3fe0ac2079a82a8c72ba214a65c66c22036a5d2d8c24c77c5708a58938b9

License: GNU Lesser General Public License, version 3.0 only (LGPL-3.0-only).
Full license texts from the wheels are stored under:
  python/psycopg-3.3.9.dist-info/licenses/LICENSE.txt
  python/psycopg_binary-3.3.9.dist-info/licenses/LICENSE.txt
The LGPL version 3 adds permissions to the GNU General Public License,
version 3. Its full text: GPL-3.0.txt

Replacing the libraries:
  You may modify psycopg and replace the psycopg and psycopg_binary folders
  inside python/ next to this notice with interface-compatible builds. You
  may reverse engineer this software to debug such modifications.

Bundled native libraries in psycopg-binary 3.3.9 (win_amd64):
  - psycopg_binary.libs/libpq-f339ee7ec9e22a7678b0830c51679cc4.dll
    (libpq 18.4, PostgreSQL License; full text: POSTGRESQL-LICENSE.txt)
  - psycopg_binary.libs/libcrypto-3-x64-cf63d49b9f814ec2621b3cc097f6d68a.dll
  - psycopg_binary.libs/libssl-3-x64-4e7cec2f17e882170e805bee25b2b412.dll
    (OpenSSL 3.6.5, Apache License, Version 2.0; full text:
    python/cryptography-51.0.1.dist-info/licenses/LICENSE.APACHE)

Corresponding source:
  psycopg-3.3.9-source.tar.gz
  in the same folder as this notice. It is the upstream release 3.3.9 with
  the psycopg and psycopg_c sources and the build scripts. psycopg-binary is
  psycopg_c renamed by tools/ci/copy_to_binary.py.

The bundled libpq and OpenSSL are under permissive licenses. Their sources:
  https://ftp.postgresql.org/pub/source/v18.4/postgresql-18.4.tar.bz2
  https://github.com/openssl/openssl/releases/download/openssl-3.6.5/openssl-3.6.5.tar.gz
"""


def install_database_client(cache, runtime):
    for name in ("psycopg.whl", "psycopg-binary.whl"):
        with zipfile.ZipFile(obtain(cache, name)) as archive:
            members = archive.namelist()
            license_members = [
                m for m in members
                if ".dist-info/" in m and not m.endswith("/") and ("LICENSE" in Path(m).name.upper() or "COPYING" in Path(m).name.upper())
            ]
            if not license_members:
                raise ValueError(f"Missing license in {name}")
            archive.extractall(runtime)
            require_nonempty_files(runtime, license_members)
    (runtime.parent / PSYCOPG_NOTICE_NAME).write_text(PSYCOPG_LGPL_NOTICE, encoding="utf-8")


PYWIN32_PARTS = ("win32/", "pywin32_system32/", "pywin32-")


def install_connector(cache, runtime):
    for name in CONNECTOR_WHEELS:
        with zipfile.ZipFile(obtain(cache, name)) as archive:
            members = archive.namelist()
            if name == "pywin32.whl":
                members = [m for m in members if m.startswith(PYWIN32_PARTS)]
            license_members = [
                m for m in members
                if ".dist-info/" in m and not m.endswith("/")
                and any(word in m.split(".dist-info/")[1].upper() for word in ("LICENSE", "COPYING"))
            ]
            if not license_members:
                raise ValueError(f"Missing license in {name}")
            archive.extractall(runtime, members)
            require_nonempty_files(runtime, license_members)
    # The embedded Python reads no .pth file, so pywin32 is put on its path by hand.
    for library in (runtime / "pywin32_system32").glob("*.dll"):
        shutil.copy(library, runtime / library.name)
    paths = runtime / "python313._pth"
    paths.write_text(paths.read_text(encoding="utf-8").rstrip("\n") + "\nwin32\nwin32/lib\n", encoding="utf-8")
    (runtime.parent / CONNECTOR_NOTICE_NAME).write_text(CONNECTOR_NOTICE, encoding="utf-8")


def require_nonempty_files(root, relpaths):
    for rel in relpaths:
        target = root / rel
        if not target.is_file() or target.stat().st_size == 0:
            raise ValueError(f"Missing license {rel}")


def require_hash(path, expected):
    if digest(path) != expected:
        raise ValueError(f"hash mismatch: {path.name}")


def install_programs(app, archive, binaries, texts):
    targets = {f"bin/{name}": app / "bin" / name for name in binaries}
    targets.update({member: app / name for member, name in texts.items()})
    with zipfile.ZipFile(archive) as bundle:
        for member, target in targets.items():
            data = bundle.read(member)
            if not data or (member.startswith("bin/") and data[:2] != b"MZ"):
                raise ValueError(f"bad member in {archive.name}: {member}")
            with target.open("xb") as output:
                output.write(data)


def install_whisper(app, archive):
    require_hash(archive, WHISPER_ZIP_SHA256)
    install_programs(app, archive, WHISPER_BINARIES, WHISPER_TEXTS)
    (app / WHISPER_THIRD_PARTY_NOTICE_NAME).write_text(
        WHISPER_THIRD_PARTY_NOTICES, encoding="utf-8"
    )


def install_whisper_model(cache, app):
    shutil.copy(obtain(cache, "ggml-base.bin"), app / "bin")
    (app / WHISPER_MODEL_LICENSE_NAME).write_text(WHISPER_MODEL_LICENSE, encoding="utf-8")


def install_restic(cache, app):
    with zipfile.ZipFile(obtain(cache, "restic.zip")) as archive:
        data = archive.read(RESTIC_MEMBER)
    if data[:2] != b"MZ":
        raise ValueError(RESTIC_MEMBER)
    (app / "bin/restic.exe").write_bytes(data)
    shutil.copy(ROOT / "docs/restic-notices.md", app / RESTIC_NOTICE_NAME)


def install_node(cache, app):
    archive_path = obtain(cache, "node.zip")
    require_hash(archive_path, INPUTS["node.zip"][1])
    prefix = NODE_ZIP_NAME[:-4] + "/"
    with zipfile.ZipFile(archive_path) as archive:
        program = archive.read(prefix + "node.exe")
        license_text = archive.read(prefix + "LICENSE")
    if program[:2] != b"MZ" or hashlib.sha256(program).hexdigest() != NODE_EXE_SHA256 or not license_text:
        raise ValueError(NODE_ZIP_NAME)
    (app / "bin/node.exe").write_bytes(program)
    (app / NODE_LICENSE_NAME).write_bytes(license_text)


KORDOC_REQUIRED = ("kordoc/dist/cli.js", "kordoc/LICENSE", "kordoc/NOTICE",
                   "kordoc/package.json", "kordoc/THIRD_PARTY/apache-2.0.LICENSE")


def install_kordoc(app, bundle):
    require_hash(bundle, KORDOC_ZIP_SHA256)
    with zipfile.ZipFile(bundle) as archive:
        names = archive.namelist()
        missing = [name for name in KORDOC_REQUIRED if name not in names]
        if missing:
            raise ValueError(f"Missing kordoc member: {', '.join(missing)}")
        target = app / "bin"
        for item in names:
            if item.startswith("kordoc/") or item.startswith("node_modules/"):
                destination = (target / item).resolve()
                if not destination.is_relative_to(target.resolve()):
                    raise ValueError(item)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, destination.open("xb") as output:
                    shutil.copyfileobj(source, output)
        if hashlib.sha256((target / "kordoc/dist/cli.js").read_bytes()).hexdigest() != KORDOC_CLI_SHA256:
            raise ValueError("kordoc/dist/cli.js")
        version = json.loads((target / "kordoc/package.json").read_text(encoding="utf-8"))["version"]
        if version != KORDOC_VERSION:
            raise ValueError("kordoc version mismatch")
        license_text = (target / "kordoc/LICENSE").read_text(encoding="utf-8")
        if "MIT License" not in license_text or "chrisryugj" not in license_text:
            raise ValueError("kordoc license mismatch")
        (app / KORDOC_LICENSE_NAME).write_text(license_text, encoding="utf-8")
        shutil.copy(target / "kordoc/NOTICE", app / KORDOC_NOTICE_NAME)


def install_ffmpeg(app, archive, source):
    require_hash(archive, FFMPEG_ZIP_SHA256)
    require_hash(source, FFMPEG_SOURCE_SHA256)
    install_programs(app, archive, FFMPEG_BINARIES, FFMPEG_TEXTS)
    shutil.copy(source, app / FFMPEG_SOURCE_NAME)
    (app / "FFMPEG-LGPL-NOTICE.txt").write_text(FFMPEG_LGPL_NOTICE, encoding="utf-8")


def install_terms(payload):
    terms = (ROOT / "apps/desktop/installer-terms.md").read_text(encoding="utf-8")
    (payload / "INSTALL-TERMS-ko.txt").write_text(terms, encoding="utf-8-sig", newline="\r\n")


def install_license_texts(cache, app):
    for name in DOWNLOADED_LICENSE_FILES:
        shutil.copy(obtain(cache, name), app / name)


def install_electron_ffmpeg_source(app, source):
    with gzip.open(source) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ELECTRON_FFMPEG_SOURCE_TAR_SHA256:
            raise ValueError(f"hash mismatch: {source.name}")
    shutil.copy(source, app / ELECTRON_FFMPEG_SOURCE_NAME)


SHIPPED_TEXTS_NAMING_FILES = ("NOTICE", CONNECTOR_NOTICE_NAME, "FFMPEG-LGPL-NOTICE.txt", PSYCOPG_NOTICE_NAME,
                              CRYPTOGRAPHY_THIRD_PARTY_NOTICE_NAME, WHISPER_THIRD_PARTY_NOTICE_NAME,
                              KORDOC_LICENSE_NAME, KORDOC_NOTICE_NAME, NODE_LICENSE_NAME)
PATH_IN_A_FOLDER = r"(?:[\w.-]+/)+[\w.-]+\.(?:md|txt|html|LICENSE)"
KORDOC_SOURCE_CHANGELOG = "rust/hayro-pdf/vendor/hayro-syntax/KORDOC-CHANGES.md"
HYPHENATED_TEXT_NAME = r"[\w.]+-[\w.-]*\.(?:md|txt)"
SOURCE_ARCHIVE_NAME = r"[\w.-]+\.tar\.gz"
FILE_REFERENCE = re.compile(
    rf"(?<![\w./-])(?:{PATH_IN_A_FOLDER}|{HYPHENATED_TEXT_NAME}|{SOURCE_ARCHIVE_NAME})(?![\w/-])", re.ASCII)


def require_referenced_files(payload):
    app = payload / "resources/app"
    missing = set()
    for text in (payload / "INSTALL-TERMS-ko.txt", *(app / name for name in SHIPPED_TEXTS_NAMING_FILES)):
        body = re.sub(r"https?://\S+", " ", text.read_text(encoding="utf-8-sig")).replace("\\", "/")
        for name in FILE_REFERENCE.findall(body):
            name = name.removeprefix("resources/app/")
            roots = (app, payload)
            if text.name == KORDOC_NOTICE_NAME:
                if name == KORDOC_SOURCE_CHANGELOG:
                    continue
                if name.startswith("THIRD_PARTY/"):
                    roots = (app / "bin/kordoc",)
            if not any((root / name).is_file() and (root / name).stat().st_size for root in roots):
                missing.add(f"{name} (named in {text.name})")
    if missing:
        raise ValueError("Missing referenced file: " + ", ".join(sorted(missing)))


def require_rhwp_without_nimbus_widths(app):
    require_hash(app / "apps/web/dist/meetings-app.wasm", RHWP_WASM_SHA256)


def removal_commands(payload):
    def installed(path):
        return "\\".join(("$INSTDIR", *path.relative_to(payload).parts))

    def bytecode(folder):
        cache = installed(folder) + "\\__pycache__"
        return [f'Delete "{cache}\\*.pyc"', f'RMDir "{cache}"']

    lines = []
    for path in sorted(payload.rglob("*"), reverse=True):
        if path.is_dir():
            lines += [*bytecode(path), f'RMDir "{installed(path)}"']
        else:
            lines.append(f'Delete "{installed(path)}"')
    return lines + bytecode(payload)


UNUSED_UPDATER_MARKER = "SquirrelAwareVersion"


def _read_version_node(data, offset):
    length, value_length, text = struct.unpack_from("<HHH", data, offset)
    end = offset + 6
    while data[end:end + 2] != b"\0\0":
        end += 2
    value = end + 2 + (-(end + 2) % 4)
    value_end = value + value_length * (2 if text else 1)
    children, child = [], value_end + (-value_end % 4)
    while child < offset + length:
        children.append(_read_version_node(data, child))
        child += struct.unpack_from("<H", data, child)[0]
        child += -child % 4
    return [data[offset + 6:end].decode("utf-16-le"), data[value:value_end], text, children]


def _write_version_node(node):
    key, value, text, children = node
    body = bytearray(struct.pack("<HHH", 0, len(value) // (2 if text else 1), text))
    body += (key + "\0").encode("utf-16-le")
    for part in (value, *map(_write_version_node, children)):
        if part:
            body += bytes(-len(body) % 4) + part
    struct.pack_into("<H", body, 0, len(body))
    return bytes(body)


def _version_entry_and_resource_offsets(data):
    header = struct.unpack_from("<I", data, 0x3c)[0]
    sections, optional = struct.unpack_from("<H", data, header + 6)[0], struct.unpack_from("<H", data, header + 20)[0]
    for index in range(sections):
        name, _, address, _, start = struct.unpack_from("<8sIIII", data, header + 24 + optional + 40 * index)
        if name.rstrip(b"\0") == b".rsrc":
            break
    else:
        raise ValueError("no version resource")

    def entries(table):
        count = sum(struct.unpack_from("<HH", data, start + table + 12))
        return [struct.unpack_from("<II", data, start + table + 16 + 8 * index) for index in range(count)]

    target = next((offset for name, offset in entries(0) if name == 16), None)
    while target is not None and target & 0x80000000:
        target = entries(target & 0x7fffffff)[0][1]
    if target is None:
        raise ValueError("no version resource")
    return start + target, struct.unpack_from("<I", data, start + target)[0] - address + start


def brand_executable(path):
    """Electron names its notification sender and its Start menu shortcut after the executable's ProductName."""
    data = bytearray(path.read_bytes())
    entry_offset, resource_offset = _version_entry_and_resource_offsets(data)
    size = struct.unpack_from("<I", data, entry_offset + 4)[0]
    root = _read_version_node(bytes(data[resource_offset:resource_offset + size]), 0)
    named = []
    for info in (child for child in root[3] if child[0] == "StringFileInfo"):
        for table in info[3]:
            table[3] = [string for string in table[3] if string[0] != UNUSED_UPDATER_MARKER]
            for string in table[3]:
                if string[0] in ("ProductName", "FileDescription"):
                    string[1] = "RealMinute\0".encode("utf-16-le")
                    named.append(string[0])
    version = _write_version_node(root)
    if "ProductName" not in named or len(version) > size:
        raise ValueError("unexpected version resource")
    data[resource_offset:resource_offset + size] = version.ljust(size, b"\0")
    struct.pack_into("<I", data, entry_offset + 4, len(version))
    path.write_bytes(data)


def _read_rgb_png(path):
    data = path.read_bytes()
    width, height, depth, color, _, _, interlace = struct.unpack_from(">IIBBBBB", data, 16)
    if (data[:8], depth, color, interlace) != (b"\x89PNG\r\n\x1a\n", 8, 2, 0):
        raise ValueError(f"{path.name} must be a plain 8-bit RGB PNG")
    packed, offset = bytearray(), 8
    while offset < len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        if kind == b"IDAT":
            packed += data[offset + 8:offset + 8 + length]
        offset += 12 + length
    raw, stride = zlib.decompress(bytes(packed)), width * 3
    rows, previous = [], bytes(stride)
    for start in range(0, height * (stride + 1), stride + 1):
        kind, row = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for index in range(stride):
            left = row[index - 3] if index >= 3 else 0
            up, corner = previous[index], previous[index - 3] if index >= 3 else 0
            if kind == 1:
                row[index] = (row[index] + left) & 255
            elif kind == 2:
                row[index] = (row[index] + up) & 255
            elif kind == 3:
                row[index] = (row[index] + (left + up) // 2) & 255
            elif kind == 4:
                guess = left + up - corner
                nearest = min((left, up, corner), key=lambda value: abs(guess - value))
                row[index] = (row[index] + nearest) & 255
        rows.append(bytes(row))
        previous = row
    return width, rows


def _png(size, pixels):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    lines = b"".join(b"\0" + pixels[row * size * 4:(row + 1) * size * 4] for row in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(lines, 9)) + chunk(b"IEND", b""))


def install_icon(payload):
    width, rows = _read_rgb_png(ROOT / "apps/ios/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png")
    images = []
    for size in (256, 64, 32, 16):
        step, pixels = width // size, bytearray()
        for top in range(0, width, step):
            block = rows[top:top + step]
            for left in range(0, width * 3, step * 3):
                pixels += bytes(sum(sum(row[left + channel:left + step * 3:3]) for row in block) // (step * step)
                                for channel in range(3)) + b"\xff"
        images.append((size, _png(size, bytes(pixels))))
    offset = 6 + 16 * len(images)
    directory = struct.pack("<HHH", 0, 1, len(images))
    for size, image in images:
        directory += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(image), offset)
        offset += len(image)
    (payload / "realminute.ico").write_bytes(directory + b"".join(image for _, image in images))


# Cookie encryption is one-way: a profile written with it cannot go back to a build without it.
ELECTRON_FUSES = ("EnableCookieEncryption=on", "RunAsNode=off", "EnableNodeOptionsEnvironmentVariable=off",
                  "EnableNodeCliInspectArguments=off")


def harden_executable(cache, path):
    with tempfile.TemporaryDirectory(dir=cache) as work:
        with tarfile.open(obtain(cache, "fuses.tgz")) as archive:
            archive.extractall(work, filter="data")
        subprocess.run(["node", str(Path(work) / "package/dist/bin.js"), "write", "--app", str(path), *ELECTRON_FUSES],
                       check=True)


def app_version(app):
    text = (app / "server/src/realminute/__init__.py").read_text(encoding="utf-8")
    return re.search(r'^__version__ = "(\d+\.\d+\.\d+)"$', text, re.M)[1]


def assemble(cache, source, stage, whisper, ffmpeg, ffmpeg_source, electron_ffmpeg_source, kordoc):
    payload = stage / "payload"
    with zipfile.ZipFile(obtain(cache, "electron.zip")) as archive:
        archive.extractall(payload)
    require_nonempty_files(payload, ("LICENSE", "LICENSES.chromium.html"))
    (payload / "electron.exe").rename(payload / "RealMinute.exe")
    install_icon(payload)
    (payload / "resources/default_app.asar").unlink()
    app = payload / "resources/app"
    app.mkdir()
    with tarfile.open(source) as archive:
        for item in archive:
            target = app / item.name
            if not item.isfile() or not target.resolve().is_relative_to(app):
                raise ValueError(item.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                shutil.copyfileobj(archive.extractfile(item), output)
    for notice in ("NOTICE", "THIRD_PARTY_NOTICES-web.txt"):
        notice_path = app / notice
        if not notice_path.is_file() or notice_path.stat().st_size == 0:
            raise ValueError(f"Missing notice {notice}")
    require_rhwp_without_nimbus_widths(app)
    shutil.copy(ROOT / "apps/desktop/main.cjs", app)
    shutil.copy(ROOT / "apps/desktop/macos.cjs", app)
    shutil.copy(ROOT / "apps/desktop/mode-config.cjs", app)
    shutil.copy(ROOT / "apps/desktop/preload.cjs", app)
    (app / "package.json").write_text(json.dumps(dict(name="realminute", version="0.2.0", main="main.cjs")))
    with zipfile.ZipFile(obtain(cache, "python.zip")) as archive:
        archive.extractall(app / "python")
    require_nonempty_files(app / "python", ("LICENSE.txt",))
    shutil.copy(app / "python/LICENSE.txt", app / "python.zip-LICENSE.txt")
    install_time_zones(cache, app / "python")
    require_nonempty_files(app / "python", (
        "tzdata-2026.6.dist-info/licenses/LICENSE",
        "tzdata-2026.6.dist-info/licenses/licenses/LICENSE_APACHE",
    ))
    install_phone_crypto(cache, app / "python")
    install_database_client(cache, app / "python")
    install_yaml(cache, app / "python")
    install_connector(cache, app / "python")
    tools = app / "bin"
    tools.mkdir()
    install_whisper(app, whisper)
    install_ffmpeg(app, ffmpeg, ffmpeg_source)
    install_whisper_model(cache, app)
    install_restic(cache, app)
    install_node(cache, app)
    install_kordoc(app, kordoc)
    shutil.copyfile(obtain(cache, DOCFIT_LICENSE), tools / "kordoc/THIRD_PARTY" / DOCFIT_LICENSE)
    install_license_texts(cache, app)
    install_electron_ffmpeg_source(app, electron_ffmpeg_source)
    install_terms(payload)
    require_referenced_files(payload)
    if (app / "python/python.exe").read_bytes()[:2] != b"MZ":
        raise ValueError("python/python.exe")
    shutil.copy(ROOT / "apps/desktop/setup.nsi", stage)
    (stage / "remove.nsh").write_text("".join(f"{line}\n" for line in removal_commands(payload)), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--whisper", type=Path, required=True, help="whisper.cpp zip without VC++ runtime needs")
    parser.add_argument("--ffmpeg", type=Path, required=True, help="minimal LGPL FFmpeg zip")
    parser.add_argument("--ffmpeg-source", type=Path, required=True, help="its corresponding source archive")
    parser.add_argument("--electron-ffmpeg-source", type=Path, required=True,
                        help="archive made by scripts/electron_ffmpeg_source.py")
    parser.add_argument("--kordoc", type=Path, required=True,
                        help="archive made by scripts/kordoc/build-bundle.py")
    parser.add_argument("--makensis", default="makensis")
    args = parser.parse_args()
    cache = args.out.resolve()
    cache.mkdir(exist_ok=True, parents=True)
    source = args.source.resolve()
    if source.name != f"realminute-local-{digest(source)[:12]}.tar.gz":
        parser.error("source hash mismatch")
    with tempfile.TemporaryDirectory(dir=cache) as work:
        stage = Path(work)
        assemble(cache, source, stage, args.whisper.resolve(), args.ffmpeg.resolve(), args.ffmpeg_source.resolve(),
                 args.electron_ffmpeg_source.resolve(), args.kordoc.resolve())
        brand_executable(stage / "payload/RealMinute.exe")
        harden_executable(cache, stage / "payload/RealMinute.exe")
        subprocess.run([args.makensis, "-V2", "-INPUTCHARSET", "UTF8",
                        f"-DAPP_VERSION={app_version(stage / 'payload/resources/app')}", "setup.nsi"], cwd=stage, check=True)
        setup = stage / "RealMinute-Setup-x64.exe"
        checksum = digest(setup)
        output = cache / f"RealMinute-Setup-x64-{checksum[:12]}.exe"
        if not output.exists():
            setup.rename(output)
        if digest(output) != checksum:
            raise ValueError("installer mismatch")
        print(output, checksum)


if __name__ == "__main__":
    main()
