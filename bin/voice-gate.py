"""Print voice=no only for a proven unrelated change in this workflow's block format."""
import re
import subprocess
import sys

WORKFLOW = ".github/workflows/ci.yml"
INPUTS = ("runtime/voice", "bin/voice-gate.py")   # the check reads nothing outside its own folder
SETTINGS = {b"env", b"defaults"}   # the only top-level workflow settings that reach the voice job's commands
VOICE = {b"voice", b"voice-touched"}


def blocks(data: bytes) -> dict:
    """Keep the settings the voice job inherits and the two voice jobs verbatim. Reject ambiguous YAML layouts."""
    kept = {}
    seen = set()
    section = job = None
    for line in data.splitlines(keepends=True):
        if line.strip() and not line.lstrip().startswith(b"#"):
            indent = len(line) - len(line.lstrip(b" "))
            if (b"\t" in line or re.search(rb"(?:^|\s)[&*][\w-]+", line)
                    or indent == 1 or (section == b"jobs" and indent == 3)):
                raise ValueError("unsupported indentation or alias")
            if indent == 0 or (section == b"jobs" and indent == 2):
                match = re.fullmatch(rb"([\w-]+):(?: +.*)?", line[indent:].rstrip(b"\r\n"))
                if not match:
                    raise ValueError("unsupported mapping")
                name = match[1]
                if indent == 0:
                    section, job = name, None
                else:
                    job = name
                if (section, job) in seen:
                    raise ValueError("duplicate block")
                seen.add((section, job))
                if section == b"jobs" and line.split(b":", 1)[1].split(b"#", 1)[0].strip():
                    raise ValueError("expected a block mapping")
            elif section is None or (section == b"jobs" and job is None):
                raise ValueError("missing parent")
        if section in SETTINGS or job in VOICE:
            kept.setdefault((section, job), bytearray()).extend(line)
    if not all((key, None) in seen for key in (b"on", b"env", b"jobs")):
        raise ValueError("missing workflow settings")
    for name in VOICE:
        if not re.search(rb"^    runs-on: ", kept.get((b"jobs", name), b""), re.M):
            raise ValueError("missing voice job")
    return kept


def touched(base: str) -> bool:
    def git(*args):
        return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, timeout=30)

    try:
        sha = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip().decode("ascii")
        git("diff", "--quiet", sha, "HEAD", "--", *INPUTS)
        return blocks(git("show", f"{sha}:{WORKFLOW}")) != blocks(git("show", f"HEAD:{WORKFLOW}"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


if __name__ == "__main__":
    print("voice=yes" if len(sys.argv) != 2 or touched(sys.argv[1]) else "voice=no")
