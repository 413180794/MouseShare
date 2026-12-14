r"""Build a stand-alone, offline Windows PowerShell 5.1 argv fixture.

From a trusted checkout: python -IBS tests/fixtures/windows_portable_update/prepare_argv.py NEW_DIR
Review the output. Only in a disposable, offline Windows lab with a synthetic profile and
no games running, use powershell.exe -NoProfile -NonInteractive -File .\Probe.ps1
then python -IBS check.py there. Keep the captures even on parser failure.
"""
import ast
import hashlib
import sys
from pathlib import Path


def prepare(source: Path, dest: Path):
    fixtures = Path(__file__).resolve().parent
    [script] = [
        node.value.value for node in ast.parse((source / "updater.py").read_bytes()).body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "WINDOWS_SIDECAR_SCRIPT"
    ]
    start = script.index("function Start-MouseShareProcess(")
    function = script[start:script.index("\n}\n", start) + 3]
    if function.count("function ") != 1 or function.count("Start-Process ") != 2:
        raise ValueError("Review relaunch function boundaries")
    app = (source / "app.py").read_text(encoding="utf-8")
    start = app.index('    parser = argparse.ArgumentParser(description="MouseShare")', app.index("def main():"))
    end = "    args = parser.parse_args()\n"
    parser = app[start:app.index(end, start) + len(end)]
    games = sorted({n.value for n in ast.walk(ast.parse((source / "games.py").read_bytes()))
                    if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.endswith(".exe")})
    dest.mkdir()
    for name, token, body, encoding in [
        ("Probe.ps1", "@FUNCTION@", function, "utf-8-sig"),
        ("check.py", "@PARSER@", parser, "utf-8"),
    ]:
        template = (fixtures / (name + ".in")).read_text(encoding="utf-8")
        if template.count(token) != 1:
            raise ValueError(name)
        (dest / name).write_bytes(template.replace(token, body).encode(encoding))
        print(token, hashlib.sha256(body.encode()).hexdigest())
    (dest / "games.txt").write_bytes("\n".join(games).encode())
    (dest / "Capture.cs").write_bytes((fixtures / "Capture.cs").read_bytes())


if __name__ == "__main__":
    prepare(Path.cwd() / "mouseshare", Path(sys.argv[1]))
