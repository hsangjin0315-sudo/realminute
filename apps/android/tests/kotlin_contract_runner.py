#!/usr/bin/env python3
from __future__ import annotations

import dataclasses
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "apps/android/app/src/main/kotlin/com/realminute/android/BridgeContract.kt"


class ContractSyntaxError(Exception):
    pass


def to_int_or_none(value: str) -> int | None:
    if not value or not value.isascii() or not value.isdigit():
        return None
    return int(value)


def is_alnum(char: str) -> bool:
    return char.isalnum()


def matches(pattern: str, text: str) -> bool:
    return re.fullmatch(pattern, text) is not None


def _strip_type(text: str) -> str:
    text = re.sub(r"\s*\([^()]*\)\s*->\s*[\w<>?]+", " Callable", text)
    depth = 0
    out = []
    for char in text:
        if char == "<":
            depth += 1
        elif char == ">":
            depth -= 1
        elif depth == 0:
            out.append(char)
    return "".join(out).replace("?", "").strip()


def _expr(text: str, fields: set[str], locals_: set[str],
          members: set[str] | None = None, owner: str = "") -> str:
    text = text.strip()
    text = re.sub(r"\btrue\b", "True", text)
    text = re.sub(r"\bfalse\b", "False", text)
    text = re.sub(r"\bnull\b", "None", text)
    text = text.replace("this.", "self.")
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"(?<![A-Za-z0-9_])!(?=[A-Za-z_(!])", "not ", text)
    ident = r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\[[^\]]*\]|\([^()]*\))*)"
    text = re.sub(ident + r"\.substring\(([^(),]+),\s*([^(),]+)\)", r"\1[\2:\3]", text)
    text = re.sub(ident + r"\.substring\(([^(),]+)\)", r"\1[\2:]", text)
    text = re.sub(ident + r"\.length\b", r"len(\1)", text)
    text = re.sub(ident + r"\.size\b", r"len(\1)", text)
    text = re.sub(ident + r"\.isEmpty\(\)", r"(len(\1) == 0)", text)
    text = re.sub(ident + r"\.lowercase\(\)", r"\1.lower()", text)
    text = re.sub(ident + r"\.trim\(\)", r"\1.strip()", text)
    text = re.sub(ident + r"\.indexOf\(", r"\1.find(", text)
    text = re.sub(ident + r"\.startsWith\(", r"\1.startswith(", text)
    text = re.sub(ident + r"\.endsWith\(", r"\1.endswith(", text)
    text = re.sub(ident + r"\.toIntOrNull\(\)", r"to_int_or_none(\1)", text)
    text = re.sub(ident + r"\.isLetterOrDigit\(\)", r"is_alnum(\1)", text)
    text = re.sub(ident + r"\.containsKey\(", r"\1.__contains__(", text)
    text = re.sub(ident + r"\.toString\(\)", r"str(\1)", text)
    text = re.sub(r'([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\[("[^"]+")\](?!\s*=(?!=))', r"\1.get(\2)", text)
    text = re.sub(r"(\w+)\s+is\s+Map<\*,\s\*>", r"isinstance(\1, dict)", text)
    text = re.sub(r"(\w+)\s+is\s+String", r"isinstance(\1, str)", text)
    text = re.sub(r"(\w+)\s+is\s+Boolean", r"isinstance(\1, bool)", text)
    text = re.sub(r"(\w+)\s+is\s+Int", r"isinstance(\1, int)", text)
    text = re.sub(r"\s+as\s+\w+", "", text)
    text = text.replace("mutableListOf", "list").replace("arrayListOf", "list")
    text = re.sub(r"\blistOf\(([^()]*)\)", r"[\1]", text)
    text = text.replace("mutableMapOf", "dict").replace("mutableSetOf", "set")
    text = re.sub(r"\blist<[^>]*>\(\)", "[]", text)
    text = re.sub(r"\bdict<[^>]*>\(\)", "{}", text)
    text = re.sub(r"\bset<[^>]*>\(\)", "set()", text)
    text = re.sub(r"\blist\(\)", "[]", text)
    text = re.sub(r"\bsetOf\(([^()]*)\)", r"{\1}", text)
    text = re.sub(r"\bdictOf\(([^()]*)\)", r"{\1}", text)
    text = text.replace(".add(", ".append(").replace(".removeAt(", ".pop(")
    text = re.sub(r"\b([A-Za-z_]\w*) in (\d+)\.\.(\d+)", r"(\2 <= \1 <= \3)", text)
    text = re.sub(r"\b(\w+)\+\+", r"\1 += 1", text)
    text = re.sub(r"\b(\w+)--", r"\1 -= 1", text)
    names = set(fields)
    if members and owner:
        names |= set(members)
    if names:
        pattern = r"(?<![\w.])(" + "|".join(sorted(names, key=len, reverse=True)) + r")\b"
        parts = re.split(r"(\"[^\"]*\"|'[^']*')", text)
        for i in range(0, len(parts), 2):
            def replace(m: re.Match) -> str:
                name = m[0]
                if name in locals_:
                    return name
                if members and name in members and owner:
                    return owner.rstrip(".") + "." + name
                return "self." + name
            parts[i] = re.sub(pattern, replace, parts[i])
        text = "".join(parts)
    elif members and owner:
        pattern = r"(?<![\w.])(" + "|".join(sorted(members, key=len, reverse=True)) + r")\b"
        parts = re.split(r"(\"[^\"]*\"|'[^']*')", text)
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(pattern, lambda m: m[0] if m[0] in locals_ else owner.rstrip(".") + "." + m[0], parts[i])
        text = "".join(parts)
    return text


