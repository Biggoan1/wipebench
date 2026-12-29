"""Single source of truth for WipeBench Kiosk version, build & license."""
import os

VERSION = "3.6.1"
BUILD = "2026.12.29.31"
VERSION_STR = f"v{VERSION} (build {BUILD})"

LICENSE_NAME = "MIT License"
COPYRIGHT = "Copyright (c) 2026 John Dykstra (Biggoan1)"
_MIT_TEXT = """MIT License

Copyright (c) 2026 John Dykstra (Biggoan1)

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


def get_license_text():
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(os.path.dirname(here), "LICENSE"), os.path.join(here, "LICENSE")):
        try:
            if os.path.isfile(cand):
                return open(cand, "r", encoding="utf-8").read().strip()
        except OSError:
            pass
    return _MIT_TEXT.strip()
