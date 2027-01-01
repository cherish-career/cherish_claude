"""Check Git blobs without printing matching lines or credentials."""
from pathlib import Path
import subprocess
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from privacy import is_sensitive


# 只检测具体凭据格式与字面赋值，日志的宽松脱敏规则会误报变量名。
CREDENTIAL = re.compile(
    r"(?i)(?<![\w-])(?:sk-[\w-]{16,}|gh[pousr]_[\w-]{16,}|github_pat_[\w-]{16,}|"
    r"AKIA[A-Z0-9]{16}|bearer\s+[\w.~+/=-]{18,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
    r"|(?:api[_-]?key|token|password|secret)[\"']?\s*[:=]\s*[\"'][\w.~/+=-]{16,}[\"']"
    r"|https?://[^/\s:@]+:[^@\s/]+@"
)



def check(staged: bool) -> int:
    args = ["diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged else ["ls-files"]
    paths = subprocess.check_output(["git", *args, "-z"]).decode().split("\0")
    blocked = []
    for name in filter(None, paths):
        data = subprocess.check_output(["git", "show", ":" + name])
        text = data.decode("utf-8", "ignore")
        if is_sensitive(name) or CREDENTIAL.search(text):
            blocked.append(name)
    for path in blocked:
        print("Check for credentials:", path)
    return int(bool(blocked))


if __name__ == "__main__":
    sys.exit(check("--staged" in sys.argv))
