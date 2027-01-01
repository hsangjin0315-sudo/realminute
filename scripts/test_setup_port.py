"""An update over an existing install keeps server_port: the port is the origin that holds unsent recordings.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

NSI = (Path(__file__).resolve().parents[1] / "apps/desktop/setup.nsi").read_text(encoding="utf-8")
FUNCTIONS = ("StrContains", "ExtractJsonValue", "ReadLoginOrigins", "LoadExistingModeConfig")
PORT_LINE = next(line for line in NSI.splitlines() if "FileWrite" in line and '"server_port"' in line)
CONFIG = r"$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json"


def _config(port):
    return '{\n  "schema": 1,\n  "mode": "personal",\n%s  "data_dir": null\n}\n' % (
        "" if port is None else '  "server_port": %s,\n' % port)


CASES = [
    (_config("19000"), 19000),
    (_config("1"), 1),
    (_config("65535"), 65535),
    ('{"schema":1,"mode":"personal","server_port":19000}', 19000),
    (_config("19000").replace("\n", "\r\n"), 19000),
    (None, 18877),
    ("", 18877),
    (_config(None), 18877),
    *[(_config(bad), 18877) for bad in (
        "null", "0", "-1", "65536", "4294986296", '"19000"', '""', "19000.5", "019000", "0x4A38",
        "19000abc", "true", "")],
]


def _function(name):
    body = re.search(r"^Function (?:\$\{PREFIX\})?%s\n(.*?)^FunctionEnd" % name, NSI, re.M | re.S)
    return "Function %s\n%sFunctionEnd\n" % (name, body[1])


def _approximate_nsis_model(config):
    functions = {name: [re.findall(r"""'[^']*'|"[^"]*"|\S+""", line) for line in _function(name).splitlines()[1:-1]
                        if not line.lstrip().startswith(";")]
                 for name in FUNCTIONS}
    defines = dict(re.findall(r"^!define (\w+) (\d+)$", NSI, re.M))
    var, stack, lines, unread, errors = {}, [], None, None, False

    def value(word):
        if word[:1] in "'\"":
            word = word[1:-1]
        word = re.sub(r"\$\{(\w+)\}", lambda m: defines[m[1]], word)
        return re.sub(r"\$(\\[rnt]|LOCALAPPDATA|\w+)", lambda m: {"\\r": "\r", "\\n": "\n", "\\t": "\t"}.get(
            m[1], "$LOCALAPPDATA" if m[1] == "LOCALAPPDATA" else var.get(m[1], "")), word)

    def number(text):
        digits = re.match(r"-?(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9]\d*)?", text)[0]
        if not digits.lstrip("-"):
            return 0
        sign, body = (-1, digits[1:]) if digits[0] == "-" else (1, digits)
        base = 16 if body[:2].lower() == "0x" else 8 if body[0] == "0" else 10
        return (sign * int(body, base) + 2**31) % 2**32 - 2**31

    def test(words):
        left, op, right = value(words[0]), words[1], value(words[2])
        if op == "==":
            return left.lower() == right.lower()
        if op == "=":
            return number(left) == number(right)
        if op == "!=":
            return left.lower() != right.lower()
        if op == "S==":
            return left == right
        return {">=": number(left) >= number(right), "<=": number(left) <= number(right),
                ">": number(left) > number(right)}[op]

    def run(name):
        nonlocal lines, unread, errors
        code = functions[name]
        labels = {words[0][:-1]: at for at, words in enumerate(code) if len(words) == 1 and words[0].endswith(":")}
        blocks, open_ifs, owner = {}, [], {}
        for at, words in enumerate(code):
            head = words[0] if words else ""
            if head == "${If}":
                open_ifs.append(at)
                blocks[at] = []
            if head in ("${If}", "${ElseIf}", "${Else}", "${EndIf}"):
                blocks[open_ifs[-1]].append(at)
                owner[at] = open_ifs[-1]
            if head == "${EndIf}":
                open_ifs.pop()

        def holds(at):
            result = test(code[at][1:])
            while code[at + 1][:1] in (["${OrIf}"], ["${AndIf}"]):
                at += 1
                result = result or test(code[at][1:]) if code[at][0] == "${OrIf}" else result and test(code[at][1:])
            return result

        pc = 0
        while pc < len(code):
            words = code[pc]
            op, args = (words[0], words[1:]) if words else ("", [])
            pc += 1
            if op in ("${If}", "${ElseIf}", "${Else}"):
                branches = blocks[owner[pc - 1]]
                if op != "${If}":
                    pc = branches[-1] + 1
                    continue
                for at in branches:
                    if code[at][0] in ("${Else}", "${EndIf}") or holds(at):
                        pc = at + 1
                        break
            elif not op or op.endswith(":") or op in ("${EndIf}", "${OrIf}", "${AndIf}", "FileClose"):
                pass
            elif op == "Goto":
                pc = labels[args[0]]
            elif op == "Return":
                return
            elif op == "Call":
                run(args[0])
            elif op == "Push":
                stack.append(value(args[0]))
            elif op == "Pop":
                var[args[0][1:]] = stack.pop()
            elif op == "Exch" and not args:
                stack[-2:] = stack[:-3:-1]
            elif op == "Exch":
                var[args[0][1:]], stack[-1] = stack[-1], var.get(args[0][1:], "")
            elif op == "StrCpy":
                text = value(args[1])
                start = number(value(args[3])) if len(args) > 3 else 0
                text = text[start:]
                if len(args) > 2 and value(args[2]):
                    text = text[:number(value(args[2]))]
                var[args[0][1:]] = text
            elif op == "StrLen":
                var[args[0][1:]] = str(len(value(args[1])))
            elif op == "IntOp":
                assert args[2] in ("+", "-"), args
                step = number(value(args[3]))
                var[args[0][1:]] = str(number(value(args[1])) + (step if args[2] == "+" else -step))
            elif op == "IfFileExists":
                assert value(args[0]) == CONFIG
                if config is None:
                    pc = labels[args[2]]
            elif op == "ClearErrors":
                errors = False
            elif op == "FileOpen":
                lines, unread, errors = config.splitlines(keepends=True), bytearray(config.encode()), False
                var[args[0][1:]] = "handle"
            elif op == "FileRead":
                errors = not lines
                var[args[1][1:]] = lines.pop(0) if lines else ""
            elif op == "FileReadByte":
                errors = not unread
                var[args[1][1:]] = str(unread.pop(0)) if unread else ""
            elif op == "IntFmt":
                assert value(args[1]) == "%c", args
                var[args[0][1:]] = chr(number(value(args[2])))
            elif op == "IfErrors":
                if errors:
                    pc = labels[args[0]]
            else:
                raise AssertionError("the model does not know %r" % op)

    run("LoadExistingModeConfig")
    assert not stack
    return value(PORT_LINE.split(None, 2)[2])


