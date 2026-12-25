import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).parent.parent / "web"


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("page", ["explorer.html", "leads.html"])
def test_page_script_parses(page, tmp_path):
    for i, m in enumerate(re.finditer(r"<script(?![^>]*src)[^>]*>(.*?)</script>", (WEB / page).read_text(), re.S)):
        f = tmp_path / f"{i}.js"
        f.write_text(m[1])
        subprocess.run(["node", "--check", str(f)], check=True)