def _split_args(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current = ""
    for char in text:
        if char in "<(":
            depth += 1
        elif char in ">)":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    if current.strip():
        parts.append(current.strip())
    return parts


def _signature(line: str) -> tuple[str, str]:
    match = re.match(r"^(?:private\s+|internal\s+)?fun\s+(\w+)\s*\((.*)\)\s*(?::\s*(.+?))?\s*\{\s*$", line)
    if not match:
        raise ContractSyntaxError("unsupported function signature: " + line)
    name, raw_args, ret = match.groups()
    args = []
    for raw in _split_args(raw_args):
        raw = raw.strip()
        if not raw:
            continue
        if ":" not in raw:
            raise ContractSyntaxError("missing parameter type: " + raw)
        arg_name, arg_type = raw.split(":", 1)
        typ, sep, default = arg_type.partition("=")
        spec = arg_name.strip() + ": " + _strip_type(typ)
        if sep:
            spec += " = " + _expr(default, set(), set())
        args.append(spec)
    return name, ", ".join(part.split(":", 1)[0].strip() + ("=" + part.split("=", 1)[1] if "=" in part else "")
                           for part in args)


def _field(line: str) -> tuple[str, str] | None:
    match = re.match(r"^(?:private\s+)?(?:val|var)\s+(\w+)\s*(?::\s*(.+?))?\s*=\s*(.+?)\s*$", line)
    if not match:
        return None
    name, typ, value = match.groups()
    return name, value


def _join_lines(source: str) -> list[str]:
    joined: list[str] = []
    buffer = ""
    for raw in source.splitlines():
        line = raw.strip()
        if not line or line.startswith("//") or line.startswith("package "):
            continue
        if buffer:
            buffer += " " + line
        elif joined and (line.startswith("||") or line.startswith("&&")):
            joined[-1] += " " + line
            continue
        else:
            buffer = line
        balance = buffer.count("(") - buffer.count(")")
        if balance <= 0 and (not (buffer.startswith("if (") or buffer.startswith("while ("))
                             or buffer.endswith("{")):
            joined.append(buffer)
            buffer = ""
    if buffer:
        raise ContractSyntaxError("unbalanced statement: " + buffer)
    return joined


def translate(source: str) -> str:
    root: list[str] = ["import dataclasses", "import re", "",
                       "to_int_or_none = globals()['to_int_or_none']",
                       "is_alnum = globals()['is_alnum']",
                       "matches = globals()['matches']", ""]
    stack: list[dict] = [{"kind": "root", "block": root, "fields": [], "ctor": [], "locals": set()}]
    members_by_class: dict[str, set[str]] = {}
    owner_stack: list[str] = []
    owner_depth: list[int] = []
    for line in _join_lines(source):
        if owner_stack:
            owner_depth[-1] += line.count("{") - line.count("}")
            if owner_depth[-1] <= 0:
                owner_stack.pop()
                owner_depth.pop()
                continue
        if line.startswith("object ") or line.startswith("class "):
            owner_stack.append(line.split()[1].split("(")[0].rstrip(" {"))
            owner_depth.append(line.count("{") - line.count("}"))
            members_by_class.setdefault(owner_stack[-1], set())
        elif owner_stack:
            if match := re.match(r"^(?:data class|fun)\s+(\w+)", line):
                members_by_class[owner_stack[-1]].add(match[1])
    bad_constructs = re.compile(r"\b(when\s*\(|\?\.|\?:|String\.format|TODO|by\s+lazy)\b")

    for number, line in enumerate(_join_lines(source), 1):
        try:
            if bad_constructs.search(line):
                raise ContractSyntaxError("construct outside the supported Kotlin subset: " + line)
            frame = stack[-1]
            fields = {name for ancestor in stack for name, _ in ancestor["fields"] if ancestor["kind"] in ("object", "class")}
            depth = sum(1 for item in stack if item["kind"] in ("object", "class", "fun"))
            indent = "    " * (depth + (frame["depth"] if frame["kind"] == "fun" else 0))
            if line.startswith("object "):
                name = line.split()[1].rstrip(" {")
                block = [f"class {name}:"]
                frame["block"].append("")
                frame["block"].append(block)
                members_by_class.setdefault(name, set())
                stack.append({"kind": "object", "block": block, "fields": [], "ctor": [], "locals": set(),
                              "depth": 0, "class_name": name})
                continue
            if line.startswith("data class "):
                match = re.match(r"^data class (\w+)\((.*)\)\s*\{?\s*$", line)
                if not match:
                    raise ContractSyntaxError(line)
                name, raw_args = match.groups()
                args = []
                for raw_arg in _split_args(raw_args):
                    arg = raw_arg.strip()
                    if not arg:
                        continue
                    arg_match = re.match(r"^(?:val|var)\s+(\w+)\s*:\s*(.+?)(?:\s*=\s*(.+))?$", arg)
                    if not arg_match:
                        raise ContractSyntaxError("unsupported data class field: " + arg)
                    arg_name, typ, default = arg_match.groups()
                    args.append(arg_name + ": object" + (" = " + _expr(default, set(), set()) if default else ""))
                if stack and stack[-1].get("class_name"):
                    members_by_class[stack[-1]["class_name"]].add(name)
                frame["block"].extend(["", indent + "@dataclasses.dataclass", indent + f"class {name}:",
                                       *[indent + "    " + arg for arg in args]])
                continue
            if line.startswith("class "):
                match = re.match(r"^class (\w+)(?:\((.*)\))?\s*\{?\s*$", line)
                if not match:
                    raise ContractSyntaxError(line)
                name, raw_args = match.groups()
                ctor = []
                class_fields = []
                for raw_arg in _split_args(raw_args or ""):
                    arg = raw_arg.strip()
                    if not arg:
                        continue
                    arg_match = re.match(r"^(?:private\s+)?(?:val|var)\s+(\w+)\s*:\s*(.+)$", arg)
                    if not arg_match:
                        raise ContractSyntaxError("unsupported constructor parameter: " + arg)
                    arg_name, typ = arg_match.groups()
                    ctor.append(arg_name)
                    class_fields.append((arg_name, arg_name))
                block = [f"class {name}:"]
                frame["block"].append("")
                frame["block"].append(block)
                members_by_class.setdefault(name, set())
                stack.append({"kind": "class", "block": block,
                              "fields": class_fields, "ctor": ctor, "locals": set(ctor), "depth": 0,
                              "class_name": name})
                continue
            if line.startswith("fun "):
                name, args = _signature(line)
                block = []
                if frame["kind"] == "object":
                    block.append(indent + "@staticmethod")
                params = args if frame["kind"] == "object" else (", ".join(["self"] + [a for a in args.split(", ") if a]))
                block.append(f"{indent}def {name}({params}):")
                if frame["kind"] != "fun":
                    frame["block"].append("")
                frame["block"].append(block)
                if frame.get("class_name"):
                    members_by_class[frame["class_name"]].add(name)
                stack.append({"kind": "fun", "block": block, "fields": [], "ctor": [], "depth": 0,
                              "static": frame["kind"] == "object", "class_name": frame.get("class_name", ""),
                              "locals": {a.split(":")[0].strip() for a in _split_args(args) if a}})
                continue
            locals_ = set().union(*(item["locals"] for item in stack if item["kind"] == "fun"))
            if frame["kind"] == "fun" and frame["depth"] > 0 and line.startswith("} else"):
                frame["depth"] -= 1
                branch = line[len("} else"):].strip()
                if branch.startswith("if ("):
                    cond = branch[len("if ("):branch.rfind(")")]
                    frame["block"].append(indent[:-4] + "elif " + _expr(cond, fields, locals_, members, owner) + ":")
                else:
                    frame["block"].append(indent[:-4] + "else:")
                frame["depth"] += 1
                continue
            if line == "}":
                if frame["kind"] == "fun" and frame["depth"] > 0:
                    frame["depth"] -= 1
                    continue
                closed = stack.pop()
                if closed["kind"] in ("object", "class"):
                    entries = [(name, name) for name in closed["ctor"]] + closed["fields"]
                    if entries:
                        init = ["    def __init__(self" + (", " + ", ".join(closed["ctor"]) if closed["ctor"] else "") + "):"]
                        for name, value in entries:
                            init.append(f"        self.{name} = {_expr(value, set(), set(closed['ctor']))}")
                        closed["block"][1:1] = init
                continue
            if frame["kind"] in ("object", "class") and (found := _field(line)):
                frame["fields"].append(found)
                continue
            if frame["kind"] != "fun":
                raise ContractSyntaxError(f"unsupported line {number}: {line}")
            owner = frame["class_name"] + "." if frame["static"] else "self."
            members = members_by_class.get(frame["class_name"], set())

            def expr(value: str) -> str:
                return _expr(value, fields, locals_, members, owner)

            if line == "return":
                frame["block"].append(indent + "return")
            elif line == "break":
                frame["block"].append(indent + "break")
            elif line.startswith("return "):
                frame["block"].append(indent + "return " + expr(line[7:]))
            elif line.startswith("val ") or line.startswith("var "):
                declared = re.match(r"^(?:val|var)\s+(\w+)\s*(?::\s*(.+?))?\s*=\s*(.+)$", line)
                if not declared:
                    raise ContractSyntaxError("unsupported declaration: " + line)
                name, typ, value = declared.groups()
                frame["locals"].add(name)
                frame["block"].append(indent + name + " = " + expr(value))
            elif line.startswith("if (") or line.startswith("while ("):
                keyword = "if" if line.startswith("if (") else "while"
                cond = line[len(keyword) + 2:line.rfind(")")]
                frame["block"].append(f"{indent}{keyword} " + expr(cond) + ":")
                frame["depth"] += 1
            elif line in ("} else {", "else {"):
                frame["block"].append((indent[:-4] if line.startswith("}") else indent) + "else:")
                if line.startswith("}"):
                    frame["depth"] -= 1
                frame["depth"] += 1
            elif line.startswith("for ("):
                loop = re.match(r"^for \((\w+)\s+in\s+(.+)\)\s*\{$", line)
                if not loop:
                    raise ContractSyntaxError("unsupported loop: " + line)
                name, items = loop.groups()
                frame["locals"].add(name)
                frame["block"].append(indent + f"for {name} in " + expr(items) + ":")
                frame["depth"] += 1
            elif re.match(r"^this\.\w+\(.*\)$", line):
                frame["block"].append(indent + expr(line))
            elif re.match(r"^\w+\(.*\)$", line):
                frame["block"].append(indent + expr(line))
            elif re.match(r"^\w+\+\+$", line):
                frame["block"].append(indent + expr(line[:-2]) + " += 1")
            elif re.match(r"^\w+(\.\w+|\[[^\]]*\])*\s*(=|\+=|-=|\.add\(|\.removeAt\()", line):
                frame["block"].append(indent + expr(line))
            else:
                raise ContractSyntaxError(f"unsupported statement: {line}")
        except ContractSyntaxError as exc:
            raise ContractSyntaxError(f"BridgeContract.kt:{number}: {exc}") from exc

    def flatten(items: list) -> list[str]:
        result = []
        for item in items:
            if isinstance(item, list):
                result.extend(flatten(item))
            else:
                result.append(item)
        return result

    return "\n".join(flatten(root)) + "\n"


def load(path: Path = CONTRACT) -> dict:
    namespace: dict = {"dataclasses": dataclasses, "re": re,
                       "to_int_or_none": to_int_or_none, "is_alnum": is_alnum, "matches": matches}
    exec(translate(path.read_text(encoding="utf-8")), namespace)
    return namespace