def _compile_and_run_on_windows(config, tmp):
    exe, out = tmp / "port.exe", tmp / "out.txt"
    harness = tmp / "port.nsi"
    variables = "".join("%s\n" % line for line in NSI.splitlines()
                        if line.startswith(("Var ", "!define LOGIN_")))
    harness.write_text(
        'Unicode true\n!include "LogicLib.nsh"\n%sOutFile "%s"\nRequestExecutionLevel user\n%s'
        'Section\n  Call LoadExistingModeConfig\n  FileOpen $0 "%s" w\n  %s\n  FileClose $0\nSectionEnd\n'
        % (variables, exe, "".join(map(_function, FUNCTIONS)).replace("$LOCALAPPDATA", str(tmp)), out, PORT_LINE.strip()), encoding="utf-8-sig")
    subprocess.run([shutil.which("makensis"), "-V1", str(harness)], check=True)
    if os.name != "nt":
        return None
    path = tmp / "RealMinute/Desktop/config/install-mode.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if config is not None:
        path.write_bytes(config.encode("utf-8"))
    subprocess.run([str(exe), "/S"], check=True, timeout=30)
    return out.read_text(encoding="utf-8")


def _written_port(line):
    return json.loads("{%s}" % line.replace("$\\r$\\n", "").strip().rstrip(","))["server_port"]


def test_update_keeps_a_valid_port_and_defaults_the_rest():
    for config, expected in CASES:
        assert _written_port(_approximate_nsis_model(config)) == expected, config


def test_compiled_installer_functions_keep_the_port():
    if shutil.which("makensis") is None:
        print("skipped: makensis is not installed")
        return
    for config, expected in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            line = _compile_and_run_on_windows(config, Path(tmp))
        if line is None:
            print("compiled only: the installer functions run on Windows")
            return
        assert _written_port(line) == expected, config


if __name__ == "__main__":
    test_update_keeps_a_valid_port_and_defaults_the_rest()
    test_compiled_installer_functions_keep_the_port()
    print("OK", len(CASES), "cases", file=sys.stderr)
